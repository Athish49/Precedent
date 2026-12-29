"""Tests for task 5.2 / P2-D + N2 — deterministic validators, their wiring
into ``generate.py``'s per-flag LLM path (one retry on a hard fail) and
``operations.refine`` (same checks, same one retry).

No LLM calls anywhere: ``llm_call.generate_redline``/``gateway.call_structured``
are always mocked or faked (``tests/fake_llm.FakeLLMGateway``).
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.llm.schemas.redline import RedlineOut
from app.schemas.analysis import FlagDTO
from app.services.redline import glossary, validators
from app.services.redline import operations as ops_module
from app.services.redline.generate import _generate_render_and_open
from app.services.redline.render import RenderResult
from tests.fake_llm import FakeLLMGateway

_GEN_MODULE = "app.services.redline.generate"


@pytest.fixture(autouse=True)
def _default_reviewer_pattern():
    """generate_for_flags also fetches
    nms_repo.get_reviewer_pattern now; a bare AsyncMock session can't
    answer that query, so give it the same "no history" default as
    get_counterparty_pattern unless a test overrides it."""
    with patch(f"{_GEN_MODULE}.nms_repo.get_reviewer_pattern", new=AsyncMock(return_value=None)):
        yield


# ---------------------------------------------------------------------------
# validators.check — one positive + one negative case per check
# ---------------------------------------------------------------------------


def test_empty_replacement_is_a_hard_fail() -> None:
    hard_fail, warnings = validators.check("Original clause text.", "   ")
    assert hard_fail == validators.HARD_FAIL_EMPTY
    assert warnings == []


def test_nonempty_replacement_is_not_a_hard_fail() -> None:
    hard_fail, _ = validators.check("Original clause text.", "Revised clause text.")
    assert hard_fail is None


def test_identical_after_normalisation_is_a_hard_fail() -> None:
    original = 'The Vendor shall provide "Confidential Information" promptly.'
    # Curly quotes + extra whitespace + case change only -- same text.
    replacement = "the   vendor shall provide “confidential information” promptly."
    hard_fail, warnings = validators.check(original, replacement)
    assert hard_fail == validators.HARD_FAIL_IDENTICAL
    assert warnings == []


def test_genuinely_different_replacement_is_not_identical() -> None:
    hard_fail, _ = validators.check(
        "The Vendor shall indemnify Customer.",
        "The Vendor shall indemnify Customer and its affiliates.",
    )
    assert hard_fail is None


def test_dropped_numeric_value_warns() -> None:
    original = "The term of this Agreement is 36 months."
    replacement = "The term of this Agreement is set by the parties."
    _, warnings = validators.check(original, replacement)
    assert {"code": "value_dropped", "value": "36 months"} in warnings


def test_retained_numeric_value_does_not_warn() -> None:
    original = "The term of this Agreement is 36 months."
    replacement = "The term of this Agreement shall be 36 months from the Effective Date."
    _, warnings = validators.check(original, replacement)
    assert not any(w["code"] == "value_dropped" for w in warnings)


def test_dropped_value_explained_by_position_language_does_not_warn() -> None:
    original = "Liability is capped at $1,000,000."
    replacement = "Liability is capped at the amount specified in the preferred position."
    _, warnings = validators.check(
        original,
        replacement,
        position_language="Liability shall be capped at $1,000,000 per claim.",
    )
    assert not any(w["code"] == "value_dropped" for w in warnings)


def test_defined_term_dropped_warns() -> None:
    original = '"Confidential Information" means any non-public data disclosed by either party.'
    replacement = "Any non-public data disclosed by either party shall be protected."
    terms = glossary.defined_terms(original)
    _, warnings = validators.check(original, replacement, terms=terms)
    assert {"code": "term_dropped", "term": "Confidential Information"} in warnings


def test_defined_term_retained_does_not_warn() -> None:
    original = '"Confidential Information" means any non-public data disclosed by either party.'
    replacement = (
        '"Confidential Information" shall mean any non-public data disclosed by either party.'
    )
    terms = glossary.defined_terms(original)
    _, warnings = validators.check(original, replacement, terms=terms)
    assert not any(w["code"] == "term_dropped" for w in warnings)


def test_newly_introduced_defined_term_warns() -> None:
    original = "The parties shall act in good faith."
    replacement = (
        'The parties shall act in good faith under "Applicable Law" means the law of Delaware.'
    )
    terms = glossary.defined_terms(original)
    _, warnings = validators.check(original, replacement, terms=terms)
    assert {"code": "term_introduced", "term": "Applicable Law"} in warnings


def test_term_present_in_glossary_is_not_introduced() -> None:
    original = '"Effective Date" means the date of execution.'
    replacement = '"Effective Date" means the date both parties countersign.'
    terms = glossary.defined_terms(original)
    _, warnings = validators.check(original, replacement, terms=terms)
    assert not any(w["code"] == "term_introduced" for w in warnings)


def test_unfilled_bracket_placeholder_warns() -> None:
    _, warnings = validators.check("Original.", "The cap shall be [amount].")
    assert {"code": "unfilled_placeholder", "placeholder": "[amount]"} in warnings


def test_unfilled_mustache_placeholder_warns() -> None:
    _, warnings = validators.check("Original.", "The cap shall be {{amount}}.")
    assert {"code": "unfilled_placeholder", "placeholder": "{{amount}}"} in warnings


def test_filled_text_has_no_placeholder_warning() -> None:
    _, warnings = validators.check("Original.", "The cap shall be $1,000.")
    assert not any(w["code"] == "unfilled_placeholder" for w in warnings)


def test_alternative_identical_to_replacement_warns() -> None:
    _, warnings = validators.check(
        "Original.",
        "Revised clause text.",
        alternatives=["Revised clause text.", "Something else entirely."],
    )
    assert any(w["code"] == "duplicate_alternative" for w in warnings)


def test_distinct_alternatives_do_not_warn() -> None:
    _, warnings = validators.check(
        "Original.",
        "Revised clause text.",
        alternatives=["Something else entirely.", "A third option."],
    )
    assert not any(w["code"] == "duplicate_alternative" for w in warnings)


# ---------------------------------------------------------------------------
# Task 5.3 / N4: S2 re-check (red-line matcher + parameter zone) and N3's
# placeholder fill.
# ---------------------------------------------------------------------------


def _red_line(
    key: str = "no_unlimited_liability", phrases: list[str] | None = None
) -> SimpleNamespace:
    """Duck-typed ``RedLineResponse`` -- ``layer1_structural.find_red_line_matches``
    only reads ``condition_type``/``condition`` by attribute access."""
    return SimpleNamespace(
        id=uuid.uuid4(),
        key=key,
        condition_type="phrase",
        condition={"any": phrases or ["unlimited liability"]},
    )


def _rule_with_red_lines(red_lines: list) -> SimpleNamespace:
    return SimpleNamespace(red_lines=red_lines, parameters=[])


def test_breaching_value_retained_when_flagged_quote_still_in_replacement() -> None:
    """The spec's own example: a replacement that still contains '36
    months' (the flagged quote) warns breaching_value_retained."""
    _, warnings = validators.check(
        "The term of this Agreement is 36 months.",
        "The term of this Agreement shall remain 36 months from execution.",
        flagged_quote="36 months",
    )
    assert {"code": "breaching_value_retained", "value": "36 months", "where": "replacement"} in (
        warnings
    )


