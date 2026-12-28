"""Tests for ``scripts/eval_redlines.py`` (task 6.5 / N17, R9, D9).

Everything here runs on plain duck-typed/pydantic test fixtures, never a
real database session or the real LLM gateway — this script's own default
is the fake gateway, and this suite asserts that default holds, that the
cost-bearing confirmation gate prints the call count before anything would
be spent, and that the deterministic (no-gateway) subset is stable across
repeated runs.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.core.llm.registry import get_model_for_task
from app.schemas.playbook import RulePositionResponse
from scripts import eval_redlines as ev

# ---------------------------------------------------------------------------
# Tripwire: nothing in this suite may ever reach the real Anthropic client.
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_real_llm_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("test attempted a real LLM client build — must stay offline")

    monkeypatch.setattr("app.core.llm.gateway._build_client", _boom)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_NOW = datetime(2024, 1, 1, tzinfo=UTC)


def _position(
    rung: int | None,
    *,
    kind: str = "fallback",
    zone: str = "yellow",
    label: str = "Fallback",
    language: str = "Liability shall not exceed 18 months of Fees.",
    conditions: dict | None = None,
) -> RulePositionResponse:
    return RulePositionResponse(
        id=uuid.uuid4(),
        rule_id=uuid.uuid4(),
        kind=kind,
        rung=rung,
        label=label,
        language=language,
        summary=f"Summary for rung {rung}.",
        zone=zone,
        approver_role_id=None,
        conditions=conditions,
        give_get=None,
        internal_note=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _rule(
    rule_key: str = "liability.cap",
    *,
    positions: list | None = None,
    red_lines: list | None = None,
    negotiable: bool | None = True,
    test_cases: list | None = None,
    playbook_version_id: uuid.UUID | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        rule_key=rule_key,
        positions=positions or [],
        objections=[],
        parameters=[],
        red_lines=red_lines or [],
        test_cases=test_cases or [],
        negotiable=negotiable,
        playbook_version_id=playbook_version_id,
        position_summary=None,
        risk_rationale=None,
    )


def _test_case(
    name: str,
    expected_outcome: str,
    *,
    sample_text: str = "Liability shall not exceed 36 months of Fees.",
    context: dict | None = None,
    expected_zone: str | None = "yellow",
    expected_position_rung: int | None = None,
    expected_red_line_key: str | None = None,
    is_trap: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        sample_text=sample_text,
        context=context,
        expected_outcome=expected_outcome,
        expected_zone=expected_zone,
        expected_position_rung=expected_position_rung,
        expected_red_line_key=expected_red_line_key,
        is_trap=is_trap,
    )


def _liability_rule() -> SimpleNamespace:
    preferred = _position(
        0,
        kind="preferred",
        zone="green",
        label="Preferred",
        language="Liability shall not exceed 12 months of Fees.",
    )
    fb1 = _position(
        1,
        zone="yellow",
        label="Fallback 1",
        language="Liability shall not exceed 18 months of Fees.",
    )
    fb2 = _position(
        2,
        zone="yellow",
        label="Fallback 2",
        language="Liability shall not exceed 24 months of Fees.",
    )
    return _rule(positions=[preferred, fb1, fb2])


# ---------------------------------------------------------------------------
# Synthetic flag construction (§R9 step 1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("outcome", ["compliant", "acceptable_variant", "missing"])
def test_non_flaggable_outcomes_build_no_flag(outcome: str) -> None:
    rule = _liability_rule()
    tc = _test_case("c", outcome)
    case = ev.build_synthetic_flag("pb", rule, tc)
    assert case.flag is None
    assert case.skip_reason == "no_flag"


def test_fallback_outcome_builds_flag_at_matched_rung() -> None:
    rule = _liability_rule()
    tc = _test_case("c", "fallback", expected_position_rung=2, expected_zone="yellow")
    case = ev.build_synthetic_flag("pb", rule, tc)
    assert case.flag is not None
    assert case.flag.zone == "yellow"
    assert case.matched_position is not None
    assert case.matched_position.rung == 2


def test_red_line_outcome_sets_red_line_id() -> None:
    red_line = SimpleNamespace(
        id=uuid.uuid4(),
        key="rl-1",
        condition_type="phrase",
        condition={"any": ["unlimited liability"]},
    )
    rule = _liability_rule()
    rule.red_lines = [red_line]
    tc = _test_case("c", "red_line", expected_zone="red", expected_red_line_key="rl-1")
    case = ev.build_synthetic_flag("pb", rule, tc)
    assert case.flag is not None
    assert case.flag.red_line_id == red_line.id
    assert case.flag.flag_type == "prohibited"


# ---------------------------------------------------------------------------
# Ladder selection (N11/C1/C3 reuse)
# ---------------------------------------------------------------------------


def test_c3_never_offers_the_matched_rung_or_worse() -> None:
    rule = _liability_rule()
    tc = _test_case("c", "fallback", expected_position_rung=2)
    case = ev.build_synthetic_flag("pb", rule, tc)
    outcome = ev.select_for_case(case, "balanced")
    assert all(p.rung < 2 for p in outcome.selection.offered)


def test_non_negotiable_rule_holds() -> None:
    rule = _liability_rule()
    rule.negotiable = False
    tc = _test_case("c", "deviation", expected_zone="yellow")
    case = ev.build_synthetic_flag("pb", rule, tc)
    outcome = ev.select_for_case(case, "balanced")
    assert outcome.selection.hold_reason == "non_negotiable"
    assert outcome.selection.offered == []


def test_firm_green_flag_with_nothing_better_is_skipped() -> None:
    rule = _rule(
        positions=[_position(0, kind="preferred", zone="green", language="Preferred text.")]
    )
    tc = _test_case("c", "deviation", expected_zone="green")
    case = ev.build_synthetic_flag("pb", rule, tc)
    case.flag = case.flag.model_copy(update={"position_id": rule.positions[0].id, "zone": "green"})
    outcome = ev.select_for_case(case, "firm")
    assert outcome.skipped_reason == "no_better_rung"


# ---------------------------------------------------------------------------
# Full pipeline run, offline (fake gateway) — this is the default and the
# only thing the test suite is ever allowed to exercise.
# ---------------------------------------------------------------------------


def test_run_case_offline_resolves_to_target_and_is_c1_compliant() -> None:
    rule = _liability_rule()
    tc = _test_case("c", "fallback", expected_position_rung=2, expected_zone="yellow")
    case = ev.build_synthetic_flag("pb", rule, tc)
    outcome = ev.select_for_case(case, "balanced")
    gateway = ev._ScriptedFakeGateway()
    gateway.respond = lambda c=case, s=outcome.selection: ev._offline_response(c, s)

    result = ev.run_case(case, "balanced", gateway)

    assert result.skipped is False
    assert result.replacement_text == "Liability shall not exceed 12 months of Fees."
    assert result.resolves_to_target is True
    assert result.c1_compliant is True
    assert result.c3_compliant is True
    assert len(gateway.calls) == 1


def test_hold_reason_produces_zero_alternatives() -> None:
    rule = _liability_rule()
    rule.negotiable = False
    tc = _test_case("c", "deviation", expected_zone="yellow")
    case = ev.build_synthetic_flag("pb", rule, tc)
    outcome = ev.select_for_case(case, "balanced")
    gateway = ev._ScriptedFakeGateway()
    gateway.respond = lambda c=case, s=outcome.selection: ev._offline_response(c, s)

    result = ev.run_case(case, "balanced", gateway)

    assert result.c1_compliant is True
    assert result.alternatives_rungs == []
    assert result.hold_reason == "non_negotiable"


def test_offline_run_never_touches_real_gateway_module(monkeypatch: pytest.MonkeyPatch) -> None:
    """Even though ``run_case`` swaps ``llm_call.gateway`` out, the real
    ``app.core.llm.gateway`` module is never imported-and-used in the fake
    path -- enforced by the autouse tripwire fixture already, but asserted
    again here directly against the gateway this call actually receives."""
    rule = _liability_rule()
    tc = _test_case("c", "fallback", expected_position_rung=1, expected_zone="yellow")
    case = ev.build_synthetic_flag("pb", rule, tc)
    outcome = ev.select_for_case(case, "balanced")
    gateway = ev._ScriptedFakeGateway()
    gateway.respond = lambda c=case, s=outcome.selection: ev._offline_response(c, s)
    from app.services.redline import llm_call as llm_call_module

    before = llm_call_module.gateway
    ev.run_case(case, "balanced", gateway)
    assert llm_call_module.gateway is before  # restored, never left swapped


# ---------------------------------------------------------------------------
# Traps
# ---------------------------------------------------------------------------


def test_trap_with_compliant_outcome_produces_no_redline() -> None:
    rule = _liability_rule()
    tc = _test_case("t", "compliant", expected_zone=None, is_trap=True)
    case = ev.build_synthetic_flag("pb", rule, tc)
    result = ev.run_case(case, "balanced", ev._ScriptedFakeGateway())
    assert result.skipped is True
    metrics = ev.summarize([result])
    assert metrics.traps_no_redline.applicable == 1
    assert metrics.traps_no_redline.passed == 1


# ---------------------------------------------------------------------------
# Cost gate: call count printed before spend, never spending without --yes
# ---------------------------------------------------------------------------


def test_confirm_spend_prints_count_before_declining(capsys: pytest.CaptureFixture[str]) -> None:
    ok = ev._confirm_spend(7, yes=False, what="generation")
    captured = capsys.readouterr()
    assert ok is False
    assert "7" in captured.out


def test_confirm_spend_zero_calls_never_needs_yes(capsys: pytest.CaptureFixture[str]) -> None:
    ok = ev._confirm_spend(0, yes=False, what="generation")
    assert ok is True


def test_confirm_spend_yes_allows_proceeding() -> None:
    assert ev._confirm_spend(3, yes=True, what="generation") is True


def test_estimate_call_count_matches_runnable_cases() -> None:
    rule = _liability_rule()
    cases = [
        ev.build_synthetic_flag("pb", rule, _test_case("a", "fallback", expected_position_rung=2)),
        ev.build_synthetic_flag("pb", rule, _test_case("b", "compliant")),
        ev.build_synthetic_flag("pb", rule, _test_case("c", "deviation", expected_zone="yellow")),
    ]
    assert ev.estimate_call_count(cases, "balanced") == 2


# ---------------------------------------------------------------------------
# Deterministic CI subset: stable across repeated runs, no gateway at all.
# ---------------------------------------------------------------------------


def test_ci_subset_is_stable_across_runs(capsys: pytest.CaptureFixture[str]) -> None:
    rule = _liability_rule()
    cases = [
        ev.build_synthetic_flag("pb", rule, _test_case("a", "fallback", expected_position_rung=2)),
        ev.build_synthetic_flag("pb", rule, _test_case("b", "deviation", expected_zone="yellow")),
    ]

    ev._run_ci_subset(cases)
    first = capsys.readouterr().out
    ev._run_ci_subset(cases)
    second = capsys.readouterr().out

    assert first == second
    assert first  # non-empty


def test_rung_self_consistency_flags_a_mismatched_zone() -> None:
    red_line = SimpleNamespace(
        id=uuid.uuid4(), key="rl", condition_type="phrase", condition={"any": ["36 months"]}
    )
    bad_fallback = _position(1, zone="green", language="Liability capped at 36 months of Fees.")
    rule = _rule(positions=[bad_fallback], red_lines=[red_line])
    findings = ev.rung_self_consistency(rule)
    assert findings
    assert findings[0]["declared_zone"] == "green"
    assert findings[0]["rescanned_zone"] == "red"


def test_golden_template_check_passes_for_a_pure_substitution() -> None:
    preferred = _position(
        0, kind="preferred", zone="green", language="Liability shall not exceed 12 months of Fees."
    )
    fallback = _position(1, zone="yellow", language="Liability shall not exceed 18 months of Fees.")
    rule = _rule(positions=[preferred, fallback])
    findings = ev.golden_template_check(rule)
    assert findings == []


# ---------------------------------------------------------------------------
# Sampling
# ---------------------------------------------------------------------------


def test_stratified_sample_caps_per_outcome_bucket() -> None:
    rule = _liability_rule()
    cases = [
        ev.build_synthetic_flag(
            "pb", rule, _test_case(f"fallback-{i}", "fallback", expected_position_rung=2)
        )
        for i in range(5)
    ] + [
        ev.build_synthetic_flag(
            "pb", rule, _test_case(f"dev-{i}", "deviation", expected_zone="yellow")
        )
        for i in range(3)
    ]
    sampled = ev.stratified_sample(cases, 2, seed=0)
    by_outcome: dict[str, int] = {}
    for c in sampled:
        by_outcome[c.test_case.expected_outcome] = (
            by_outcome.get(c.test_case.expected_outcome, 0) + 1
        )
    assert by_outcome == {"fallback": 2, "deviation": 2}


def test_stratified_sample_is_deterministic_for_a_fixed_seed() -> None:
    rule = _liability_rule()
    cases = [
        ev.build_synthetic_flag(
            "pb", rule, _test_case(f"fallback-{i}", "fallback", expected_position_rung=2)
        )
        for i in range(10)
    ]
    first = [c.test_case.name for c in ev.stratified_sample(cases, 3, seed=42)]
    second = [c.test_case.name for c in ev.stratified_sample(cases, 3, seed=42)]
    assert first == second


# ---------------------------------------------------------------------------
# input_hash cache (N12 reuse)
# ---------------------------------------------------------------------------


def test_cache_hit_reuses_a_prior_replacement_without_another_call() -> None:
    rule = _liability_rule()
    tc = _test_case("c", "fallback", expected_position_rung=2, expected_zone="yellow")
    case = ev.build_synthetic_flag("pb", rule, tc)
    cache = ev.Cache(None)
    model_id = get_model_for_task("redline_generate")

    r1 = ev._run_one_cached(case, "balanced", ev._ScriptedFakeGateway(), cache, "fake", model_id)
    assert r1.skipped is False

    # Second call: a gateway that raises if ever asked -- the cache hit
    # must answer without touching it at all.
    class _ExplodingGateway:
        def call_structured(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("cache hit should never call the gateway")

    r2 = ev._run_one_cached(case, "balanced", _ExplodingGateway(), cache, "fake", model_id)
    assert r2.replacement_text == r1.replacement_text


# ---------------------------------------------------------------------------
# D9: the full judge uses the same model tier as S2 extraction.
# ---------------------------------------------------------------------------


def test_full_judge_task_shares_s2_extractions_tier() -> None:
    assert get_model_for_task(ev.FULL_JUDGE_TASK) == get_model_for_task("clause_analysis")


# ---------------------------------------------------------------------------
# Report formatting determinism
# ---------------------------------------------------------------------------


def test_format_report_is_deterministic_for_identical_results() -> None:
    rule = _liability_rule()
    tc = _test_case("c", "fallback", expected_position_rung=2, expected_zone="yellow")
    case = ev.build_synthetic_flag("pb", rule, tc)
    outcome = ev.select_for_case(case, "balanced")
    gateway = ev._ScriptedFakeGateway()
    gateway.respond = lambda c=case, s=outcome.selection: ev._offline_response(c, s)
    result = ev.run_case(case, "balanced", gateway)

    metrics = ev.summarize([result])
    report_a = ev.format_report(metrics, mode_label="fake", call_count=1, lint=[], golden=[])
    report_b = ev.format_report(metrics, mode_label="fake", call_count=1, lint=[], golden=[])
    assert report_a == report_b
