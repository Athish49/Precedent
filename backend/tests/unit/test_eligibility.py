"""Tests for C2's eligibility filter and primary-flag ranking (plan §B2)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.schemas.analysis import FlagDTO
from app.services.redline.eligibility import classify, counterparty_accepted_rung0, primary_rank
from app.services.redline.generate import generate_for_flags

_GENERATE_MODULE = "app.services.redline.generate"


@pytest.fixture(autouse=True)
def _default_reviewer_pattern():
    """generate_for_flags also fetches
    nms_repo.get_reviewer_pattern now; a bare AsyncMock session can't
    answer that query, so give it the same "no history" default as
    get_counterparty_pattern unless a test overrides it."""
    with patch(
        f"{_GENERATE_MODULE}.nms_repo.get_reviewer_pattern", new=AsyncMock(return_value=None)
    ):
        yield


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _flag(
    flag_type: str = "high_risk",
    severity: str = "high",
    zone: str | None = None,
    red_line_id: uuid.UUID | None = None,
    detail: dict | None = None,
    non_negotiable: bool = False,
    needs_judgment: bool = False,
    clause_id: uuid.UUID | None = None,
    flag_id: uuid.UUID | None = None,
) -> FlagDTO:
    return FlagDTO(
        id=flag_id or uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=clause_id,
        flag_type=flag_type,
        severity=severity,
        source="llm",
        char_start=None,
        char_end=None,
        detail=detail or {},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
        zone=zone,
        red_line_id=red_line_id,
        non_negotiable=non_negotiable,
        needs_judgment=needs_judgment,
    )


# ---------------------------------------------------------------------------
# classify
# ---------------------------------------------------------------------------


def test_classify_skips_not_assessed() -> None:
    flag = _flag(flag_type="not_assessed")
    eligible, secondary, skipped = classify([flag])
    assert eligible == []
    assert secondary == []
    assert skipped == [{"flag_id": str(flag.id), "reason": "not_assessed"}]


def test_classify_skips_unverified_missing() -> None:
    flag = _flag(flag_type="unverified_missing")
    eligible, secondary, skipped = classify([flag])
    assert eligible == []
    assert skipped == [{"flag_id": str(flag.id), "reason": "unverified_missing"}]


def test_classify_skips_needs_judgment() -> None:
    flag = _flag(flag_type="deviation", needs_judgment=True)
    eligible, secondary, skipped = classify([flag])
    assert eligible == []
    assert skipped == [{"flag_id": str(flag.id), "reason": "needs_judgment"}]


def test_classify_skips_pre_approved() -> None:
    flag = _flag(flag_type="deviation", detail={"pre_approved": True})
    eligible, secondary, skipped = classify([flag])
    assert eligible == []
    assert skipped == [{"flag_id": str(flag.id), "reason": "pre_approved"}]


def test_classify_skips_missing_with_insertion_disabled_reason() -> None:
    flag = _flag(flag_type="missing")
    eligible, secondary, skipped = classify([flag])
    assert eligible == []
    assert skipped == [{"flag_id": str(flag.id), "reason": "insertion_disabled"}]


def test_classify_routes_dependency_to_secondary_not_skipped() -> None:
    flag = _flag(flag_type="dependency")
    eligible, secondary, skipped = classify([flag])
    assert eligible == []
    assert skipped == []
    assert secondary == [flag]


def test_classify_pre_approved_dependency_flag_is_skipped_not_secondary() -> None:
    """Task 5.6: pre_approved/needs_judgment are checked *before* the
    dependency routing -- a dependency flag always carries zone='yellow'
    and a rule_key (dependencies.py's own `_dependency_flag`), exactly the
    shape exceptions.py's exception-reuse pass annotates pre_approved on
    regardless of flag_type. A human already accepted that exact
    deviation; it must be skipped, not sent to the model as a secondary
    issue."""
    flag = _flag(flag_type="dependency", detail={"pre_approved": True})
    eligible, secondary, skipped = classify([flag])
    assert eligible == []
    assert secondary == []
    assert skipped == [{"flag_id": str(flag.id), "reason": "pre_approved"}]


def test_classify_needs_judgment_dependency_flag_is_skipped_not_secondary() -> None:
    flag = _flag(flag_type="dependency", needs_judgment=True)
    eligible, secondary, skipped = classify([flag])
    assert eligible == []
    assert secondary == []
    assert skipped == [{"flag_id": str(flag.id), "reason": "needs_judgment"}]


def test_classify_keeps_red_line_flags_eligible() -> None:
    flag = _flag(flag_type="prohibited", zone="red", red_line_id=uuid.uuid4())
    eligible, secondary, skipped = classify([flag])
    assert eligible == [flag]
    assert skipped == []
    assert secondary == []


def test_classify_keeps_ordinary_flag_eligible() -> None:
    flag = _flag(flag_type="high_risk")
    eligible, secondary, skipped = classify([flag])
    assert eligible == [flag]


def test_classify_mixed_batch_partitions_correctly() -> None:
    ordinary = _flag(flag_type="high_risk")
    dependency = _flag(flag_type="dependency")
    missing = _flag(flag_type="missing")
    not_assessed = _flag(flag_type="not_assessed")

    eligible, secondary, skipped = classify([ordinary, dependency, missing, not_assessed])

    assert eligible == [ordinary]
    assert secondary == [dependency]
    reasons = {entry["flag_id"]: entry["reason"] for entry in skipped}
    assert reasons == {
        str(missing.id): "insertion_disabled",
        str(not_assessed.id): "not_assessed",
    }


def test_classify_empty_input() -> None:
    assert classify([]) == ([], [], [])


# ---------------------------------------------------------------------------
# primary_rank
# ---------------------------------------------------------------------------


def test_primary_rank_block_red_line_beats_everything() -> None:
    block = _flag(zone="red", red_line_id=uuid.uuid4(), detail={"action": "block"})
    non_negotiable = _flag(non_negotiable=True)
    red_line = _flag(zone="red", red_line_id=uuid.uuid4(), detail={"action": "escalate"})
    red = _flag(zone="red")
    yellow = _flag(zone="yellow")
    ungoverned = _flag(zone=None)

    ranked = sorted([non_negotiable, red_line, red, yellow, ungoverned, block], key=primary_rank)
    assert ranked[-1] is block


def test_primary_rank_order_non_negotiable_then_red_line_then_red_then_yellow_then_ungoverned() -> (
    None
):
    non_negotiable = _flag(non_negotiable=True)
    red_line = _flag(zone="red", red_line_id=uuid.uuid4(), detail={"action": "escalate"})
    red = _flag(zone="red")
    yellow = _flag(zone="yellow")
    ungoverned = _flag(zone=None)

    assert primary_rank(non_negotiable) > primary_rank(red_line)
    assert primary_rank(red_line) > primary_rank(red)
    assert primary_rank(red) > primary_rank(yellow)
    assert primary_rank(yellow) > primary_rank(ungoverned)


def test_primary_rank_not_assessed_flag_ranks_as_ungoverned() -> None:
    # not_assessed is normally filtered out by `classify` before reaching
    # queue_clauses, but primary_rank must still be safe/defensive: it never
    # ranks above a flag with any zone.
    not_assessed = _flag(flag_type="not_assessed", zone=None)
    yellow = _flag(zone="yellow")
    assert primary_rank(yellow) > primary_rank(not_assessed)


def test_primary_rank_ties_are_deterministic_by_flag_id() -> None:
    id_a = uuid.UUID("00000000-0000-0000-0000-000000000001")
    id_b = uuid.UUID("00000000-0000-0000-0000-000000000002")
    flag_a = _flag(zone="yellow", flag_id=id_a)
    flag_b = _flag(zone="yellow", flag_id=id_b)

    assert primary_rank(flag_b) > primary_rank(flag_a)
    # Same inputs, same outcome every call.
    assert primary_rank(flag_b) > primary_rank(flag_a)


def test_primary_rank_severity_breaks_ties_within_same_category() -> None:
    """Two flags in the same category still prefer the higher-severity one
    (stance.py's pre-C2 behaviour for same-category flags), before falling
    back to the flag-id tiebreak."""
    low = _flag(zone="yellow", severity="low")
    high = _flag(zone="yellow", severity="high")
    assert primary_rank(high) > primary_rank(low)


# ---------------------------------------------------------------------------
# generate_for_flags integration — classify + queue_clauses(rank=primary_rank)
# ---------------------------------------------------------------------------


def _generate_flag(
    contract_id: uuid.UUID,
    clause_id: uuid.UUID | None,
    flag_type: str = "high_risk",
    severity: str = "high",
    **kwargs: object,
) -> FlagDTO:
    return FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type=flag_type,
        severity=severity,
        source="deterministic",
        char_start=0,
        char_end=10,
        detail=kwargs.pop("detail", {}),
        matched_rule_id=None,
        created_at=datetime.now(UTC),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_generate_for_flags_routes_skipped_and_secondary_flags() -> None:
    """A mixed batch — not_assessed, missing, dependency, and one ordinary
    flag — only redlines the ordinary flag; the other three are recorded as
    skipped (with their reasons), or (dependency) never redlined on its own
    and absent from `skipped` -- though, as of task 5.6, it is still read
    as a secondary issue on the ordinary flag's own redline, not dropped
    entirely."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = MagicMock()
    contract.id = contract_id
    contract.contract_type = "nda"
    contract.counterparty_id = uuid.uuid4()
    contract.party_role = "vendor"
    contract.paper_origin = "own"
    contract.context = None

    ordinary = _generate_flag(contract_id, clause_id)
    not_assessed = _generate_flag(contract_id, clause_id, flag_type="not_assessed")
    missing = _generate_flag(contract_id, None, flag_type="missing")
    dependency = _generate_flag(contract_id, clause_id, flag_type="dependency")

    clause = MagicMock()
    clause.id = clause_id
    clause.clause_type = "indemnification"
    clause.text = "Indemnification clause text."
    clause.char_start = 0

    resolved = MagicMock()
    resolved.rules = {}
    resolved.pinned_version_ids = []
    resolved.context_notices = []

    redline_out = MagicMock()
    redline_out.replacement_text = "Revised text."
    redline_out.explanation = "Explanation."
    redline_out.counterparty_comment = "Comment."
    redline_out.alternatives = []

    render_result = MagicMock()
    render_result.tracked_changes = []
    render_result.interference_detected = False
    render_result.unanchored = False

    persisted = SimpleNamespace(id=uuid.uuid4())
    persist_mock = AsyncMock(return_value=(persisted, MagicMock()))

    with (
        patch(f"{_GENERATE_MODULE}.routing.resolve", new=AsyncMock(return_value=resolved)),
        patch(
            f"{_GENERATE_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(
            f"{_GENERATE_MODULE}.nms_repo.get_counterparty_pattern",
            new=AsyncMock(return_value=None),
        ),
        patch(
            f"{_GENERATE_MODULE}.llm_call.generate_redline",
            return_value=redline_out,
        ) as generate_mock,
        patch(f"{_GENERATE_MODULE}.render.render", return_value=render_result),
        patch(f"{_GENERATE_MODULE}.persist.persist_redline", new=persist_mock),
        patch(
            f"{_GENERATE_MODULE}.redline_repo.get_existing_redline_for_clause",
            new=AsyncMock(return_value=None),
        ),
    ):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _nested():
            yield

        _session = AsyncMock()
        _session.begin_nested = MagicMock(side_effect=_nested)
        result = await generate_for_flags(
            _session,
            contract,
            [ordinary, not_assessed, missing, dependency],
            "balanced",
            analysis_run_id=None,
        )

    assert result.redlines == [persisted]
    generate_mock.assert_called_once()
    reasons = {entry["flag_id"]: entry["reason"] for entry in result.skipped}
    assert reasons == {
        str(not_assessed.id): "not_assessed",
        str(missing.id): "insertion_disabled",
    }
    assert str(dependency.id) not in reasons


# ---------------------------------------------------------------------------
# Task 6.1 / D3: counterparty_accepted_rung0 (wired for real, task 9.4)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_counterparty_accepted_rung0_still_false_without_history() -> None:
    """No history -> still False, but now because the real query (task
    9.4) finds no matching row, not because of a hard-coded stub."""
    with patch(
        "app.services.redline.eligibility.nms_repo.counterparty_accepted_rung0",
        new=AsyncMock(return_value=False),
    ) as hook:
        assert (
            await counterparty_accepted_rung0(MagicMock(), uuid.uuid4(), "liability_cap") is False
        )
        hook.assert_awaited_once()
    assert await counterparty_accepted_rung0(MagicMock(), None, None) is False


@pytest.mark.asyncio
async def test_counterparty_accepted_rung0_delegates_to_nms_repo() -> None:
    """Task 9.4's actual wiring: the hook forwards session/counterparty_id/
    rule_key verbatim to nms_repo.counterparty_accepted_rung0 and returns
    whatever it returns -- proving the escape hatch is real, not just the
    always-False stub task 6.1 left here."""
    session = MagicMock()
    counterparty_id = uuid.uuid4()
    with patch(
        "app.services.redline.eligibility.nms_repo.counterparty_accepted_rung0",
        new=AsyncMock(return_value=True),
    ) as hook:
        result = await counterparty_accepted_rung0(session, counterparty_id, "liability_cap")
    assert result is True
    hook.assert_awaited_once_with(session, counterparty_id, "liability_cap")


_GENERATE_N11_MODULE = "app.services.redline.generate"


def _n11_green_flag_rule_fixture() -> tuple[
    uuid.UUID, uuid.UUID, uuid.UUID, FlagDTO, SimpleNamespace
]:
    from datetime import UTC, datetime

    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type="high_risk",
        severity="low",
        source="deterministic",
        char_start=0,
        char_end=10,
        detail={},
        matched_rule_id=None,
        rule_key="liability_cap",
        zone="green",
        created_at=datetime.now(UTC),
    )
    from app.schemas.playbook import RulePositionResponse

    now = datetime.now(UTC)

    def _pos(kind: str, rung: int | None, zone: str) -> RulePositionResponse:
        return RulePositionResponse(
            id=uuid.uuid4(),
            rule_id=rule_id,
            kind=kind,
            rung=rung,
            label=f"{kind} {rung}",
            language=f"{kind} language.",
            summary=None,
            zone=zone,
            approver_role_id=None,
            conditions=None,
            give_get=None,
            internal_note=None,
            created_at=now,
            updated_at=now,
        )

    preferred = _pos("preferred", 0, "green")
    yellow_fallback = _pos("fallback", 1, "yellow")
    rule = SimpleNamespace(
        id=rule_id,
        rule_key="liability_cap",
        clause_type="limitation_of_liability",
        positions=[preferred, yellow_fallback],
        objections=[],
        negotiable=True,
        playbook_version_id=uuid.uuid4(),
        position_summary=None,
        risk_rationale=None,
    )
    return contract_id, clause_id, rule_id, flag, rule


@pytest.mark.asyncio
async def test_firm_green_skip_awaits_hook_and_skips_when_false() -> None:
    """D3: the hook is awaited exactly once on the firm-green-skip path,
    and a False return (today's only possible value) still skips the flag."""
    contract_id, clause_id, _rule_id, flag, rule = _n11_green_flag_rule_fixture()
    contract = MagicMock()
    contract.id = contract_id
    contract.counterparty_id = uuid.uuid4()
    contract.context = {}
    contract.current_version_id = None

    clause = MagicMock()
    clause.id = clause_id
    clause.clause_type = "limitation_of_liability"
    clause.text = "Liability clause text."
    clause.char_start = 0

    resolved = MagicMock()
    resolved.rules = [rule]
    resolved.pinned_version_ids = []
    resolved.context_notices = []

    hook_mock = AsyncMock(return_value=False)
    generate_mock = MagicMock()

    with (
        patch(
            f"{_GENERATE_N11_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)
        ),
        patch(
            f"{_GENERATE_N11_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(
            f"{_GENERATE_N11_MODULE}.nms_repo.get_counterparty_pattern",
            new=AsyncMock(return_value=None),
        ),
        patch(f"{_GENERATE_N11_MODULE}.llm_call.generate_redline", new=generate_mock),
        patch(
            f"{_GENERATE_N11_MODULE}.redline_repo.get_existing_redline_for_clause",
            new=AsyncMock(return_value=None),
        ),
        patch(f"{_GENERATE_N11_MODULE}.eligibility.counterparty_accepted_rung0", new=hook_mock),
    ):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _nested():
            yield

        _session = AsyncMock()
        _session.begin_nested = MagicMock(side_effect=_nested)
        result = await generate_for_flags(_session, contract, [flag], "firm", analysis_run_id=None)

    hook_mock.assert_awaited_once()
    generate_mock.assert_not_called()
    assert result.skipped == [{"flag_id": str(flag.id), "reason": "no_better_rung"}]


@pytest.mark.asyncio
async def test_firm_green_skip_does_not_skip_when_hook_returns_true() -> None:
    """D3's actual escape hatch -- proves the wiring both ways, even
    though nothing in today's codebase can make the real hook return True."""
    contract_id, clause_id, _rule_id, flag, rule = _n11_green_flag_rule_fixture()
    contract = MagicMock()
    contract.id = contract_id
    contract.counterparty_id = uuid.uuid4()
    contract.context = {}
    contract.current_version_id = None

    clause = MagicMock()
    clause.id = clause_id
    clause.clause_type = "limitation_of_liability"
    clause.text = "Liability clause text."
    clause.char_start = 0

    resolved = MagicMock()
    resolved.rules = [rule]
    resolved.pinned_version_ids = []
    resolved.context_notices = []

    hook_mock = AsyncMock(return_value=True)
    redline_out = MagicMock()
    redline_out.replacement_text = "Revised text."
    redline_out.explanation = "Explanation."
    redline_out.counterparty_comment = "Comment."
    redline_out.alternatives = []
    render_result = MagicMock()
    render_result.tracked_changes = []
    render_result.interference_detected = False
    render_result.unanchored = False
    persisted = SimpleNamespace(id=uuid.uuid4(), rationale={})

    async def _persist(session, contract_id, counterparty_id, clause_type, flag, *a, **kw):
        return persisted, MagicMock()

    with (
        patch(
            f"{_GENERATE_N11_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)
        ),
        patch(
            f"{_GENERATE_N11_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(
            f"{_GENERATE_N11_MODULE}.nms_repo.get_counterparty_pattern",
            new=AsyncMock(return_value=None),
        ),
        patch(f"{_GENERATE_N11_MODULE}.llm_call.generate_redline", return_value=redline_out),
        patch(f"{_GENERATE_N11_MODULE}.render.render", return_value=render_result),
        patch(f"{_GENERATE_N11_MODULE}.persist.persist_redline", new=_persist),
        patch(
            f"{_GENERATE_N11_MODULE}.redline_repo.get_existing_redline_for_clause",
            new=AsyncMock(return_value=None),
        ),
        patch(f"{_GENERATE_N11_MODULE}.eligibility.counterparty_accepted_rung0", new=hook_mock),
    ):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _nested():
            yield

        _session = AsyncMock()
        _session.begin_nested = MagicMock(side_effect=_nested)
        result = await generate_for_flags(_session, contract, [flag], "firm", analysis_run_id=None)

    hook_mock.assert_awaited_once()
    assert result.skipped == []
    assert len(result.redlines) == 1