def test_no_breaching_value_retained_when_value_actually_changed() -> None:
    _, warnings = validators.check(
        "The term of this Agreement is 36 months.",
        "The term of this Agreement shall be 12 months from execution.",
        flagged_quote="36 months",
    )
    assert not any(w["code"] == "breaching_value_retained" for w in warnings)


def test_breaching_value_retained_in_alternative_warns() -> None:
    _, warnings = validators.check(
        "The term of this Agreement is 36 months.",
        "The term of this Agreement shall be 12 months.",
        alternatives=["The term remains 36 months as before."],
        flagged_quote="36 months",
    )
    assert {
        "code": "breaching_value_retained",
        "value": "36 months",
        "where": "alternative:0",
    } in warnings


def test_phrase_red_line_in_alternative_warns() -> None:
    """A phrase red line (task 8.1's public, negation-guarded matcher) that
    still fires on an alternative is warned -- even though the replacement
    itself is clean."""
    rule = _rule_with_red_lines([_red_line(phrases=["unlimited liability"])])
    _, warnings = validators.check(
        "Vendor shall have unlimited liability for all damages.",
        "Vendor's liability shall be capped at fees paid.",
        alternatives=["Vendor shall nonetheless retain unlimited liability for gross negligence."],
        rule=rule,
    )
    assert any(w["code"] == "red_line_match" and w["where"] == "alternative:0" for w in warnings)


def test_phrase_red_line_absent_from_replacement_does_not_warn() -> None:
    rule = _rule_with_red_lines([_red_line(phrases=["unlimited liability"])])
    _, warnings = validators.check(
        "Vendor shall have unlimited liability for all damages.",
        "Vendor's liability shall be capped at fees paid.",
        rule=rule,
    )
    assert not any(w["code"] == "red_line_match" for w in warnings)


def test_negation_guarded_phrase_in_replacement_does_not_warn() -> None:
    """The negation guard (task 4.3 item 2, reused here via
    ``layer1_structural.find_red_line_matches``) suppresses a negated
    match -- "Nothing in this Agreement shall impose unlimited liability"
    must not warn."""
    rule = _rule_with_red_lines([_red_line(phrases=["unlimited liability"])])
    _, warnings = validators.check(
        "Original clause.",
        "Nothing in this Agreement shall impose unlimited liability on either party.",
        rule=rule,
    )
    assert not any(w["code"] == "red_line_match" for w in warnings)


def test_fill_placeholder_from_contract_field_via_rule_parameter_field_key() -> None:
    """Task 5.3 / N3: a `[X]`/`[amount]` placeholder is filled from
    ``contract_field`` via ``rule_parameter.field_key`` -- a code-level
    substitution, not sent to an LLM."""
    parameter = SimpleNamespace(key="cap_amount", label="Cap amount", field_key="liability_cap_usd")
    rule = SimpleNamespace(parameters=[parameter])
    filled = validators.fill_placeholders(
        "Liability shall be capped at [cap_amount].",
        rule,
        {"liability_cap_usd": "$1,000,000"},
    )
    assert filled == "Liability shall be capped at $1,000,000."


def test_placeholder_left_unfilled_and_warned_when_no_field_value() -> None:
    parameter = SimpleNamespace(key="cap_amount", label="Cap amount", field_key="liability_cap_usd")
    rule = SimpleNamespace(parameters=[parameter])
    filled = validators.fill_placeholders("Liability shall be capped at [cap_amount].", rule, {})
    assert filled == "Liability shall be capped at [cap_amount]."
    _, warnings = validators.check("Original.", filled)
    assert {"code": "unfilled_placeholder", "placeholder": "[cap_amount]"} in warnings


def test_placeholder_left_unfilled_when_ambiguous_match() -> None:
    """Two field-bound parameters both plausibly named by the same generic
    placeholder -- fail-safe: leave it, never guess which one."""
    p1 = SimpleNamespace(key="cap_amount", label="Cap amount", field_key="liability_cap_usd")
    p2 = SimpleNamespace(
        key="cap_amount_secondary", label="Secondary cap amount", field_key="other_cap"
    )
    rule = SimpleNamespace(parameters=[p1, p2])
    filled = validators.fill_placeholders(
        "Liability shall be capped at [cap_amount].",
        rule,
        {"liability_cap_usd": "$1,000,000", "other_cap": "$500,000"},
    )
    assert filled == "Liability shall be capped at [cap_amount]."


# ---------------------------------------------------------------------------
# Task 5.4 / N5: cross-reference integrity.
# ---------------------------------------------------------------------------


def test_invented_cross_reference_not_in_source_warns() -> None:
    """A Section reference the replacement invents out of thin air -- not
    present anywhere in the original or the position language -- warns,
    even with no `valid_section_numbers` supplied (the spec's own
    example)."""
    _, warnings = validators.check(
        "The parties shall act in good faith.",
        "The parties shall act in good faith, subject to Section 9.9.",
    )
    assert {
        "code": "invented_cross_reference",
        "reference": "Section 9.9",
        "reason": "not_in_source",
    } in warnings


def test_external_gdpr_article_reference_is_never_flagged() -> None:
    """`Article N of GDPR`-style external references are skipped
    entirely -- never compared against the contract's own structure, with
    or without `valid_section_numbers`."""
    _, warnings = validators.check(
        "The parties shall comply with data protection law.",
        "The parties shall comply with Article 5 of GDPR.",
        valid_section_numbers={"1", "2", "3"},
    )
    assert not any(w["code"] == "invented_cross_reference" for w in warnings)


def test_child_section_reference_resolves() -> None:
    """A reference to a child section_number (task 7.9 / U2's dotted/
    parenthesised child paths) that was already present in the original
    resolves cleanly against `valid_section_numbers` and does not warn."""
    original = "Confidentiality obligations are set out in Section 5.2(a)."
    replacement = "Confidentiality obligations remain as set out in Section 5.2(a)."
    _, warnings = validators.check(
        original,
        replacement,
        valid_section_numbers={"1", "5", "5.2", "5.2(a)", "5.2(b)"},
    )
    assert not any(w["code"] == "invented_cross_reference" for w in warnings)


def test_cross_reference_not_resolving_against_section_numbers_warns() -> None:
    """A reference carried over verbatim from the original (so it passes
    the "was it in the source" half) still warns when it does not resolve
    against the contract's actual section_numbers -- fail-safe per plan
    §0 item 10."""
    original = "See Section 12.4 for further detail."
    replacement = "See Section 12.4 for further detail on this point."
    _, warnings = validators.check(
        original,
        replacement,
        valid_section_numbers={"1", "2", "3"},
    )
    assert {
        "code": "invented_cross_reference",
        "reference": "Section 12.4",
        "reason": "unresolved",
    } in warnings


def test_cross_reference_carried_over_from_original_does_not_warn() -> None:
    _, warnings = validators.check(
        "See Section 4 for the notice procedure.",
        "See Section 4 for the applicable notice procedure.",
    )
    assert not any(w["code"] == "invented_cross_reference" for w in warnings)


def test_cross_reference_from_position_language_does_not_warn() -> None:
    _, warnings = validators.check(
        "Liability is capped at $1,000,000.",
        "Liability is capped as set out in Section 8.1.",
        position_language="Liability shall be capped per Section 8.1.",
    )
    assert not any(w["code"] == "invented_cross_reference" for w in warnings)


def test_clause_reference_style_also_checked() -> None:
    _, warnings = validators.check(
        "The parties shall act in good faith.",
        "The parties shall act in good faith, subject to Clause 14.",
    )
    assert {
        "code": "invented_cross_reference",
        "reference": "Clause 14",
        "reason": "not_in_source",
    } in warnings


def test_no_valid_section_numbers_skips_resolution_half_only() -> None:
    """With `valid_section_numbers=None`, a reference that's actually in
    the source never warns -- the "does it resolve" half is simply
    skipped, not treated as an automatic failure."""
    _, warnings = validators.check(
        "See Section 7 for termination rights.",
        "See Section 7 for the parties' termination rights.",
    )
    assert not any(w["code"] == "invented_cross_reference" for w in warnings)


def test_dropped_cross_reference_does_not_double_warn_as_value_dropped() -> None:
    """Dropping a Section reference entirely is the existing `_CROSSREF_WORDS`
    exclusion's territory (task 5.2), not this check's -- confirms the two
    checks stay partitioned as the module docstring for `_CROSSREF_WORDS`
    promises."""
    _, warnings = validators.check(
        "This is governed by Section 5.2.",
        "This is governed by the terms set out above.",
    )
    assert not any(w["code"] == "value_dropped" and "5" in w.get("value", "") for w in warnings)
    assert not any(w["code"] == "invented_cross_reference" for w in warnings)


# ---------------------------------------------------------------------------
# generate.py's phase-2 retry — _generate_and_render
# ---------------------------------------------------------------------------


def _flag() -> FlagDTO:
    return FlagDTO(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=uuid.uuid4(),
        flag_type="missing_clause",
        severity="high",
        source="deterministic",
        char_start=None,
        char_end=None,
        detail={},
        matched_rule_id=None,
        rule_key=None,
        red_line_id=None,
        clause_key=None,
        analysis_run_id=None,
        created_at=datetime.now(UTC),
    )


def _redline_out(replacement: str) -> RedlineOut:
    return RedlineOut(
        replacement_text=replacement,
        alternatives=[],
        explanation="Explanation.",
        counterparty_comment="Comment.",
    )


def _render_result() -> RenderResult:
    return RenderResult(tracked_changes=[], interference_detected=False, unanchored=True)


def _call_generate_and_render(clause_text: str = "Original clause text.") -> tuple:
    return _generate_render_and_open(
        clause_text,
        _flag(),
        None,  # preferred_language
        "nms context",
        "balanced",
        [],  # fallback_positions
        None,  # hold_reason
        None,  # rule
        None,  # context
        0,  # clause_char_start
    )[:3]


@pytest.mark.asyncio
async def test_generate_and_render_fills_placeholder_from_field_values() -> None:
    """Task 5.3 / N3: `_generate_and_render` fills a placeholder in the
    model's own output using `field_values`/`rule`, before render runs."""
    parameter = SimpleNamespace(key="cap_amount", label="Cap amount", field_key="liability_cap_usd")
    rule = SimpleNamespace(parameters=[parameter], red_lines=[])
    model_output = _redline_out("Liability shall be capped at [cap_amount].")
    captured_render_text: list[str] = []

    def _fake_render(clause_text, replacement_text, flag, clause_char_start=None, **_kwargs):
        captured_render_text.append(replacement_text)
        return _render_result()

    with (
        patch(f"{_GEN_MODULE}.llm_call.generate_redline", return_value=model_output),
        patch(f"{_GEN_MODULE}.render.render", side_effect=_fake_render),
    ):
        redline_out, _rr, _warnings, *_ = _generate_render_and_open(
            "Original clause text.",
            _flag(),
            None,  # preferred_language
            "nms context",
            "balanced",
            [],  # fallback_positions
            None,  # hold_reason
            rule,
            None,  # context
            0,  # clause_char_start
            field_values={"liability_cap_usd": "$1,000,000"},
        )

    assert redline_out.replacement_text == "Liability shall be capped at $1,000,000."
    assert captured_render_text == ["Liability shall be capped at $1,000,000."]


@pytest.mark.asyncio
async def test_bad_then_good_retries_exactly_once() -> None:
    bad = _redline_out("")
    good = _redline_out("Revised clause text.")
    with (
        patch(f"{_GEN_MODULE}.llm_call.generate_redline", side_effect=[bad, good]) as mock_gen,
        patch(f"{_GEN_MODULE}.render.render", return_value=_render_result()),
    ):
        redline_out, _rr, warnings = _call_generate_and_render()

    assert mock_gen.call_count == 2
    assert redline_out.replacement_text == "Revised clause text."
    assert warnings == []


@pytest.mark.asyncio
async def test_good_first_call_makes_no_retry() -> None:
    good = _redline_out("Revised clause text.")
    with (
        patch(f"{_GEN_MODULE}.llm_call.generate_redline", side_effect=[good]) as mock_gen,
        patch(f"{_GEN_MODULE}.render.render", return_value=_render_result()),
    ):
        redline_out, _rr, warnings = _call_generate_and_render()

    assert mock_gen.call_count == 1
    assert redline_out.replacement_text == "Revised clause text."
    assert warnings == []


@pytest.mark.asyncio
async def test_always_empty_raises_validation_error_after_one_retry() -> None:
    bad = _redline_out("")
    with (
        patch(f"{_GEN_MODULE}.llm_call.generate_redline", side_effect=[bad, bad]) as mock_gen,
        patch(f"{_GEN_MODULE}.render.render", return_value=_render_result()),
        pytest.raises(validators.RedlineValidationError),
    ):
        _call_generate_and_render()

    assert mock_gen.call_count == 2


@pytest.mark.asyncio
async def test_always_identical_persists_with_hard_fail_code_after_one_retry() -> None:
    clause_text = "Original clause text."
    identical = _redline_out(clause_text)
    with (
        patch(
            f"{_GEN_MODULE}.llm_call.generate_redline", side_effect=[identical, identical]
        ) as mock_gen,
        patch(f"{_GEN_MODULE}.render.render", return_value=_render_result()),
    ):
        redline_out, _rr, warnings = _call_generate_and_render(clause_text)

    assert mock_gen.call_count == 2
    assert redline_out.replacement_text == clause_text
    assert {"code": validators.HARD_FAIL_IDENTICAL} in warnings


# ---------------------------------------------------------------------------
# generate_for_flags — end-to-end wiring (empty -> failed; identical ->
# persisted with warning + input_hash=None)
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _nested_transaction():
    yield


def _make_session() -> AsyncMock:
    session = AsyncMock()
    session.begin_nested = MagicMock(side_effect=_nested_transaction)
    return session


def _make_contract() -> MagicMock:
    c = MagicMock()
    c.id = uuid.uuid4()
    c.counterparty_id = uuid.uuid4()
    c.context = None
    c.current_version_id = uuid.uuid4()
    return c


def _make_clause(clause_id: uuid.UUID) -> MagicMock:
    c = MagicMock()
    c.id = clause_id
    c.clause_type = "indemnification"
    c.text = "Original clause text."
    c.char_start = 0
    c.text_sha256 = None
    return c


def _make_resolved() -> MagicMock:
    r = MagicMock()
    r.rules = {}
    r.pinned_version_ids = []
    r.context_notices = []
    return r


def _make_flag_for_contract(contract_id: uuid.UUID, clause_id: uuid.UUID) -> FlagDTO:
    return FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type="missing_clause",
        severity="high",
        source="deterministic",
        char_start=0,
        char_end=10,
        detail={},
        matched_rule_id=None,
        rule_key=None,
        red_line_id=None,
        clause_key=None,
        analysis_run_id=None,
        created_at=datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_empty_replacement_lands_in_failed_not_persisted() -> None:
    from app.services.redline.generate import generate_for_flags

    contract = _make_contract()
    clause_id = uuid.uuid4()
    clause = _make_clause(clause_id)
    flag = _make_flag_for_contract(contract.id, clause_id)
    bad = _redline_out("")

    with (
        patch(
            f"{_GEN_MODULE}.routing.resolve_pinned",
            new=AsyncMock(return_value=_make_resolved()),
        ),
        patch(
            f"{_GEN_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_GEN_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(
            f"{_GEN_MODULE}.redline_repo.get_existing_redline_for_clause",
            new=AsyncMock(return_value=None),
        ),
        patch(f"{_GEN_MODULE}.redline_repo.delete_proposed_for_clause_in_run", new=AsyncMock()),
        patch(f"{_GEN_MODULE}.llm_call.generate_redline", return_value=bad),
        patch(f"{_GEN_MODULE}.persist.persist_redline", new=AsyncMock()) as persist_mock,
    ):
        session = _make_session()
        result = await generate_for_flags(session, contract, [flag], "balanced", None)

    assert result.redlines == []
    assert len(result.failed) == 1
    assert result.failed[0]["flag_id"] == str(flag.id)
    persist_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_identical_replacement_persists_with_warning_and_null_input_hash() -> None:
    from app.services.redline.generate import generate_for_flags

    contract = _make_contract()
    clause_id = uuid.uuid4()
    clause = _make_clause(clause_id)
    flag = _make_flag_for_contract(contract.id, clause_id)
    identical = _redline_out(clause.text)
    persisted = SimpleNamespace(id=uuid.uuid4(), rationale={})
    persist_mock = AsyncMock(return_value=(persisted, MagicMock()))

    with (
        patch(
            f"{_GEN_MODULE}.routing.resolve_pinned",
            new=AsyncMock(return_value=_make_resolved()),
        ),
        patch(
            f"{_GEN_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_GEN_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(
            f"{_GEN_MODULE}.redline_repo.get_existing_redline_for_clause",
            new=AsyncMock(return_value=None),
        ),
        patch(f"{_GEN_MODULE}.redline_repo.delete_proposed_for_clause_in_run", new=AsyncMock()),
        patch(f"{_GEN_MODULE}.llm_call.generate_redline", return_value=identical),
        patch(f"{_GEN_MODULE}.persist.persist_redline", new=persist_mock),
    ):
        session = _make_session()
        result = await generate_for_flags(session, contract, [flag], "balanced", None)

    assert result.failed == []
    assert len(result.redlines) == 1
    assert persisted.rationale["validation_warnings"] == [{"code": validators.HARD_FAIL_IDENTICAL}]
    _, kwargs = persist_mock.call_args
    assert kwargs["input_hash"] is None


# ---------------------------------------------------------------------------
# operations.refine — same checks, same one retry
# ---------------------------------------------------------------------------


class _SequencedGateway(FakeLLMGateway):
    """Returns each of *outputs* in order, one per call, for the given task."""

    def __init__(self, task: str, outputs: list) -> None:
        super().__init__()
        self._task = task
        self._outputs = list(outputs)

    def call_structured(self, task, messages, response_model, cache_prefix=None):  # type: ignore[override]
        self.calls.append({"method": "call_structured", "task": task, "messages": messages})
        return self._outputs.pop(0)


def _refine_redline(original_text: str = "Original clause text.") -> MagicMock:
    r = MagicMock()
    r.status = "proposed"
    r.replacement_text = "Prior replacement."
    r.explanation = "Prior explanation."
    r.counterparty_comment = "Prior comment."
    r.alternatives = []
    r.rationale = {}
    r.position = "preferred"
    r.position_id = None
    # Task 5.5: refine now looks up redline.flag_id/clause_id (to re-select
    # the counterparty objection and re-run render/validators against the
    # current rung) -- a bare MagicMock's auto-created attributes are
    # truthy, which would otherwise make refine try to load a real Flag/
    # Clause through the plain `AsyncMock()` session these tests use.
    r.flag_id = None
    r.clause_id = None
    return r


@pytest.mark.asyncio
async def test_refine_bad_then_good_retries_exactly_once() -> None:
    bad = _redline_out("")
    good = _redline_out("Refined replacement text.")
    fake = _SequencedGateway("redline_refine", [bad, good])
    r = _refine_redline()
    session = AsyncMock()

    with patch.object(ops_module, "gateway", fake):
        result = await ops_module.refine(session, r, "Original clause text.", "Tighten it.")

    assert len(fake.calls) == 2
    assert result.replacement_text == "Refined replacement text."


@pytest.mark.asyncio
async def test_refine_always_empty_raises_without_mutating_redline() -> None:
    bad = _redline_out("")
    fake = _SequencedGateway("redline_refine", [bad, bad])
    r = _refine_redline()
    original_text = r.replacement_text
    session = AsyncMock()

    with (
        patch.object(ops_module, "gateway", fake),
        pytest.raises(validators.RedlineValidationError),
    ):
        await ops_module.refine(session, r, "Original clause text.", "Tighten it.")

    assert len(fake.calls) == 2
    assert r.replacement_text == original_text


@pytest.mark.asyncio
async def test_refine_always_identical_persists_warning() -> None:
    original_text = "Original clause text."
    identical = _redline_out(original_text)
    fake = _SequencedGateway("redline_refine", [identical, identical])
    r = _refine_redline()
    session = AsyncMock()

    with patch.object(ops_module, "gateway", fake):
        result = await ops_module.refine(session, r, original_text, "Tighten it.")

    assert len(fake.calls) == 2
    assert result.rationale["validation_warnings"] == [{"code": validators.HARD_FAIL_IDENTICAL}]


@pytest.mark.asyncio
async def test_refine_good_first_call_makes_no_retry() -> None:
    good = _redline_out("Refined replacement text.")
    fake = _SequencedGateway("redline_refine", [good])
    r = _refine_redline()
    session = AsyncMock()

    with patch.object(ops_module, "gateway", fake):
        result = await ops_module.refine(session, r, "Original clause text.", "Tighten it.")

    assert len(fake.calls) == 1
    assert result.rationale["validation_warnings"] == []


# ---------------------------------------------------------------------------
# worst_candidate_zone -- found during the "modified" green-edit-verification
# review: unlike `_candidate_zone` (stops at the first parseable token in an
# unordered set, so its answer could vary run to run), this re-parses every
# candidate token and returns the worst, so a caller re-verifying an edited
# text can't be fooled by an unrelated, safely-ignorable number happening to
# be the one iteration landed on.
# ---------------------------------------------------------------------------


def _duration_parameter(
    *, unit: str = "months", green_limit: float = 12, yellow_limit: float = 24
) -> SimpleNamespace:
    return SimpleNamespace(
        value_type="duration_days",
        unit=unit,
        direction="lower_is_better",
        green_limit=green_limit,
        yellow_limit=yellow_limit,
        context_overrides=None,
    )


def test_worst_candidate_zone_picks_the_worst_of_several_tokens() -> None:
    """Two parseable values, one green and one red -- the worse (red) one
    wins, not whichever `_extract_values`'s set iteration happens to
    produce first."""
    parameter = _duration_parameter(green_limit=12, yellow_limit=24)
    text = "capped at 10 months, or 36 months for data breaches"

    assert validators.worst_candidate_zone(text, parameter, {}) == "red"


def test_worst_candidate_zone_all_green_is_green() -> None:
    parameter = _duration_parameter(green_limit=12, yellow_limit=24)
    text = "capped at 6 months, or 10 months for data breaches"

    assert validators.worst_candidate_zone(text, parameter, {}) == "green"


def test_worst_candidate_zone_no_parseable_token_is_none() -> None:
    parameter = _duration_parameter()
    assert validators.worst_candidate_zone("no numbers here at all", parameter, {}) is None


def test_worst_candidate_zone_unwraps_parenthesized_digit_before_unit() -> None:
    """'three (3) months'-style drafting puts the digit inside parens
    immediately before its own unit word -- `_VALUE_RE`'s duration branch
    can't bridge the closing paren, so without unwrapping it first, only
    the bare '3' is extracted and misread against *this parameter's* own
    declared unit (days) instead of the unit actually written (months)."""
    parameter = _duration_parameter(unit="days", green_limit=30, yellow_limit=60)

    assert validators.worst_candidate_zone("due within three (3) months", parameter, {}) == "red"


def test_worst_candidate_zone_unwraps_parenthesized_digit_matching_unit() -> None:
    parameter = _duration_parameter(unit="months", green_limit=12, yellow_limit=24)

    assert (
        validators.worst_candidate_zone("capped at thirty-six (36) months", parameter, {}) == "red"
    )


def test_worst_candidate_zone_hyphenated_duration_not_misread() -> None:
    """'a 3-month notice period' -- the hyphen between the digit and its
    unit word defeats `_VALUE_RE`'s duration branch exactly like the
    parenthetical case, extracting a bare '3' that would otherwise be
    misread against this parameter's own declared unit (days: 3 <= 30 is
    green) instead of the 3 *months* actually written (90-ish days,
    red)."""
    parameter = _duration_parameter(unit="days", green_limit=30, yellow_limit=60)

    assert validators.worst_candidate_zone("a 3-month notice period", parameter, {}) == "red"


def test_worst_candidate_zone_scale_word_duration_not_misread() -> None:
    """'3 calendar months' -- same failure mode, with a scale word
    ('calendar') splitting the digit from its unit instead of a hyphen."""
    parameter = _duration_parameter(unit="days", green_limit=30, yellow_limit=60)

    assert validators.worst_candidate_zone("within 3 calendar months", parameter, {}) == "red"


def test_worst_candidate_zone_dropped_million_scale_is_unverified_not_green() -> None:
    """'$5 million' -- `_VALUE_RE` extracts only the bare '$5', dropping
    the scale word entirely and understating the real value by six orders
    of magnitude. There is no safe way to multiply the scale back in here
    (that would be exactly the kind of guess plan §0 item 10 rules out),
    so a clean-looking 'green' from the understated value is downgraded to
    'yellow' (unverified) rather than trusted."""
    parameter = SimpleNamespace(
        value_type="currency_usd",
        unit=None,
        direction="lower_is_better",
        green_limit=1_000_000,
        yellow_limit=2_000_000,
        context_overrides=None,
    )

    assert validators.worst_candidate_zone("capped at $5 million", parameter, {}) == "yellow"
