"""Unit tests for T-050 / task 4.6 / task 3.14 — toggle_fallback, refine,
record_decision, and the P1-D/C7 state-machine + exception-dedup rewrite."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.llm.schemas.redline import AlternativeProposal, EditOut, RedlineOut
from app.db.models.exception import PlaybookException
from app.db.models.nms import DecisionEvent
from app.db.models.redline import Redline
from app.services.approvals import resolver as approvals_resolver
from app.services.approvals.resolver import Approver
from app.services.contract_analysis import layer1_structural
from app.services.redline import operations as ops_module
from app.services.redline.operations import (
    AcknowledgeRequiredError,
    InvalidRungError,
    LadderHoldError,
    RedlineNotProposedError,
    jump_to_rung,
    record_decision,
    refine,
    toggle_fallback,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _default_rule_lookups():
    """Task 5.5: ``toggle_fallback``/``refine`` now unconditionally resolve
    the rule behind ``redline.position_id`` (to re-select the counterparty
    objection and re-run the validators) via
    ``operations._lookup_rule_and_position``, which calls
    ``playbook_repo.get_rule_position``/``get_rule``, and, when a rule is
    found, ``contract_repo.get_contract``. Most tests in this file use a
    bare ``AsyncMock()`` session that was never meant to answer those real
    DB calls -- left unpatched, ``session.execute(...)`` on that mock
    returns another mock (truthy, not ``None``), which would make
    ``_lookup_rule_and_position`` believe a real rule was found and crash
    deeper in (e.g. iterating a ``MagicMock``'s ``.objections``). This
    autouse default makes every such call resolve to "nothing found"
    unless a test's own ``with patch.object(...)`` overrides one of these
    three targets for its duration -- exactly the tests that care about a
    real rule/position already do that.

    Bug fix (this task): ``playbook_repo.get_red_line`` joins this same
    default set -- ``record_decision``'s own gate-reconciliation sweep now
    calls it (for both the primary, position-less/red-line path and the
    per-secondary-flag pass) in tests that never had any reason to care
    about it before this task; left unpatched, the same bare-``AsyncMock``
    hazard this fixture's own docstring describes would otherwise surface
    there as an unawaited-coroutine warning instead of a clean "no red
    line" default.
    """
    with (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=None)
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=None)),
        patch.object(
            ops_module.playbook_repo, "get_rule_with_children", new=AsyncMock(return_value=None)
        ),
        patch.object(ops_module.contract_repo, "get_contract", new=AsyncMock(return_value=None)),
        patch.object(ops_module.playbook_repo, "get_red_line", new=AsyncMock(return_value=None)),
    ):
        yield


def _mock_session(*, flag: object | None = None) -> AsyncMock:
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()
    # ``operations._create_exception_for_acceptance`` loads the redline's
    # flag (if any) with ``session.get`` (task 3.14) -- default to "no flag"
    # so existing tests that never set ``flag_id`` keep working unchanged.
    session.get = AsyncMock(return_value=flag)
    return session


def _flag_row(
    *,
    flag_id: uuid.UUID | None = None,
    rule_key: str | None = "liability_cap",
    red_line_id: uuid.UUID | None = None,
    parameter_values: dict | None = None,
    clause_key: uuid.UUID | None = None,
    clause_type: str | None = "liability",
    non_negotiable: bool = False,
    zone: str = "yellow",
    detail: dict | None = None,
    position_id: uuid.UUID | None = None,
) -> SimpleNamespace:
    """A stand-in for the ORM ``Flag`` row ``_create_exception_for_acceptance``
    loads via ``session.get`` -- a plain namespace (not a real ``Flag``) so
    ``FlagDTO.model_validate(..., from_attributes=True)`` reads it the same
    way it would read the real ORM row."""
    return SimpleNamespace(
        id=flag_id or uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=None,
        flag_type="deviation",
        severity="high",
        source="deterministic",
        char_start=None,
        char_end=None,
        detail=detail if detail is not None else {},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
        rule_key=rule_key,
        zone=zone,
        position_id=position_id,
        red_line_id=red_line_id,
        parameter_values=parameter_values or {},
        non_negotiable=non_negotiable,
        needs_review=False,
        needs_judgment=False,
        clause_key=clause_key,
        clause_type=clause_type,
        analysis_run_id=None,
        playbook_version_id=None,
    )


def _redline(
    position: str = "preferred",
    replacement_text: str = "Revised clause text.",
    alternatives: list[dict] | None = None,
    explanation: str = "Changed for protection.",
    counterparty_comment: str = "We propose the following.",
    status: str = "proposed",
    stance_mode: str = "balanced",
    position_id: uuid.UUID | None = None,
    rationale: dict | None = None,
    flag_id: uuid.UUID | None = None,
    clause_key: uuid.UUID | None = None,
    contract_id: uuid.UUID | None = None,
) -> Redline:
    if alternatives is None:
        # Task 4.6: alternatives always carry a "rung" (and, when generated
        # from a real playbook position, a "position_id") so toggle_fallback
        # can step through them in order and write "fallback_<rung>" —
        # reconcile_alternatives stamps these at generation time.
        alternatives = [
            {"label": "Option A", "text": "Fallback clause text.", "position_id": None, "rung": 1},
            {"label": "Option B", "text": "Another alternative.", "position_id": None, "rung": 2},
        ]
    r = Redline(
        contract_id=contract_id or uuid.uuid4(),
        flag_id=flag_id,
        clause_key=clause_key,
        position_id=position_id,
        stance_mode=stance_mode,
        position=position,
        replacement_text=replacement_text,
        tracked_changes=[],
        alternatives=alternatives,
        explanation=explanation,
        counterparty_comment=counterparty_comment,
        rationale=rationale if rationale is not None else {},
        status=status,
    )
    return r


def _canned_redline_out(replacement: str = "Refined replacement text.") -> RedlineOut:
    return RedlineOut(
        replacement_text=replacement,
        alternatives=[
            AlternativeProposal(label="Option A", text="Alt A text."),
            AlternativeProposal(label="Option B", text="Alt B text."),
        ],
        explanation="Refined explanation.",
        counterparty_comment="Refined comment.",
    )


# ---------------------------------------------------------------------------
# toggle_fallback — preferred → fallback_1 (task 4.6 item 3: rung-stepping,
# never the bare literal "fallback" the widened CHECK constraint rejects)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_toggle_fallback_preferred_to_fallback_swaps_text() -> None:
    session = _mock_session()
    r = _redline(position="preferred", replacement_text="Preferred text.")

    original_fallback_text = r.alternatives[0]["text"]
    await toggle_fallback(session, r, "Original clause.")

    assert r.replacement_text == original_fallback_text


@pytest.mark.asyncio
async def test_toggle_fallback_preferred_to_fallback_sets_fallback_1() -> None:
    """The exact bug task 1.3's agent flagged: position must become
    'fallback_1', not the bare literal 'fallback' (which the widened
    ck_redline_position check from migration 012 rejects)."""
    session = _mock_session()
    r = _redline(position="preferred")
    await toggle_fallback(session, r, "Original clause.")
    assert r.position == "fallback_1"


@pytest.mark.asyncio
async def test_toggle_fallback_preferred_to_fallback_updates_tracked_changes() -> None:
    session = _mock_session()
    r = _redline(position="preferred", replacement_text="Preferred text.")
    await toggle_fallback(session, r, "Original clause.")
    assert isinstance(r.tracked_changes, list)
    assert len(r.tracked_changes) > 0


@pytest.mark.asyncio
async def test_toggle_fallback_preferred_to_fallback_calls_flush() -> None:
    session = _mock_session()
    r = _redline(position="preferred")
    await toggle_fallback(session, r, "Original clause.")
    session.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_toggle_fallback_sets_position_id_from_alternative() -> None:
    """toggling moves to the alternative's own position_id, not the vacated one."""
    session = _mock_session()
    next_position_id = uuid.uuid4()
    r = _redline(
        position="preferred",
        position_id=uuid.uuid4(),
        alternatives=[
            {
                "label": "Fallback 1",
                "text": "Fallback text.",
                "position_id": str(next_position_id),
                "rung": 1,
            },
        ],
    )
    await toggle_fallback(session, r, "Original clause.")
    assert r.position_id == next_position_id


# ---------------------------------------------------------------------------
# toggle_fallback — steps one rung at a time; twice reaches fallback_2
# (task 4.6 "Done when": toggling twice reaches fallback_2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_toggle_fallback_twice_reaches_fallback_2() -> None:
    session = _mock_session()
    r = _redline(position="preferred", replacement_text="Preferred text.")

    await toggle_fallback(session, r, "Original.")
    assert r.position == "fallback_1"

    await toggle_fallback(session, r, "Original.")
    assert r.position == "fallback_2"


@pytest.mark.asyncio
async def test_toggle_fallback_twice_moves_to_second_alternative_text() -> None:
    session = _mock_session()
    second_alt_text = "Another alternative."
    r = _redline(position="preferred")

    await toggle_fallback(session, r, "Original.")
    await toggle_fallback(session, r, "Original.")

    assert r.replacement_text == second_alt_text


@pytest.mark.asyncio
async def test_toggle_fallback_cycles_back_to_preferred() -> None:
    """With exactly one alternative, repeated toggles degenerate to the old
    reversible two-state swap: preferred -> fallback_1 -> preferred -> ..."""
    session = _mock_session()
    r = _redline(
        position="preferred",
        replacement_text="Preferred text.",
        alternatives=[
            {"label": "Fallback 1", "text": "Fallback text.", "position_id": None, "rung": 1},
        ],
    )
    original_preferred = r.replacement_text

    await toggle_fallback(session, r, "Original.")
    assert r.position == "fallback_1"

    await toggle_fallback(session, r, "Original.")
    assert r.position == "preferred"
    assert r.replacement_text == original_preferred


# ---------------------------------------------------------------------------
# toggle_fallback — no alternatives raises ValueError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_toggle_fallback_no_alternatives_raises() -> None:
    session = _mock_session()
    r = _redline(position="preferred", alternatives=[])

    with pytest.raises(ValueError, match="No fallback alternative available"):
        await toggle_fallback(session, r, "Original clause.")


@pytest.mark.asyncio
async def test_toggle_fallback_no_alternatives_raises_ladder_hold_error() -> None:
    """Plan §B2 C1: the exception is the typed LadderHoldError (a ValueError
    subclass, so the test above keeps passing), not a bare ValueError —
    this is what redlines.py's route maps to HTTP 409 ``ladder_hold``."""
    session = _mock_session()
    r = _redline(position="preferred", alternatives=[])

    with pytest.raises(LadderHoldError):
        await toggle_fallback(session, r, "Original clause.")


# ---------------------------------------------------------------------------
# toggle_fallback — task 6.1 / N11, step 3: confirm gate on a stance-hidden
# (soft-empty) rung.
# ---------------------------------------------------------------------------


def _n11_position(
    *,
    position_id: uuid.UUID | None = None,
    rule_id: uuid.UUID,
    kind: str = "fallback",
    rung: int | None = 1,
    zone: str = "green",
    label: str = "Fallback",
    language: str = "Fallback language.",
    conditions: dict | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=position_id or uuid.uuid4(),
        rule_id=rule_id,
        kind=kind,
        rung=rung,
        zone=zone,
        label=label,
        language=language,
        conditions=conditions,
    )


def _n11_rule(rule_id: uuid.UUID, positions: list) -> SimpleNamespace:
    return SimpleNamespace(id=rule_id, rule_key="liability_cap", positions=positions, objections=[])


def _patch_rule_lookup(rule_id: uuid.UUID, position_id: uuid.UUID | None, rule: SimpleNamespace):
    """``toggle_fallback`` resolves the rule behind ``redline.position_id``
    via ``_resolve_rule_with_children`` -- ``get_rule_position`` (for the
    rule_id) then ``get_rule_with_children`` (the full rule, with
    ``.positions``)."""
    position = SimpleNamespace(id=position_id, rule_id=rule_id)
    return (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position)
        ),
        patch.object(
            ops_module.playbook_repo, "get_rule_with_children", new=AsyncMock(return_value=rule)
        ),
    )


@pytest.mark.asyncio
async def test_toggle_fallback_soft_empty_yellow_rung_needs_confirm() -> None:
    """Firm stance, redline sitting at rung 0 (preferred), with no
    alternatives queued (soft-empty: its only fallback rung is yellow,
    hidden by the firm stance's zone policy) -- toggling without
    confirm=True is refused."""
    rule_id = uuid.uuid4()
    pref_id = uuid.uuid4()
    yellow_id = uuid.uuid4()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(position_id=pref_id, rule_id=rule_id, kind="preferred", rung=0),
            _n11_position(
                position_id=yellow_id, rule_id=rule_id, kind="fallback", rung=1, zone="yellow"
            ),
        ],
    )
    r = _redline(position="preferred", position_id=pref_id, alternatives=[], stance_mode="firm")

    session = _mock_session()
    patches = _patch_rule_lookup(rule_id, pref_id, rule)
    with patches[0], patches[1]:
        with pytest.raises(ops_module.NeedsConfirmError):
            await toggle_fallback(session, r, "Original clause.")

    # No state change on refusal.
    assert r.position == "preferred"
    assert r.alternatives == []


@pytest.mark.asyncio
async def test_toggle_fallback_soft_empty_yellow_rung_with_confirm_succeeds() -> None:
    rule_id = uuid.uuid4()
    pref_id = uuid.uuid4()
    yellow_id = uuid.uuid4()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=pref_id,
                rule_id=rule_id,
                kind="preferred",
                rung=0,
                language="Preferred text.",
            ),
            _n11_position(
                position_id=yellow_id,
                rule_id=rule_id,
                kind="fallback",
                rung=1,
                zone="yellow",
                language="Fallback 1 text.",
            ),
        ],
    )
    r = _redline(
        position="preferred",
        position_id=pref_id,
        replacement_text="Preferred text.",
        alternatives=[],
        stance_mode="firm",
        rationale={"ladder_notices": {"hold_reason": "no_offerable_rung"}},
    )

    session = _mock_session()
    patches = _patch_rule_lookup(rule_id, pref_id, rule)
    with patches[0], patches[1]:
        result = await toggle_fallback(session, r, "Original clause.", confirm=True)

    assert result.position == "fallback_1"
    assert result.position_id == yellow_id
    assert result.replacement_text == "Fallback 1 text."
    # The confirmed move must clear the stance-only hold -- see D2's
    # record_decision interaction, proven end to end below.
    assert "hold_reason" not in (result.rationale.get("ladder_notices") or {})


@pytest.mark.asyncio
async def test_toggle_fallback_non_negotiable_rule_still_raises_ladder_hold() -> None:
    """A genuinely non-negotiable rule's toggle/offer attempts still get
    ladder_hold, not needs_confirm -- even with a yellow rung present,
    since nothing is ever offerable on a non-negotiable rule regardless of
    stance (``select_offered_positions``'s own non_negotiable branch never
    computes stance_hidden at all)."""
    rule_id = uuid.uuid4()
    pref_id = uuid.uuid4()
    rule = SimpleNamespace(
        id=rule_id,
        rule_key="liability_cap",
        negotiable=False,
        positions=[
            _n11_position(position_id=pref_id, rule_id=rule_id, kind="preferred", rung=0),
            _n11_position(rule_id=rule_id, kind="fallback", rung=1, zone="yellow"),
        ],
        objections=[],
    )
    r = _redline(position="preferred", position_id=pref_id, alternatives=[], stance_mode="firm")

    session = _mock_session()
    patches = _patch_rule_lookup(rule_id, pref_id, rule)
    with patches[0], patches[1]:
        with pytest.raises(LadderHoldError):
            await toggle_fallback(session, r, "Original clause.")


@pytest.mark.asyncio
async def test_toggle_confirm_then_accept_creates_exception() -> None:
    """D2: a confirmed toggle into a stance-hidden yellow rung, followed by
    an accept, must still reach the existing "accepting a yellow-zone rung
    opens a playbook_exception" path -- proving the confirmed toggle's own
    hold_reason clear actually prevents record_decision's (out-of-scope)
    LadderHoldError check from blocking it."""
    rule_id = uuid.uuid4()
    pref_id = uuid.uuid4()
    yellow_id = uuid.uuid4()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=pref_id,
                rule_id=rule_id,
                kind="preferred",
                rung=0,
                language="Preferred text.",
            ),
            _n11_position(
                position_id=yellow_id,
                rule_id=rule_id,
                kind="fallback",
                rung=1,
                zone="yellow",
                language="Fallback 1 text.",
                label="Fallback 1",
            ),
        ],
    )
    r = _redline(
        position="preferred",
        position_id=pref_id,
        replacement_text="Preferred text.",
        alternatives=[],
        stance_mode="firm",
        rationale={"ladder_notices": {"hold_reason": "no_offerable_rung"}},
    )

    session = _mock_session()
    patches = _patch_rule_lookup(rule_id, pref_id, rule)
    with patches[0], patches[1]:
        r = await toggle_fallback(session, r, "Original clause.", confirm=True)
    assert r.position == "fallback_1"

    position = _mock_rule_position(rule_id, yellow_id, zone="yellow", approver_role_id=uuid.uuid4())
    playbook_rule = _mock_playbook_rule(rule_id, rule_key="liability_cap")
    with (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position)
        ),
        patch.object(
            ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=playbook_rule)
        ),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            ops_module.exception_repo, "create_exception", new=AsyncMock(side_effect=lambda s, e: e)
        ) as create_exception_mock,
    ):
        redline_out, event = await record_decision(
            session, r, uuid.uuid4(), "liability", "accepted", "Fallback 1 text."
        )

    assert redline_out.status == "accepted"
    create_exception_mock.assert_awaited_once()


# ---------------------------------------------------------------------------
# P1-D: toggle/refine/decision only operate on a 'proposed' redline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_toggle_fallback_after_accept_raises_not_proposed() -> None:
    session = _mock_session()
    r = _redline(status="accepted")

    with pytest.raises(RedlineNotProposedError):
        await toggle_fallback(session, r, "Original clause.")

    # No mutation on refusal.
    assert r.status == "accepted"
    session.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_refine_after_accept_raises_not_proposed() -> None:
    session = _mock_session()
    r = _redline(status="rejected")

    with pytest.raises(RedlineNotProposedError):
        await refine(session, r, "Original clause.", "Make it shorter.")

    session.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_record_decision_second_decision_raises_not_proposed() -> None:
    """A redline already decided cannot be decided again -- this is what
    stops a double accept from ever creating a second decision_event /
    playbook_exception pair through the normal route."""
    session = _mock_session()
    r = _redline(status="accepted")

    with pytest.raises(RedlineNotProposedError):
        await record_decision(session, r, uuid.uuid4(), "liability", "rejected", None)

    assert r.status == "accepted"


# ---------------------------------------------------------------------------
# refine
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refine_calls_llm_exactly_once() -> None:
    session = _mock_session()
    r = _redline()
    canned = _canned_redline_out()

    with patch.object(ops_module, "gateway") as mock_gw:
        mock_gw.call_structured.return_value = canned
        await refine(session, r, "Original clause.", "Make it mutual.")

    assert mock_gw.call_structured.call_count == 1


@pytest.mark.asyncio
async def test_refine_uses_correct_task_name() -> None:
    session = _mock_session()
    r = _redline()
    canned = _canned_redline_out()

    with patch.object(ops_module, "gateway") as mock_gw:
        mock_gw.call_structured.return_value = canned
        await refine(session, r, "Original clause.", "Make it mutual.")

    call_args = mock_gw.call_structured.call_args
    assert call_args[0][0] == "redline_refine"


@pytest.mark.asyncio
async def test_refine_updates_replacement_text() -> None:
    session = _mock_session()
    r = _redline(replacement_text="Old proposal.")
    canned = _canned_redline_out(replacement="New refined text.")

    with patch.object(ops_module, "gateway") as mock_gw:
        mock_gw.call_structured.return_value = canned
        await refine(session, r, "Original clause.", "Shorten it.")

    assert r.replacement_text == "New refined text."


# ---------------------------------------------------------------------------
# Task 5.10 / P2-A part 2 step 6: refine returns anchored edits
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refine_applies_anchored_edits_against_current_replacement() -> None:
    """When the model returns `edits` instead of a flat `replacement_text`,
    refine resolves them (via `llm_call.resolve_edits`, the same helper the
    generate path uses) against `redline.replacement_text` -- the current
    proposal this refine is revising -- and writes the result."""
    session = _mock_session()
    r = _redline(replacement_text="Vendor shall pay all costs.")
    canned = RedlineOut(
        replacement_text="",
        edits=[EditOut(find="all costs", replace="reasonable costs")],
        alternatives=[
            AlternativeProposal(label="Option A", text="Alt A text."),
            AlternativeProposal(label="Option B", text="Alt B text."),
        ],
        explanation="Narrowed scope.",
        counterparty_comment="We propose narrowing cost liability.",
    )

    with patch.object(ops_module, "gateway") as mock_gw:
        mock_gw.call_structured.return_value = canned
        await refine(session, r, "Original clause.", "Narrow the cost obligation.")

    assert mock_gw.call_structured.call_count == 1
    assert r.replacement_text == "Vendor shall pay reasonable costs."
    assert r.rationale["validation_warnings"] == []


@pytest.mark.asyncio
async def test_refine_anchor_edit_not_found_retries_then_records_warning() -> None:
    """An edit whose `find` doesn't match the current replacement, even
    after refine's own one retry, must not raise -- the refine still
    succeeds, with the failure recorded in `rationale.validation_warnings`
    (never silently dropped)."""
    session = _mock_session()
    r = _redline(replacement_text="Vendor shall pay all costs.")
    bad = RedlineOut(
        replacement_text="",
        edits=[EditOut(find="nonexistent phrase", replace="reasonable costs")],
        alternatives=[
            AlternativeProposal(label="Option A", text="Alt A text."),
            AlternativeProposal(label="Option B", text="Alt B text."),
        ],
        explanation="Narrowed scope.",
        counterparty_comment="We propose narrowing cost liability.",
    )

    with patch.object(ops_module, "gateway") as mock_gw:
        mock_gw.call_structured.return_value = bad
        await refine(session, r, "Original clause.", "Narrow the cost obligation.")

    # One call from refine's own normal flow, plus llm_call.resolve_edits'
    # internal one-retry-on-failure -- never an unbounded retry loop, and
    # never an exception out of `refine`.
    assert mock_gw.call_structured.call_count == 2
    assert r.replacement_text == "Vendor shall pay all costs."  # unresolved -> left unchanged
    warnings = r.rationale["validation_warnings"]
    assert any(w.get("code") == "anchor_edit_failed" for w in warnings)


@pytest.mark.asyncio
async def test_refine_updates_tracked_changes() -> None:
    session = _mock_session()
    r = _redline(replacement_text="Old proposal.")
    canned = _canned_redline_out(replacement="Completely different text.")

    with patch.object(ops_module, "gateway") as mock_gw:
        mock_gw.call_structured.return_value = canned
        await refine(session, r, "Original clause.", "Rewrite it.")

    assert isinstance(r.tracked_changes, list)
    assert len(r.tracked_changes) > 0


@pytest.mark.asyncio
async def test_refine_updates_explanation_and_comment() -> None:
    session = _mock_session()
    r = _redline()
    canned = _canned_redline_out()

    with patch.object(ops_module, "gateway") as mock_gw:
        mock_gw.call_structured.return_value = canned
        await refine(session, r, "Original.", "Adjust.")

    assert r.explanation == "Refined explanation."
    assert r.counterparty_comment == "Refined comment."


@pytest.mark.asyncio
async def test_refine_calls_flush() -> None:
    session = _mock_session()
    r = _redline()
    canned = _canned_redline_out()

    with patch.object(ops_module, "gateway") as mock_gw:
        mock_gw.call_structured.return_value = canned
        await refine(session, r, "Original.", "Change something.")

    session.flush.assert_awaited_once()


# ---------------------------------------------------------------------------
# refine keeps the ladder intact (audit: refine used to store raw model
# alternatives with position_id/rung = None, so a later toggle wrote a
# mislabeled "preferred" over fallback text)
# ---------------------------------------------------------------------------


def _rule_position(rung: int, language: str, label: str) -> MagicMock:
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    pos = MagicMock()
    pos.id = uuid.uuid4()
    pos.rule_id = uuid.uuid4()
    pos.kind = "fallback"
    pos.rung = rung
    pos.label = label
    pos.language = language
    pos.summary = None
    pos.zone = "yellow"
    pos.approver_role_id = None
    pos.conditions = None
    pos.give_get = None
    pos.internal_note = None
    pos.parameter_values = None
    pos.created_at = now
    pos.updated_at = now
    return pos


def _laddered_redline() -> tuple[Redline, MagicMock, MagicMock, AsyncMock]:
    """A preferred-rung redline with two position-backed fallback rungs, as
    persist.py stores it, plus a get_rule_position mock resolving them."""
    fb1 = _rule_position(1, "Canonical fallback 1.", "Fallback 1")
    fb2 = _rule_position(2, "Canonical fallback 2.", "Fallback 2")
    r = _redline(
        position="preferred",
        position_id=uuid.uuid4(),
        replacement_text="Preferred text.",
        alternatives=[
            {"label": "Fallback 1", "text": "FB1 text.", "position_id": str(fb1.id), "rung": 1},
            {"label": "Fallback 2", "text": "FB2 text.", "position_id": str(fb2.id), "rung": 2},
        ],
    )
    by_id = {fb1.id: fb1, fb2.id: fb2}
    lookup = AsyncMock(side_effect=lambda _s, pid: by_id.get(pid))
    return r, fb1, fb2, lookup


@pytest.mark.asyncio
async def test_refine_preserves_position_id_and_rung_on_alternatives() -> None:
    session = _mock_session()
    r, fb1, fb2, lookup = _laddered_redline()
    original_position_id = r.position_id

    with (
        patch.object(ops_module, "gateway") as mock_gw,
        patch.object(ops_module.playbook_repo, "get_rule_position", new=lookup),
    ):
        mock_gw.call_structured.return_value = _canned_redline_out()
        await refine(session, r, "Original.", "Tighten it.")

    assert [a["rung"] for a in r.alternatives] == [1, 2]
    assert [a["position_id"] for a in r.alternatives] == [str(fb1.id), str(fb2.id)]
    # Model wording survives.
    assert [a["text"] for a in r.alternatives] == ["Alt A text.", "Alt B text."]
    # Refined text stays on the current rung.
    assert r.position == "preferred"
    assert r.position_id == original_position_id


@pytest.mark.asyncio
async def test_refine_then_toggle_reaches_fallback_1_not_mislabeled_preferred() -> None:
    """The exact audit scenario: refine, then toggle. Before the fix the
    toggle wrote position='preferred' / position_id=None over fallback text."""
    session = _mock_session()
    r, fb1, _fb2, lookup = _laddered_redline()

    with (
        patch.object(ops_module, "gateway") as mock_gw,
        patch.object(ops_module.playbook_repo, "get_rule_position", new=lookup),
    ):
        mock_gw.call_structured.return_value = _canned_redline_out()
        await refine(session, r, "Original.", "Tighten it.")

    await toggle_fallback(session, r, "Original.")

    assert r.position == "fallback_1"
    assert r.position_id == fb1.id
    assert r.replacement_text == "Alt A text."


@pytest.mark.asyncio
async def test_refine_with_short_model_response_keeps_canonical_rung_text() -> None:
    session = _mock_session()
    r, _fb1, fb2, lookup = _laddered_redline()
    thin = RedlineOut(
        replacement_text="Refined.",
        alternatives=[AlternativeProposal(label="Only one", text="Only alt.")],
        explanation="x",
        counterparty_comment="y",
    )

    with (
        patch.object(ops_module, "gateway") as mock_gw,
        patch.object(ops_module.playbook_repo, "get_rule_position", new=lookup),
    ):
        mock_gw.call_structured.return_value = thin
        await refine(session, r, "Original.", "Tighten it.")

    assert len(r.alternatives) == 2
    assert r.alternatives[1]["position_id"] == str(fb2.id)
    assert r.alternatives[1]["text"] == "Canonical fallback 2."


@pytest.mark.asyncio
async def test_toggle_refine_toggle_reaches_fallback_2() -> None:
    """Refining mid-ladder (queue rotated to [fallback_2, preferred]) keeps
    the queue's order and slots: the next toggle reaches fallback_2, and the
    one after returns to a correctly-labelled preferred rung."""
    session = _mock_session()
    r, fb1, fb2, lookup = _laddered_redline()
    preferred_id = r.position_id

    await toggle_fallback(session, r, "Original.")
    assert r.position == "fallback_1"

    with (
        patch.object(ops_module, "gateway") as mock_gw,
        patch.object(ops_module.playbook_repo, "get_rule_position", new=lookup),
    ):
        mock_gw.call_structured.return_value = _canned_redline_out(replacement="Refined FB1.")
        await refine(session, r, "Original.", "Tighten it.")

    assert r.position == "fallback_1"
    assert r.position_id == fb1.id
    assert [a["rung"] for a in r.alternatives] == [2, 0]

    await toggle_fallback(session, r, "Original.")
    assert r.position == "fallback_2"
    assert r.position_id == fb2.id

    await toggle_fallback(session, r, "Original.")
    assert r.position == "preferred"
    assert r.position_id == preferred_id


@pytest.mark.asyncio
async def test_refine_free_form_path_stamps_sequential_rungs() -> None:
    """No position-backed alternatives (no rule matched): no DB lookups, and
    the reconciled alternatives get rungs 1..n so toggling still works."""
    session = _mock_session()
    r = _redline(position="preferred")
    lookup = AsyncMock()

    with (
        patch.object(ops_module, "gateway") as mock_gw,
        patch.object(ops_module.playbook_repo, "get_rule_position", new=lookup),
    ):
        mock_gw.call_structured.return_value = _canned_redline_out()
        await refine(session, r, "Original.", "Tighten it.")

    lookup.assert_not_awaited()
    assert [a["rung"] for a in r.alternatives] == [1, 2]
    assert all(a["position_id"] is None for a in r.alternatives)

    await toggle_fallback(session, r, "Original.")
    assert r.position == "fallback_1"


# ---------------------------------------------------------------------------
# Task 5.5 / P2-G + C4: toggle/refine re-select the counterparty objection
# for the current rung, and refresh rationale (validation_warnings etc).
# ---------------------------------------------------------------------------


def _full_rule_position(
    rule_id: uuid.UUID, rung: int, language: str = "Rung language.", zone: str = "yellow"
) -> MagicMock:
    pos = MagicMock()
    pos.id = uuid.uuid4()
    pos.rule_id = rule_id
    pos.kind = "preferred" if rung == 0 else "fallback"
    pos.rung = rung
    pos.label = f"Rung {rung}"
    pos.language = language
    pos.zone = zone
    return pos


def _full_rule_objection(
    rule_id: uuid.UUID, recommended_position_id: uuid.UUID, response: str
) -> MagicMock:
    obj = MagicMock()
    obj.id = uuid.uuid4()
    obj.rule_id = rule_id
    obj.recommended_position_id = recommended_position_id
    obj.response = response
    return obj


def _patched_rule_lookup(positions: list[MagicMock], rule: MagicMock):
    """Mocks for ``playbook_repo.get_rule_position``/``get_rule_with_children``
    good enough to drive ``operations._resolve_rule_with_children``: resolve
    any of *positions*' own ids back to themselves, and any resulting
    ``rule_id`` back to *rule* (which should carry ``.positions``/
    ``.objections``/``.parameters``)."""
    by_id = {p.id: p for p in positions}
    get_position = AsyncMock(side_effect=lambda _s, pid: by_id.get(pid))
    get_rule_children = AsyncMock(return_value=rule)
    return get_position, get_rule_children


@pytest.mark.asyncio
async def test_toggle_swaps_objection_to_match_new_rung() -> None:
    """The counterparty comment's objection must recommend the rung the
    redline is actually on. Before the fix, the objection was chosen once
    at generation (lowest offered fallback) and never revisited -- toggling
    left a stale comment behind."""
    rule_id = uuid.uuid4()
    pref = _full_rule_position(rule_id, rung=0, language="Preferred language.")
    fb1 = _full_rule_position(rule_id, rung=1, language="Fallback 1 language.")
    obj_pref = _full_rule_objection(rule_id, pref.id, "We hold the preferred position.")
    obj_fb1 = _full_rule_objection(rule_id, fb1.id, "We can move to fallback 1.")

    rule = MagicMock()
    rule.id = rule_id
    rule.positions = [pref, fb1]
    rule.objections = [obj_pref, obj_fb1]
    rule.parameters = []

    get_position, get_rule_children = _patched_rule_lookup([pref, fb1], rule)

    session = _mock_session()
    r = _redline(
        position="preferred",
        position_id=pref.id,
        counterparty_comment="We hold the preferred position.",
        alternatives=[
            {
                "label": "Fallback 1",
                "text": "Fallback text.",
                "position_id": str(fb1.id),
                "rung": 1,
            },
        ],
    )

    with (
        patch.object(ops_module.playbook_repo, "get_rule_position", new=get_position),
        patch.object(ops_module.playbook_repo, "get_rule_with_children", new=get_rule_children),
    ):
        await toggle_fallback(session, r, "Original clause.")

    assert r.position == "fallback_1"
    assert r.objection_id == obj_fb1.id
    assert r.counterparty_comment == "We can move to fallback 1."


@pytest.mark.asyncio
async def test_refine_keeps_playbook_objection_response_over_model_comment() -> None:
    """When an objection matches the redline's current rung, refine keeps
    that objection's own curated ``response`` -- the model's fresh
    ``counterparty_comment`` never silently overwrites a deliberately-
    written playbook response."""
    rule_id = uuid.uuid4()
    fb1 = _full_rule_position(rule_id, rung=1, language="Fallback 1 language.")
    obj_fb1 = _full_rule_objection(rule_id, fb1.id, "Playbook-curated response for fallback 1.")

    rule = MagicMock()
    rule.id = rule_id
    rule.positions = [fb1]
    rule.objections = [obj_fb1]
    rule.parameters = []

    get_position, get_rule_children = _patched_rule_lookup([fb1], rule)

    session = _mock_session()
    r = _redline(position="fallback_1", position_id=fb1.id)
    canned = _canned_redline_out()
    canned.counterparty_comment = "Model's fresh comment."

    with (
        patch.object(ops_module, "gateway") as mock_gw,
        patch.object(ops_module.playbook_repo, "get_rule_position", new=get_position),
        patch.object(ops_module.playbook_repo, "get_rule_with_children", new=get_rule_children),
    ):
        mock_gw.call_structured.return_value = canned
        await refine(session, r, "Original clause.", "Tighten it.")

    assert r.objection_id == obj_fb1.id
    assert r.counterparty_comment == "Playbook-curated response for fallback 1."


@pytest.mark.asyncio
async def test_refine_falls_back_to_model_comment_when_no_objection_matches() -> None:
    """With no objection recommending the current rung, refine keeps the
    model's own fresh comment -- never a forced, non-matching canned one."""
    session = _mock_session()
    r = _redline(position="preferred")
    canned = _canned_redline_out()
    canned.counterparty_comment = "Model's fresh comment."

    with patch.object(ops_module, "gateway") as mock_gw:
        mock_gw.call_structured.return_value = canned
        await refine(session, r, "Original clause.", "Tighten it.")

    assert r.objection_id is None
    assert r.counterparty_comment == "Model's fresh comment."


@pytest.mark.asyncio
async def test_toggle_updates_rationale_validation_warnings() -> None:
    """Task 5.5 step 3: every toggle re-runs the validators and refreshes
    ``rationale`` -- a stale value from a previous rung/call must never
    survive untouched."""
    session = _mock_session()
    r = _redline(
        position="preferred",
        rationale={"validation_warnings": ["STALE_SENTINEL"], "playbook_position": None},
    )

    await toggle_fallback(session, r, "Original clause.")

    assert "validation_warnings" in r.rationale
    assert r.rationale["validation_warnings"] != ["STALE_SENTINEL"]


@pytest.mark.asyncio
async def test_refine_updates_rationale_validation_warnings() -> None:
    session = _mock_session()
    r = _redline(rationale={"validation_warnings": ["STALE_SENTINEL"]})
    canned = _canned_redline_out()

    with patch.object(ops_module, "gateway") as mock_gw:
        mock_gw.call_structured.return_value = canned
        await refine(session, r, "Original clause.", "Tighten it.")

    assert "validation_warnings" in r.rationale
    assert r.rationale["validation_warnings"] != ["STALE_SENTINEL"]


@pytest.mark.asyncio
async def test_refine_prompt_sends_alternative_count_flag_and_rung_language() -> None:
    """Task 5.5 step 4: the refine prompt sends N = len(redline.alternatives)
    rather than a hardcoded "2 or 3", plus the flagged quote and the
    current rung's own playbook language -- none of which the prompt used
    to receive at all."""
    rule_id = uuid.uuid4()
    pref = _full_rule_position(rule_id, rung=0, language="Canonical preferred language.")
    rule = MagicMock()
    rule.id = rule_id
    rule.positions = [pref]
    rule.objections = []
    rule.parameters = []
    get_position, get_rule_children = _patched_rule_lookup([pref], rule)

    session = _mock_session()
    r = _redline(
        position="preferred",
        position_id=pref.id,
        alternatives=[
            {"label": "A", "text": "Alt A.", "position_id": None, "rung": 1},
            {"label": "B", "text": "Alt B.", "position_id": None, "rung": 2},
            {"label": "C", "text": "Alt C.", "position_id": None, "rung": 3},
        ],
    )
    canned = _canned_redline_out()

    with (
        patch.object(ops_module, "gateway") as mock_gw,
        patch.object(ops_module.playbook_repo, "get_rule_position", new=get_position),
        patch.object(ops_module.playbook_repo, "get_rule_with_children", new=get_rule_children),
    ):
        mock_gw.call_structured.return_value = canned
        await refine(session, r, "Original clause.", "Tighten it.")

    user_content = mock_gw.call_structured.call_args[0][1][1]["content"]
    assert "Return exactly 3 alternative(s)" in user_content
    assert "Canonical preferred language." in user_content


# ---------------------------------------------------------------------------
# record_decision — accepted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_decision_accepted_sets_status() -> None:
    session = _mock_session()
    session.add = MagicMock()
    r = _redline(status="proposed")

    redline_out, _ = await record_decision(
        session, r, uuid.uuid4(), "indemnification", "accepted", None
    )

    assert redline_out.status == "accepted"


@pytest.mark.asyncio
async def test_record_decision_accepted_creates_decision_event() -> None:
    session = _mock_session()
    session.add = MagicMock()
    r = _redline(status="proposed")

    # final_text matches the redline's own replacement_text -- a plain
    # accept, not an edit, so the server-side accepted->modified promotion
    # (see record_decision's own docstring) never kicks in.
    _, event = await record_decision(
        session, r, uuid.uuid4(), "indemnification", "accepted", r.replacement_text
    )

    assert isinstance(event, DecisionEvent)
    assert event.outcome == "accepted"
    assert event.final_text == r.replacement_text


# ---------------------------------------------------------------------------
# record_decision — rejected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_decision_rejected_sets_status() -> None:
    session = _mock_session()
    session.add = MagicMock()
    r = _redline(status="proposed")

    redline_out, _ = await record_decision(
        session, r, uuid.uuid4(), "termination", "rejected", None
    )

    assert redline_out.status == "rejected"


@pytest.mark.asyncio
async def test_record_decision_rejected_event_outcome() -> None:
    session = _mock_session()
    session.add = MagicMock()
    r = _redline(status="proposed")

    _, event = await record_decision(session, r, uuid.uuid4(), "termination", "rejected", None)

    assert event.outcome == "rejected"


@pytest.mark.asyncio
async def test_record_decision_accepts_none_counterparty() -> None:
    """Task 4.6 item 6: counterparty_id may be None (unknown counterparty) —
    no zero/nil UUID placeholder."""
    session = _mock_session()
    session.add = MagicMock()
    r = _redline(status="proposed")

    _, event = await record_decision(session, r, None, "indemnification", "accepted", None)

    assert event.counterparty_id is None


# ---------------------------------------------------------------------------
# record_decision — rule/position provenance on the DecisionEvent
# (task 4.6 item 4: rule_id, rule_key, position_id, playbook_version_id)
# ---------------------------------------------------------------------------


def _mock_rule_position(
    rule_id: uuid.UUID,
    position_id: uuid.UUID,
    zone: str = "green",
    approver_role_id: uuid.UUID | None = None,
    label: str = "Fallback 1: 18-month cap",
) -> MagicMock:
    position = MagicMock()
    position.id = position_id
    position.rule_id = rule_id
    position.zone = zone
    position.approver_role_id = approver_role_id
    position.label = label
    return position


def _mock_playbook_rule(
    rule_id: uuid.UUID,
    rule_key: str = "liability_cap",
    playbook_version_id: uuid.UUID | None = None,
) -> MagicMock:
    rule = MagicMock()
    rule.id = rule_id
    rule.rule_key = rule_key
    rule.playbook_version_id = playbook_version_id or uuid.uuid4()
    return rule


@pytest.mark.asyncio
async def test_record_decision_populates_rule_provenance_on_event() -> None:
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    r = _redline(status="proposed", position_id=position_id)

    position = _mock_rule_position(rule_id, position_id)
    rule = _mock_playbook_rule(rule_id)

    session = _mock_session()
    with (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position)
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=rule)),
    ):
        _, event = await record_decision(session, r, uuid.uuid4(), "liability", "accepted", None)

    assert event.rule_id == rule_id
    assert event.rule_key == "liability_cap"
    assert event.position_id == position_id
    assert event.playbook_version_id == rule.playbook_version_id


# ---------------------------------------------------------------------------
# record_decision — accepting a yellow rung creates a playbook_exception
# (task 4.6 item 5)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_accepting_yellow_rung_creates_exception() -> None:
    """C7: the exception row is built via ``resolver.resolve_for_flag`` and
    carries ``flag_id``/``parameter_values``/``clause_key``/``rung`` — not
    the old ``position.approver_role_id``-verbatim, ``parameter_values={}``
    shape."""
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    flag_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    approver_role_id = uuid.uuid4()
    r = _redline(
        status="proposed",
        position_id=position_id,
        replacement_text="Agreed text.",
        flag_id=flag_id,
        clause_key=clause_key,
    )

    position = _mock_rule_position(
        rule_id, position_id, zone="yellow", approver_role_id=uuid.uuid4()
    )
    rule = _mock_playbook_rule(rule_id, rule_key="liability_cap")
    flag = _flag_row(
        flag_id=flag_id,
        rule_key="liability_cap",
        clause_key=clause_key,
        parameter_values={"cap_months": 24},
    )
    approver = Approver(role_key="commercial_counsel", role_id=approver_role_id, sla_hours=24)

    session = _mock_session(flag=flag)
    with (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position)
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=rule)),
        patch.object(ops_module.contract_repo, "get_contract", new=AsyncMock(return_value=None)),
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            ops_module.exception_repo, "create_exception", new=AsyncMock(side_effect=lambda s, e: e)
        ) as create_exception_mock,
    ):
        await record_decision(session, r, uuid.uuid4(), "liability", "accepted", r.replacement_text)

    create_exception_mock.assert_awaited_once()
    created: PlaybookException = create_exception_mock.call_args[0][1]
    assert isinstance(created, PlaybookException)
    assert created.status == "requested"
    assert created.rule_id == rule_id
    assert created.rule_key == "liability_cap"
    assert created.position_id == position_id
    assert created.zone == "yellow"
    assert created.flag_id == flag_id
    assert created.clause_key == clause_key
    assert created.rung == 0
    assert created.parameter_values == {"cap_months": 24}
    assert created.approver_role_id == approver_role_id
    assert created.sla_due_at is not None
    assert created.agreed_text == "Agreed text."
    assert created.dedup_key == "liability_cap|" + str(clause_key)


@pytest.mark.asyncio
async def test_accepting_yellow_rung_with_no_flag_creates_unassigned_exception() -> None:
    """A redline with no linked flag (free-form path) can still be
    accepted at a yellow rung -- no resolver call is made (nothing to
    resolve against), so the row is created ``unassigned``, matching the
    "no approver configured" case rather than crashing."""
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    r = _redline(status="proposed", position_id=position_id, replacement_text="Agreed text.")

    position = _mock_rule_position(rule_id, position_id, zone="yellow")
    rule = _mock_playbook_rule(rule_id, rule_key="liability_cap")

    session = _mock_session(flag=None)
    with (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position)
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=rule)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            ops_module.exception_repo, "create_exception", new=AsyncMock(side_effect=lambda s, e: e)
        ) as create_exception_mock,
    ):
        await record_decision(session, r, uuid.uuid4(), "liability", "accepted", r.replacement_text)

    create_exception_mock.assert_awaited_once()
    created: PlaybookException = create_exception_mock.call_args[0][1]
    assert created.status == "unassigned"
    assert created.approver_role_id is None
    assert created.flag_id is None


@pytest.mark.asyncio
async def test_accepting_green_rung_creates_no_exception() -> None:
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    r = _redline(status="proposed", position_id=position_id)

    position = _mock_rule_position(rule_id, position_id, zone="green")
    rule = _mock_playbook_rule(rule_id)

    session = _mock_session()
    with (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position)
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=rule)),
        patch.object(
            ops_module.exception_repo, "create_exception", new=AsyncMock()
        ) as create_exception_mock,
    ):
        await record_decision(session, r, uuid.uuid4(), "liability", "accepted", None)

    create_exception_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# record_decision — task 6.3 / N15, R7, D8: accepting a yellow rung whose
# own residual zones GREEN suspends the open exception instead of the
# ordinary create/update; a yellow (or missing/unknown) residual keeps the
# C7 behaviour above byte-for-byte.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_accepting_yellow_rung_with_green_residual_suspends_open_exception() -> None:
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    r = _redline(
        status="proposed",
        position_id=position_id,
        clause_key=clause_key,
        rationale={"residual": {"liability_cap": {"zone": "green", "basis": "full", "checks": {}}}},
    )

    position = _mock_rule_position(rule_id, position_id, zone="yellow")
    rule = _mock_playbook_rule(rule_id, rule_key="liability_cap")
    existing_exception = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_id=rule_id,
        rule_key="liability_cap",
        position_id=position_id,
        clause_key=clause_key,
        dedup_key="liability_cap|" + str(clause_key),
        zone="yellow",
        parameter_values={},
        required_info=[],
        rationale="Gate-created.",
        status="requested",
    )

    session = _mock_session(flag=None)
    with (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position)
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=rule)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=existing_exception),
        ),
        patch.object(
            ops_module.exception_repo, "create_exception", new=AsyncMock()
        ) as create_exception_mock,
    ):
        await record_decision(session, r, uuid.uuid4(), "liability", "accepted", r.replacement_text)

    create_exception_mock.assert_not_awaited()
    assert existing_exception.suspended_at is not None
    assert existing_exception.suspended_reason == "green_residual"
    # Never withdrawn, never otherwise touched (D8: suspend, don't withdraw).
    assert existing_exception.status == "requested"


@pytest.mark.asyncio
async def test_accepting_yellow_rung_with_green_residual_and_no_open_exception_is_noop() -> None:
    """No open exception at all (e.g. it was already decided/withdrawn) --
    suspension has nothing to act on; a silent no-op, never a fabricated
    new row."""
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    r = _redline(
        status="proposed",
        position_id=position_id,
        rationale={"residual": {"liability_cap": {"zone": "green", "basis": "full", "checks": {}}}},
    )

    position = _mock_rule_position(rule_id, position_id, zone="yellow")
    rule = _mock_playbook_rule(rule_id, rule_key="liability_cap")

    session = _mock_session(flag=None)
    with (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position)
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=rule)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            ops_module.exception_repo, "create_exception", new=AsyncMock()
        ) as create_exception_mock,
    ):
        await record_decision(session, r, uuid.uuid4(), "liability", "accepted", r.replacement_text)

    create_exception_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_accepting_yellow_rung_with_yellow_residual_still_creates_exception() -> None:
    """A yellow (not green) residual leaves the ordinary C7 create/update
    behaviour untouched -- only a GREEN residual triggers suspension."""
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    r = _redline(
        status="proposed",
        position_id=position_id,
        rationale={
            "residual": {"liability_cap": {"zone": "yellow", "basis": "full", "checks": {}}}
        },
    )

    position = _mock_rule_position(rule_id, position_id, zone="yellow")
    rule = _mock_playbook_rule(rule_id, rule_key="liability_cap")

    session = _mock_session(flag=None)
    with (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position)
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=rule)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            ops_module.exception_repo, "create_exception", new=AsyncMock(side_effect=lambda s, e: e)
        ) as create_exception_mock,
    ):
        await record_decision(session, r, uuid.uuid4(), "liability", "accepted", r.replacement_text)

    create_exception_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_accepting_yellow_rung_with_no_residual_still_creates_exception() -> None:
    """No `rationale["residual"]` at all (pre-6.3 data, or a rule that
    never resolved at generation time) is NOT treated as green -- the
    fail-safe direction is the ordinary yellow-exception path, never a
    guessed suspension."""
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    r = _redline(status="proposed", position_id=position_id, rationale={})

    position = _mock_rule_position(rule_id, position_id, zone="yellow")
    rule = _mock_playbook_rule(rule_id, rule_key="liability_cap")

    session = _mock_session(flag=None)
    with (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position)
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=rule)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            ops_module.exception_repo, "create_exception", new=AsyncMock(side_effect=lambda s, e: e)
        ) as create_exception_mock,
    ):
        await record_decision(session, r, uuid.uuid4(), "liability", "accepted", r.replacement_text)

    create_exception_mock.assert_awaited_once()


# ---------------------------------------------------------------------------
# record_decision — C1: refuse "accepted" at a non-zero rung while the
# ladder is held (rationale.ladder_notices.hold_reason is set)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_decision_accept_at_nonzero_rung_while_held_raises_ladder_hold_error() -> None:
    session = _mock_session()
    r = _redline(
        position="fallback_1",
        rationale={"ladder_notices": {"hold_reason": "non_negotiable"}},
    )

    with pytest.raises(LadderHoldError):
        await record_decision(session, r, uuid.uuid4(), "liability", "accepted", None)

    # No state change on refusal.
    assert r.status == "proposed"
    session.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_record_decision_accept_at_rung_zero_while_held_succeeds() -> None:
    """The ladder being held never blocks accepting the preferred (rung 0)
    position itself — only a move off it."""
    session = _mock_session()
    r = _redline(
        position="preferred",
        rationale={"ladder_notices": {"hold_reason": "no_offerable_rung"}},
    )

    redline_out, event = await record_decision(
        session, r, uuid.uuid4(), "liability", "accepted", None
    )

    assert redline_out.status == "accepted"
    assert event.outcome == "accepted"


@pytest.mark.asyncio
async def test_record_decision_reject_at_nonzero_rung_while_held_is_allowed() -> None:
    """Only "accepted" is guarded — rejecting a held ladder's current rung
    (whatever it is) is always fine."""
    session = _mock_session()
    r = _redline(
        position="fallback_1",
        rationale={"ladder_notices": {"hold_reason": "non_negotiable"}},
    )

    redline_out, event = await record_decision(
        session, r, uuid.uuid4(), "liability", "rejected", None
    )

    assert redline_out.status == "rejected"
    assert event.outcome == "rejected"


@pytest.mark.asyncio
async def test_rejecting_yellow_rung_creates_no_exception() -> None:
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    r = _redline(status="proposed", position_id=position_id)

    position = _mock_rule_position(
        rule_id, position_id, zone="yellow", approver_role_id=uuid.uuid4()
    )
    rule = _mock_playbook_rule(rule_id)

    session = _mock_session()
    with (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position)
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=rule)),
        patch.object(
            ops_module.exception_repo, "create_exception", new=AsyncMock()
        ) as create_exception_mock,
    ):
        await record_decision(session, r, uuid.uuid4(), "liability", "rejected", None)

    create_exception_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# record_decision — task 5.11 / P2-K: refuse "accepted" with
# AcknowledgeRequiredError when the redline carries an unacknowledged
# quality signal (interference_detected/validation_warnings/unanchored),
# unless acknowledge_warnings=True. Rejecting never needs this.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_decision_accept_with_interference_requires_acknowledge() -> None:
    session = _mock_session()
    r = _redline(rationale={"interference_detected": True})

    with pytest.raises(AcknowledgeRequiredError):
        await record_decision(session, r, uuid.uuid4(), "liability", "accepted", None)

    # No state change on refusal.
    assert r.status == "proposed"
    session.flush.assert_not_awaited()


@pytest.mark.asyncio
async def test_record_decision_accept_with_interference_and_acknowledge_succeeds() -> None:
    session = _mock_session()
    r = _redline(rationale={"interference_detected": True})

    redline_out, event = await record_decision(
        session, r, uuid.uuid4(), "liability", "accepted", None, acknowledge_warnings=True
    )

    assert redline_out.status == "accepted"
    assert event.outcome == "accepted"


@pytest.mark.asyncio
async def test_record_decision_accept_with_validation_warnings_requires_acknowledge() -> None:
    session = _mock_session()
    r = _redline(rationale={"validation_warnings": [{"code": "dropped_value"}]})

    with pytest.raises(AcknowledgeRequiredError):
        await record_decision(session, r, uuid.uuid4(), "liability", "accepted", None)


@pytest.mark.asyncio
async def test_record_decision_accept_with_unanchored_requires_acknowledge() -> None:
    session = _mock_session()
    r = _redline(rationale={"unanchored": True})

    with pytest.raises(AcknowledgeRequiredError):
        await record_decision(session, r, uuid.uuid4(), "liability", "accepted", None)


@pytest.mark.asyncio
async def test_record_decision_reject_with_interference_needs_no_acknowledge() -> None:
    """Only "accepted" is guarded -- rejecting a flawed redline never needs
    acknowledgement (there is no adopted text to have silently accepted a
    flaw in)."""
    session = _mock_session()
    r = _redline(rationale={"interference_detected": True, "unanchored": True})

    redline_out, event = await record_decision(
        session, r, uuid.uuid4(), "liability", "rejected", None
    )

    assert redline_out.status == "rejected"
    assert event.outcome == "rejected"


@pytest.mark.asyncio
async def test_record_decision_accept_with_no_signals_needs_no_acknowledge() -> None:
    """Default acknowledge_warnings=False is fine when there is nothing to
    acknowledge."""
    session = _mock_session()
    r = _redline(rationale={})

    redline_out, event = await record_decision(
        session, r, uuid.uuid4(), "liability", "accepted", None
    )

    assert redline_out.status == "accepted"
    assert event.outcome == "accepted"


# ---------------------------------------------------------------------------
# record_decision — task 5.6 / P2-C + C5: one event per addressed rule_key,
# each with its own rule's provenance, read back from
# ``rationale["addressed_rules"]`` (persist.py's frozen snapshot).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_decision_writes_one_event_per_addressed_rule_key() -> None:
    """Two flags (one primary, one secondary) from two different rules
    addressed by the same redline -- `record_decision` writes two events,
    each carrying its own rule's provenance, not the primary's."""
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    secondary_rule_id = uuid.uuid4()
    secondary_position_id = uuid.uuid4()
    secondary_playbook_version_id = uuid.uuid4()

    r = _redline(
        status="proposed",
        position_id=position_id,
        rationale={
            "addressed_flag_ids": ["ignored-for-this-test"],
            "addressed_rules": [
                {
                    "rule_key": "liability_cap",
                    "rule_id": str(rule_id),
                    "position_id": str(position_id),
                    "playbook_version_id": None,
                },
                {
                    "rule_key": "insurance_minimum",
                    "rule_id": str(secondary_rule_id),
                    "position_id": str(secondary_position_id),
                    "playbook_version_id": str(secondary_playbook_version_id),
                },
            ],
        },
    )

    position = _mock_rule_position(rule_id, position_id)
    rule = _mock_playbook_rule(rule_id, rule_key="liability_cap")
    session = _mock_session()

    with (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position)
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=rule)),
    ):
        await record_decision(session, r, uuid.uuid4(), "liability", "accepted", None)

    added_events = [
        call.args[0]
        for call in session.add.call_args_list
        if isinstance(call.args[0], DecisionEvent)
    ]
    assert len(added_events) == 2

    by_rule_key = {e.rule_key: e for e in added_events}
    assert set(by_rule_key) == {"liability_cap", "insurance_minimum"}

    primary = by_rule_key["liability_cap"]
    assert primary.rule_id == rule_id
    assert primary.position_id == position_id
    assert primary.outcome == "accepted"

    secondary = by_rule_key["insurance_minimum"]
    assert secondary.rule_id == secondary_rule_id
    assert secondary.position_id == secondary_position_id
    assert secondary.playbook_version_id == secondary_playbook_version_id
    assert secondary.outcome == "accepted"
    assert secondary.recommended_stance == r.stance_mode


@pytest.mark.asyncio
async def test_record_decision_rejected_writes_one_event_per_addressed_rule_key() -> None:
    """The reject path does the analogous thing to the accept path above --
    two addressed rule_keys still produce two events, both with
    outcome="rejected", and the secondary's provenance is still its own,
    not the primary's."""
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    secondary_rule_id = uuid.uuid4()
    secondary_position_id = uuid.uuid4()
    secondary_playbook_version_id = uuid.uuid4()

    r = _redline(
        status="proposed",
        position_id=position_id,
        rationale={
            "addressed_flag_ids": ["ignored-for-this-test"],
            "addressed_rules": [
                {
                    "rule_key": "liability_cap",
                    "rule_id": str(rule_id),
                    "position_id": str(position_id),
                    "playbook_version_id": None,
                },
                {
                    "rule_key": "insurance_minimum",
                    "rule_id": str(secondary_rule_id),
                    "position_id": str(secondary_position_id),
                    "playbook_version_id": str(secondary_playbook_version_id),
                },
            ],
        },
    )

    position = _mock_rule_position(rule_id, position_id)
    rule = _mock_playbook_rule(rule_id, rule_key="liability_cap")
    session = _mock_session()

    with (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position)
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=rule)),
    ):
        await record_decision(session, r, uuid.uuid4(), "liability", "rejected", None)

    added_events = [
        call.args[0]
        for call in session.add.call_args_list
        if isinstance(call.args[0], DecisionEvent)
    ]
    assert len(added_events) == 2

    by_rule_key = {e.rule_key: e for e in added_events}
    assert set(by_rule_key) == {"liability_cap", "insurance_minimum"}

    primary = by_rule_key["liability_cap"]
    assert primary.rule_id == rule_id
    assert primary.position_id == position_id
    assert primary.outcome == "rejected"

    secondary = by_rule_key["insurance_minimum"]
    assert secondary.rule_id == secondary_rule_id
    assert secondary.position_id == secondary_position_id
    assert secondary.playbook_version_id == secondary_playbook_version_id
    assert secondary.outcome == "rejected"
    assert secondary.recommended_stance == r.stance_mode


@pytest.mark.asyncio
async def test_record_decision_dedupes_secondary_entry_matching_primary_rule_key() -> None:
    """A stored secondary entry whose rule_key equals the primary's own
    (same rule, listed twice -- shouldn't normally happen, but fail-safe)
    produces no extra event."""
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    r = _redline(
        status="proposed",
        position_id=position_id,
        rationale={
            "addressed_rules": [
                {
                    "rule_key": "liability_cap",
                    "rule_id": str(rule_id),
                    "position_id": str(position_id),
                    "playbook_version_id": None,
                },
            ],
        },
    )
    position = _mock_rule_position(rule_id, position_id)
    rule = _mock_playbook_rule(rule_id, rule_key="liability_cap")
    session = _mock_session()

    with (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position)
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=rule)),
    ):
        await record_decision(session, r, uuid.uuid4(), "liability", "accepted", None)

    added_events = [
        call.args[0]
        for call in session.add.call_args_list
        if isinstance(call.args[0], DecisionEvent)
    ]
    assert len(added_events) == 1


@pytest.mark.asyncio
async def test_record_decision_no_addressed_rules_writes_single_event() -> None:
    """A redline with no ``addressed_rules`` in its rationale (pre-5.6 data,
    or a single-flag redline) behaves exactly as before -- one event."""
    r = _redline(status="proposed")
    session = _mock_session()

    redline_out, event = await record_decision(
        session, r, uuid.uuid4(), "liability", "accepted", None
    )

    added_events = [
        call.args[0]
        for call in session.add.call_args_list
        if isinstance(call.args[0], DecisionEvent)
    ]
    assert len(added_events) == 1
    assert redline_out.status == "accepted"
    assert event.outcome == "accepted"


@pytest.mark.asyncio
async def test_record_decision_malformed_addressed_rules_entry_is_skipped() -> None:
    """A non-dict entry in ``addressed_rules`` (defensive -- should never
    happen with persist.py's own writer) never raises; it is just ignored."""
    r = _redline(status="proposed", rationale={"addressed_rules": ["not-a-dict", None]})
    session = _mock_session()

    redline_out, event = await record_decision(
        session, r, uuid.uuid4(), "liability", "accepted", None
    )

    added_events = [
        call.args[0]
        for call in session.add.call_args_list
        if isinstance(call.args[0], DecisionEvent)
    ]
    assert len(added_events) == 1
    assert redline_out.status == "accepted"


# ---------------------------------------------------------------------------
# C7: exception dedup against an open/approved row with the same dedup_key
# (the gate's own producer, or a prior accept) -- all exercised directly
# against ``_create_exception_for_acceptance`` so the dedup logic itself is
# proven independent of the P1-D "already decided" state-machine guard.
# ---------------------------------------------------------------------------


def _accept_fixture(
    *, flag_id: uuid.UUID | None = None, clause_key: uuid.UUID | None = None
) -> tuple[Redline, MagicMock, MagicMock, object]:
    flag_id = flag_id or uuid.uuid4()
    clause_key = clause_key or uuid.uuid4()
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    r = _redline(
        status="proposed",
        position_id=position_id,
        replacement_text="Agreed text.",
        flag_id=flag_id,
        clause_key=clause_key,
    )
    position = _mock_rule_position(rule_id, position_id, zone="yellow")
    rule = _mock_playbook_rule(rule_id, rule_key="liability_cap")
    flag = _flag_row(flag_id=flag_id, rule_key="liability_cap", clause_key=clause_key)
    return r, position, rule, flag


@pytest.mark.asyncio
async def test_double_accept_creates_exactly_one_exception_row() -> None:
    """Calling the acceptance helper twice for the same redline/flag (the
    double-accept scenario) must never produce two rows for the same
    dedup_key -- the second call finds the first call's row open and
    updates it in place."""
    r, position, rule, flag = _accept_fixture()
    session = _mock_session(flag=flag)
    store: dict[str, PlaybookException] = {}

    async def fake_get_open(_session, _contract_id, dedup_key):
        return store.get(dedup_key)

    async def fake_create(_session, exception):
        store[exception.dedup_key] = exception
        return exception

    position_lookup = AsyncMock(return_value=position)
    rule_lookup = AsyncMock(return_value=rule)
    contract_lookup = AsyncMock(return_value=None)
    no_approver = AsyncMock(return_value=Approver(role_key=None, role_id=None, sla_hours=None))

    with (
        patch.object(ops_module.playbook_repo, "get_rule_position", new=position_lookup),
        patch.object(ops_module.playbook_repo, "get_rule", new=rule_lookup),
        patch.object(ops_module.contract_repo, "get_contract", new=contract_lookup),
        patch.object(ops_module.resolver, "resolve_for_flag", new=no_approver),
        patch.object(
            ops_module.exception_repo, "get_open_exception_by_dedup_key", new=fake_get_open
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=fake_create),
    ):
        accept = ops_module._create_exception_for_acceptance
        await accept(session, r, rule, position, "Agreed text.")
        await accept(session, r, rule, position, "Agreed text.")

    assert len(store) == 1


@pytest.mark.asyncio
async def test_accept_already_approved_unexpired_creates_no_row() -> None:
    r, position, rule, flag = _accept_fixture()
    session = _mock_session(flag=flag)
    existing = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        dedup_key="liability_cap|x",
        zone="yellow",
        status="approved",
        expires_at=date.today() + timedelta(days=30),
        required_info=[],
        rationale="Previously approved.",
    )

    position_lookup = AsyncMock(return_value=position)
    rule_lookup = AsyncMock(return_value=rule)
    contract_lookup = AsyncMock(return_value=None)
    no_approver = AsyncMock(return_value=Approver(role_key=None, role_id=None, sla_hours=None))
    open_lookup = AsyncMock(return_value=existing)
    materialize_mock = AsyncMock()
    create_mock = AsyncMock()

    with (
        patch.object(ops_module.playbook_repo, "get_rule_position", new=position_lookup),
        patch.object(ops_module.playbook_repo, "get_rule", new=rule_lookup),
        patch.object(ops_module.contract_repo, "get_contract", new=contract_lookup),
        patch.object(ops_module.resolver, "resolve_for_flag", new=no_approver),
        patch.object(ops_module.exception_repo, "get_open_exception_by_dedup_key", new=open_lookup),
        patch.object(
            ops_module.exception_repo, "materialize_expired_exceptions", new=materialize_mock
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=create_mock),
    ):
        accept = ops_module._create_exception_for_acceptance
        await accept(session, r, rule, position, "Agreed text.")

    create_mock.assert_not_awaited()
    materialize_mock.assert_not_awaited()
    assert r.rationale["covered_by_exception"] == str(existing.id)


@pytest.mark.asyncio
async def test_accept_after_expired_approval_creates_new_requested_row() -> None:
    """The old approved-but-expired row is materialised to ``expired`` (not
    reused), and a brand new row is inserted for the fresh acceptance."""
    r, position, rule, flag = _accept_fixture()
    session = _mock_session(flag=flag)
    existing = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        dedup_key="liability_cap|x",
        zone="yellow",
        status="approved",
        expires_at=date.today() - timedelta(days=1),
        required_info=[],
        rationale="Expired approval.",
    )
    approver = Approver(role_key="commercial_counsel", role_id=uuid.uuid4(), sla_hours=24)

    position_lookup = AsyncMock(return_value=position)
    rule_lookup = AsyncMock(return_value=rule)
    contract_lookup = AsyncMock(return_value=None)
    approver_lookup = AsyncMock(return_value=approver)
    open_lookup = AsyncMock(return_value=existing)
    materialize_mock = AsyncMock()
    create_mock = AsyncMock(side_effect=lambda s, e: e)

    with (
        patch.object(ops_module.playbook_repo, "get_rule_position", new=position_lookup),
        patch.object(ops_module.playbook_repo, "get_rule", new=rule_lookup),
        patch.object(ops_module.contract_repo, "get_contract", new=contract_lookup),
        patch.object(ops_module.resolver, "resolve_for_flag", new=approver_lookup),
        patch.object(ops_module.exception_repo, "get_open_exception_by_dedup_key", new=open_lookup),
        patch.object(
            ops_module.exception_repo, "materialize_expired_exceptions", new=materialize_mock
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=create_mock),
    ):
        accept = ops_module._create_exception_for_acceptance
        await accept(session, r, rule, position, "Agreed text.")

    materialize_mock.assert_awaited_once()
    create_mock.assert_awaited_once()
    created: PlaybookException = create_mock.call_args[0][1]
    assert created.status == "requested"
    assert created.id != existing.id
    # The old row is left exactly as materialize_expired_exceptions would
    # have flipped it -- this helper never mutates `existing` itself, it
    # only calls the shared materialiser (asserted above).
    assert existing.status == "approved"


@pytest.mark.asyncio
async def test_accept_updates_existing_open_row_in_place_not_a_second_row() -> None:
    """Simulates the gate having already created an open (unassigned) row
    for this exact deviation before the counterparty's acceptance arrives
    -- the accept flow must update that same row (carrying flag_id and
    parameter_values now), not insert a second one."""
    flag_id = uuid.uuid4()
    r, position, rule, flag = _accept_fixture(flag_id=flag_id)
    flag.parameter_values = {"cap_months": 24}
    session = _mock_session(flag=flag)
    gate_row = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        dedup_key="liability_cap|x",
        zone="yellow",
        status="unassigned",
        flag_id=None,
        parameter_values={},
        required_info=[],
        rationale="Ungoverned deviation requires approval",
    )

    position_lookup = AsyncMock(return_value=position)
    rule_lookup = AsyncMock(return_value=rule)
    contract_lookup = AsyncMock(return_value=None)
    no_approver = AsyncMock(return_value=Approver(role_key=None, role_id=None, sla_hours=None))
    open_lookup = AsyncMock(return_value=gate_row)
    create_mock = AsyncMock()

    with (
        patch.object(ops_module.playbook_repo, "get_rule_position", new=position_lookup),
        patch.object(ops_module.playbook_repo, "get_rule", new=rule_lookup),
        patch.object(ops_module.contract_repo, "get_contract", new=contract_lookup),
        patch.object(ops_module.resolver, "resolve_for_flag", new=no_approver),
        patch.object(ops_module.exception_repo, "get_open_exception_by_dedup_key", new=open_lookup),
        patch.object(ops_module.exception_repo, "create_exception", new=create_mock),
    ):
        accept = ops_module._create_exception_for_acceptance
        await accept(session, r, rule, position, "Agreed text.")

    create_mock.assert_not_awaited()
    assert gate_row.flag_id == flag_id
    assert gate_row.parameter_values == {"cap_months": 24}
    assert gate_row.agreed_text == "Agreed text."


def test_accept_dedup_key_matches_gate_dedup_key_for_same_flag() -> None:
    """The accept flow's own dedup_key formula (``resolver.dedup_key``,
    fed the redline's flag's rule_key/clause_key) must agree with what the
    gate computes from that same flag's own fields -- proven here with the
    real function on both sides, not a mock."""
    flag_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    flag = _flag_row(flag_id=flag_id, rule_key="liability_cap", clause_key=clause_key)

    accept_side_exception_id = uuid.uuid4()
    accept_key = approvals_resolver.dedup_key(
        exception_id=accept_side_exception_id,
        rule_key=flag.rule_key,
        red_line_id=flag.red_line_id,
        flag_id=flag.id,
        clause_key=clause_key,
    )
    gate_side_exception_id = uuid.uuid4()
    gate_key = approvals_resolver.dedup_key(
        exception_id=gate_side_exception_id,
        rule_key=flag.rule_key,
        red_line_id=flag.red_line_id,
        flag_id=flag.id,
        clause_key=flag.clause_key,
    )
    assert accept_key == gate_key == f"liability_cap|{clause_key}"


# ---------------------------------------------------------------------------
# Task 5.6 / P2-C + C5: a real persist.persist_redline -> record_decision
# round trip (not hand-written rationale) -- two ordinary eligible flags
# from two different rules addressed by one redline. Proves
# record_decision actually reads what persist_redline actually writes.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_persist_then_record_decision_round_trip_two_rules() -> None:
    from app.core.diff.differ import Change
    from app.core.llm.schemas.redline import RedlineOut
    from app.schemas.analysis import FlagDTO
    from app.services.redline.persist import persist_redline
    from app.services.redline.render import RenderResult

    contract_id = uuid.uuid4()
    counterparty_id = uuid.uuid4()
    clause_id = uuid.uuid4()

    primary_flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type="high_risk",
        severity="high",
        source="deterministic",
        char_start=0,
        char_end=5,
        detail={},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
    )
    secondary_position_id = uuid.uuid4()
    secondary_flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type="high_risk",
        severity="medium",
        source="deterministic",
        char_start=10,
        char_end=15,
        detail={"reason": "a second rule's issue"},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
        rule_key="insurance_minimum",
        position_id=secondary_position_id,
    )

    preferred_position_id = uuid.uuid4()
    primary_rule_id = uuid.uuid4()
    primary_playbook_version_id = uuid.uuid4()
    preferred = SimpleNamespace(id=preferred_position_id, rung=0)
    primary_rule = SimpleNamespace(
        id=primary_rule_id,
        rule_key="liability_cap",
        playbook_version_id=primary_playbook_version_id,
        positions=[preferred],
        objections=[],
    )

    secondary_rule_id = uuid.uuid4()
    secondary_playbook_version_id = uuid.uuid4()
    secondary_rule = SimpleNamespace(
        id=secondary_rule_id,
        rule_key="insurance_minimum",
        playbook_version_id=secondary_playbook_version_id,
    )

    redline_out = RedlineOut(
        replacement_text="Revised clause text.",
        alternatives=[],
        explanation="x",
        counterparty_comment="y",
    )
    render_result = RenderResult(
        tracked_changes=[
            Change(op="equal", text="", old_start=0, old_end=0, new_start=0, new_end=0)
        ],
        interference_detected=False,
    )

    persist_session = MagicMock()
    persist_session.add = MagicMock()
    persist_session.flush = AsyncMock()

    redline, _primary_event = await persist_redline(
        session=persist_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=primary_flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language="Preferred lang.",
        rule=primary_rule,
        preferred_position=preferred,
        secondary_flags=[(secondary_flag, secondary_rule)],
    )

    assert redline.rationale["addressed_flag_ids"] == [str(primary_flag.id), str(secondary_flag.id)]
    assert len(redline.rationale["addressed_rules"]) == 2
    persisted_events = [
        c.args[0]
        for c in persist_session.add.call_args_list
        if isinstance(c.args[0], DecisionEvent)
    ]
    assert len(persisted_events) == 2
    redline.status = "proposed"  # create_redline is a bare MagicMock here; set explicitly

    decision_session = _mock_session()
    position_row = _mock_rule_position(primary_rule_id, preferred_position_id)
    rule_row = _mock_playbook_rule(
        primary_rule_id, rule_key="liability_cap", playbook_version_id=primary_playbook_version_id
    )

    with (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position_row)
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=rule_row)),
    ):
        decided_redline, _decided_event = await record_decision(
            decision_session, redline, uuid.uuid4(), "limitation_of_liability", "accepted", None
        )

    assert decided_redline.status == "accepted"
    added_events = [
        c.args[0]
        for c in decision_session.add.call_args_list
        if isinstance(c.args[0], DecisionEvent)
    ]
    assert len(added_events) == 2
    by_key = {e.rule_key: e for e in added_events}
    assert set(by_key) == {"liability_cap", "insurance_minimum"}
    assert by_key["liability_cap"].rule_id == primary_rule_id
    assert by_key["insurance_minimum"].rule_id == secondary_rule_id
    assert all(e.outcome == "accepted" for e in added_events)


@pytest.mark.asyncio
async def test_record_decision_skips_primary_stored_entry_by_position_not_value() -> None:
    """If the primary rung's position row has since been deleted, the
    fresh lookup returns rule=None (and so rule_key=None) even though
    ``addressed_rules[0]`` (persist.py's own primary entry, always first)
    still carries the real rule_key it had at generation time. Skipping by
    *position* (`stored_entries[1:]`), not by matching `rule_key` values,
    must not then mistake that stored primary entry for an unseen
    secondary and double up the primary's own event."""
    position_id = uuid.uuid4()
    r = _redline(
        status="proposed",
        position_id=position_id,
        rationale={
            "addressed_rules": [
                {
                    "rule_key": "liability_cap",
                    "rule_id": str(uuid.uuid4()),
                    "position_id": str(position_id),
                    "playbook_version_id": None,
                },
                {
                    "rule_key": "insurance_minimum",
                    "rule_id": str(uuid.uuid4()),
                    "position_id": str(uuid.uuid4()),
                    "playbook_version_id": None,
                },
            ],
        },
    )
    session = _mock_session()

    # Autouse fixture already makes get_rule_position/get_rule resolve to
    # None -- simulating the primary rung's position row having since been
    # deleted, so `rule`/`primary_rule_key` are both None here.
    await record_decision(session, r, uuid.uuid4(), "liability", "accepted", None)

    added_events = [
        call.args[0]
        for call in session.add.call_args_list
        if isinstance(call.args[0], DecisionEvent)
    ]
    assert len(added_events) == 2
    by_rule_key = {e.rule_key: e for e in added_events}
    assert by_rule_key.keys() == {None, "insurance_minimum"}


# ---------------------------------------------------------------------------
# jump_to_rung (P3 "Jump-to-rung endpoint", owner-approved)
# ---------------------------------------------------------------------------


def _ladder_rule(
    rule_id: uuid.UUID,
    pref_id: uuid.UUID,
    fallback_1_id: uuid.UUID,
    fallback_2_id: uuid.UUID,
    *,
    negotiable: object = None,
    fallback_2_zone: str = "green",
    fallback_2_conditions: dict | None = None,
) -> SimpleNamespace:
    positions = [
        _n11_position(
            position_id=pref_id,
            rule_id=rule_id,
            kind="preferred",
            rung=0,
            zone="green",
            language="Preferred text.",
        ),
        _n11_position(
            position_id=fallback_1_id,
            rule_id=rule_id,
            kind="fallback",
            rung=1,
            zone="green",
            language="Fallback 1 text.",
        ),
        _n11_position(
            position_id=fallback_2_id,
            rule_id=rule_id,
            kind="fallback",
            rung=2,
            zone=fallback_2_zone,
            language="Fallback 2 canonical text.",
            conditions=fallback_2_conditions,
        ),
    ]
    rule = _n11_rule(rule_id, positions)
    if negotiable is not None:
        rule.negotiable = negotiable
    return rule


@pytest.mark.asyncio
async def test_jump_to_rung_queued_rung_uses_its_own_text_and_requeues_rest() -> None:
    rule_id = uuid.uuid4()
    pref_id, fb1_id, fb2_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rule = _ladder_rule(rule_id, pref_id, fb1_id, fb2_id)
    r = _redline(
        position="preferred",
        position_id=pref_id,
        replacement_text="Revised clause text.",
        alternatives=[
            {
                "label": "Fallback 1",
                "text": "Fallback clause text.",
                "position_id": str(fb1_id),
                "rung": 1,
            },
            {
                "label": "Fallback 2",
                "text": "Another alternative.",
                "position_id": str(fb2_id),
                "rung": 2,
            },
        ],
    )
    session = _mock_session()
    patches = _patch_rule_lookup(rule_id, pref_id, rule)
    with patches[0], patches[1]:
        result = await jump_to_rung(session, r, "Original clause.", 2)

    assert result.position == "fallback_2"
    assert result.position_id == fb2_id
    # The queued entry's own (model-adapted) text, not the canonical language.
    assert result.replacement_text == "Another alternative."
    assert result.alternatives == [
        {
            "label": "Fallback 1",
            "text": "Fallback clause text.",
            "position_id": str(fb1_id),
            "rung": 1,
        },
        {
            "label": "Preferred position",
            "text": "Revised clause text.",
            "position_id": str(pref_id),
            "rung": 0,
        },
    ]


@pytest.mark.asyncio
async def test_jump_to_rung_never_offered_uses_canonical_language() -> None:
    rule_id = uuid.uuid4()
    pref_id, fb1_id, fb2_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rule = _ladder_rule(rule_id, pref_id, fb1_id, fb2_id)
    r = _redline(
        position="preferred",
        position_id=pref_id,
        replacement_text="Revised clause text.",
        alternatives=[
            {
                "label": "Fallback 1",
                "text": "Fallback clause text.",
                "position_id": str(fb1_id),
                "rung": 1,
            },
        ],
    )
    session = _mock_session()
    patches = _patch_rule_lookup(rule_id, pref_id, rule)
    with patches[0], patches[1]:
        result = await jump_to_rung(session, r, "Original clause.", 2)

    assert result.replacement_text == "Fallback 2 canonical text."
    assert result.alternatives == [
        {
            "label": "Fallback 1",
            "text": "Fallback clause text.",
            "position_id": str(fb1_id),
            "rung": 1,
        },
        {
            "label": "Preferred position",
            "text": "Revised clause text.",
            "position_id": str(pref_id),
            "rung": 0,
        },
    ]


@pytest.mark.asyncio
async def test_jump_to_rung_yellow_under_firm_stance_needs_confirm() -> None:
    rule_id = uuid.uuid4()
    pref_id, fb1_id, fb2_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rule = _ladder_rule(rule_id, pref_id, fb1_id, fb2_id, fallback_2_zone="yellow")
    r = _redline(position="preferred", position_id=pref_id, alternatives=[], stance_mode="firm")
    session = _mock_session()
    patches = _patch_rule_lookup(rule_id, pref_id, rule)
    with patches[0], patches[1]:
        with pytest.raises(ops_module.NeedsConfirmError):
            await jump_to_rung(session, r, "Original clause.", 2)
    assert r.position == "preferred"


@pytest.mark.asyncio
async def test_jump_to_rung_yellow_under_firm_stance_with_confirm_succeeds() -> None:
    rule_id = uuid.uuid4()
    pref_id, fb1_id, fb2_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rule = _ladder_rule(rule_id, pref_id, fb1_id, fb2_id, fallback_2_zone="yellow")
    r = _redline(position="preferred", position_id=pref_id, alternatives=[], stance_mode="firm")
    session = _mock_session()
    patches = _patch_rule_lookup(rule_id, pref_id, rule)
    with patches[0], patches[1]:
        result = await jump_to_rung(session, r, "Original clause.", 2, confirm=True)
    assert result.position == "fallback_2"


@pytest.mark.asyncio
async def test_jump_to_rung_unknown_rung_raises_invalid_rung() -> None:
    rule_id = uuid.uuid4()
    pref_id, fb1_id, fb2_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rule = _ladder_rule(rule_id, pref_id, fb1_id, fb2_id)
    r = _redline(position="preferred", position_id=pref_id, alternatives=[])
    session = _mock_session()
    patches = _patch_rule_lookup(rule_id, pref_id, rule)
    with patches[0], patches[1]:
        with pytest.raises(InvalidRungError):
            await jump_to_rung(session, r, "Original clause.", 99)


@pytest.mark.asyncio
async def test_jump_to_rung_red_zone_rejected() -> None:
    rule_id = uuid.uuid4()
    pref_id, fb1_id, fb2_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rule = _ladder_rule(rule_id, pref_id, fb1_id, fb2_id, fallback_2_zone="red")
    r = _redline(position="preferred", position_id=pref_id, alternatives=[])
    session = _mock_session()
    patches = _patch_rule_lookup(rule_id, pref_id, rule)
    with patches[0], patches[1]:
        with pytest.raises(InvalidRungError):
            await jump_to_rung(session, r, "Original clause.", 2)


@pytest.mark.asyncio
async def test_jump_to_rung_conditions_mismatch_rejected() -> None:
    rule_id = uuid.uuid4()
    pref_id, fb1_id, fb2_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rule = _ladder_rule(rule_id, pref_id, fb1_id, fb2_id, fallback_2_conditions={"region": ["eu"]})
    r = _redline(position="preferred", position_id=pref_id, alternatives=[])
    session = _mock_session()
    patches = _patch_rule_lookup(rule_id, pref_id, rule)
    with (
        patches[0],
        patches[1],
        patch.object(ops_module.contract_repo, "get_contract", new=AsyncMock(return_value=None)),
    ):
        with pytest.raises(InvalidRungError):
            await jump_to_rung(session, r, "Original clause.", 2)


@pytest.mark.asyncio
async def test_jump_to_rung_non_negotiable_rule_rejected() -> None:
    rule_id = uuid.uuid4()
    pref_id, fb1_id, fb2_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rule = _ladder_rule(rule_id, pref_id, fb1_id, fb2_id, negotiable=False)
    r = _redline(position="preferred", position_id=pref_id, alternatives=[])
    session = _mock_session()
    patches = _patch_rule_lookup(rule_id, pref_id, rule)
    with patches[0], patches[1]:
        with pytest.raises(InvalidRungError):
            await jump_to_rung(session, r, "Original clause.", 2)


@pytest.mark.asyncio
async def test_jump_to_rung_no_ladder_raises_invalid_rung() -> None:
    r = _redline(position="preferred", position_id=None, alternatives=[])
    session = _mock_session()
    with pytest.raises(InvalidRungError):
        await jump_to_rung(session, r, "Original clause.", 1)


@pytest.mark.asyncio
async def test_jump_to_rung_same_rung_raises_invalid_rung() -> None:
    rule_id = uuid.uuid4()
    pref_id, fb1_id, fb2_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rule = _ladder_rule(rule_id, pref_id, fb1_id, fb2_id)
    r = _redline(position="preferred", position_id=pref_id, alternatives=[])
    session = _mock_session()
    patches = _patch_rule_lookup(rule_id, pref_id, rule)
    with patches[0], patches[1]:
        with pytest.raises(InvalidRungError):
            await jump_to_rung(session, r, "Original clause.", 0)


@pytest.mark.asyncio
async def test_jump_to_rung_after_accept_raises_not_proposed() -> None:
    r = _redline(position="preferred", position_id=uuid.uuid4(), status="accepted")
    session = _mock_session()
    with pytest.raises(RedlineNotProposedError):
        await jump_to_rung(session, r, "Original clause.", 1)


# ---------------------------------------------------------------------------
# record_decision outcome="modified" (P3 "'Modified' outcome", owner-approved)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_modified_requires_original_clause_text() -> None:
    r = _redline(status="proposed")
    session = _mock_session()
    with pytest.raises(ValueError):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "Edited text.",
        )


@pytest.mark.asyncio
async def test_modified_requires_final_text() -> None:
    r = _redline(status="proposed")
    session = _mock_session()
    with pytest.raises(ValueError):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            None,
            original_clause_text="Original clause.",
        )


@pytest.mark.asyncio
async def test_modified_writes_final_text_onto_replacement_text() -> None:
    r = _redline(status="proposed", replacement_text="Model's own text.")
    session = _mock_session()
    redline, event = await record_decision(
        session,
        r,
        uuid.uuid4(),
        "liability",
        "modified",
        "Reviewer's edited text.",
        original_clause_text="Original clause.",
    )
    assert redline.replacement_text == "Reviewer's edited text."


@pytest.mark.asyncio
async def test_modified_keeps_redline_status_accepted() -> None:
    """migration 039: redline.status stays 'accepted' for a modified
    decision -- only decision_event.outcome carries 'modified'."""
    r = _redline(status="proposed")
    session = _mock_session()
    redline, event = await record_decision(
        session,
        r,
        uuid.uuid4(),
        "liability",
        "modified",
        "Edited text.",
        original_clause_text="Original clause.",
    )
    assert redline.status == "accepted"
    assert event.outcome == "modified"
    assert event.final_text == "Edited text."


@pytest.mark.asyncio
async def test_modified_after_accept_raises_not_proposed() -> None:
    r = _redline(status="accepted")
    session = _mock_session()
    with pytest.raises(RedlineNotProposedError):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "Edited text.",
            original_clause_text="Original clause.",
        )


def _patch_full_rule_lookup(rule_id: uuid.UUID, position_id: uuid.UUID, rule):
    """Patches every rule-lookup path ``record_decision``'s "modified"
    handling touches: the bare ``get_rule_position``/``get_rule`` pair
    ``_lookup_rule_and_position`` uses, and ``get_rule_with_children`` that
    ``_resolve_rule_with_children`` uses (``_reselect_objection_and_
    revalidate``/``_recompute_residual_for_modified``)."""
    # `_lookup_rule_and_position`'s own bare lookup needs the real
    # position (with `.zone`) from *rule*'s own `positions`, not a
    # minimal stand-in -- `record_decision`'s own yellow/exception branch
    # reads `position.zone` directly.
    position = next((p for p in rule.positions if p.id == position_id), None)
    return (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position)
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=rule)),
        patch.object(
            ops_module.playbook_repo, "get_rule_with_children", new=AsyncMock(return_value=rule)
        ),
    )


@pytest.mark.asyncio
async def test_modified_recomputes_residual_against_edited_text_not_stale_one() -> None:
    """The generation-time residual (stored from the model's original,
    unedited proposal) says green; the reviewer's edit reintroduces a red
    line, so the recomputed residual for the *edited* text must say red,
    and the yellow exception must NOT be auto-suspended on the strength of
    the stale value."""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    red_line = SimpleNamespace(
        key="no_cap", condition_type="phrase", pattern="uncapped", negate_if=None
    )
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id, rule_id=rule_id, kind="fallback", rung=1, zone="yellow"
            )
        ],
    )
    rule.red_lines = [red_line]
    rule.playbook_version_id = None
    r = _redline(
        status="proposed",
        position_id=position_id,
        clause_key=clause_key,
        replacement_text="Liability is uncapped for any claim.",
        rationale={"residual": {"liability_cap": {"zone": "green", "basis": "full", "checks": {}}}},
    )
    existing_exception = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_id=rule_id,
        rule_key="liability_cap",
        position_id=position_id,
        clause_key=clause_key,
        dedup_key="liability_cap|" + str(clause_key),
        zone="yellow",
        parameter_values={},
        required_info=[],
        rationale="Gate-created.",
        status="requested",
    )

    session = _mock_session(flag=None)
    patches = _patch_full_rule_lookup(rule_id, position_id, rule)
    with (
        patches[0],
        patches[1],
        patches[2],
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=existing_exception),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()),
        patch.object(
            layer1_structural, "find_red_line_matches", new=lambda text, rl: "uncapped" in text
        ),
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "Liability is uncapped for any claim.",
            original_clause_text="Original clause.",
            acknowledge_warnings=True,
        )

    assert r.rationale["residual"]["liability_cap"]["zone"] == "red"
    # Never suspended on the strength of the stale (pre-edit) green entry --
    # the ordinary update-in-place path runs instead (status stays open,
    # not "approved").
    assert existing_exception.suspended_at is None
    assert existing_exception.status in ("requested", "unassigned")


@pytest.mark.asyncio
async def test_modified_partial_residual_downgraded_from_green_to_yellow() -> None:
    """A ``basis='partial'`` residual (an unassessed semantic red line)
    must never auto-suspend the exception on a 'modified' decision -- it
    is downgraded from green to yellow before being stored."""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id, rule_id=rule_id, kind="fallback", rung=1, zone="yellow"
            )
        ],
    )
    rule.red_lines = [
        SimpleNamespace(key="semantic_one", condition_type="semantic", pattern=None, negate_if=None)
    ]
    rule.playbook_version_id = None
    r = _redline(
        status="proposed",
        position_id=position_id,
        replacement_text="Edited text.",
        rationale={},
    )

    session = _mock_session(flag=None)
    patches = _patch_full_rule_lookup(rule_id, position_id, rule)
    with (
        patches[0],
        patches[1],
        patches[2],
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()) as create_mock,
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "Edited text.",
            original_clause_text="Original clause.",
        )

    entry = r.rationale["residual"]["liability_cap"]
    assert entry["basis"] == "partial"
    assert entry["zone"] == "yellow"
    # Declared zone was yellow and the (downgraded) residual is yellow too
    # -- the ordinary create-exception path runs, not a suspend.
    create_mock.assert_awaited_once()


# ---------------------------------------------------------------------------
# Residual must never go stale across toggle/jump/refine (found during
# jump_to_rung's own review: residual is keyed by rule_key, not by rung, so
# a redline generated green at rung 0 and then moved to a yellow rung used
# to carry its old green residual forward, wrongly auto-suspending the
# yellow rung's approval exception on accept).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_jump_from_green_rung_to_yellow_rung_recomputes_residual_and_requires_approval() -> (
    None
):
    rule_id = uuid.uuid4()
    pref_id, fb1_id = uuid.uuid4(), uuid.uuid4()
    clause_key = uuid.uuid4()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=pref_id,
                rule_id=rule_id,
                kind="preferred",
                rung=0,
                zone="green",
                language="Preferred text.",
            ),
            _n11_position(
                position_id=fb1_id,
                rule_id=rule_id,
                kind="fallback",
                rung=1,
                zone="yellow",
                language="Fallback 1 text.",
            ),
        ],
    )
    rule.playbook_version_id = None
    r = _redline(
        position="preferred",
        position_id=pref_id,
        clause_key=clause_key,
        replacement_text="Preferred text.",
        alternatives=[],
        # Stale: computed back when this redline sat at the green rung 0.
        rationale={"residual": {"liability_cap": {"zone": "green", "basis": "full", "checks": {}}}},
    )
    existing_exception = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_id=rule_id,
        rule_key="liability_cap",
        position_id=fb1_id,
        clause_key=clause_key,
        dedup_key="liability_cap|" + str(clause_key),
        zone="yellow",
        parameter_values={},
        required_info=[],
        rationale="Gate-created.",
        status="requested",
    )

    session = _mock_session(flag=None)
    patches = _patch_rule_lookup(rule_id, pref_id, rule)
    with patches[0], patches[1]:
        redline = await jump_to_rung(session, r, "Original clause.", 1)

    assert redline.position == "fallback_1"
    # The jump itself must already have corrected the stale entry.
    assert redline.rationale["residual"]["liability_cap"]["zone"] != "green"

    full_patches = _patch_full_rule_lookup(rule_id, fb1_id, rule)
    with (
        full_patches[0],
        full_patches[1],
        full_patches[2],
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=existing_exception),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()),
    ):
        await record_decision(
            session,
            redline,
            uuid.uuid4(),
            "liability",
            "accepted",
            "Fallback 1 text.",
        )

    # Must NOT be suspended on the strength of the old green entry.
    assert existing_exception.suspended_at is None


# ---------------------------------------------------------------------------
# Gaps found during jump-to-rung's own review, fixed in the same pass:
# 1. a green rung edited into real risk had no approval path at all;
# 2. a prior approval of different text silently covered an edit;
# 3. the client, not the server, decided what counted as "modified";
# 4. only the primary rule's residual was ever recomputed on an edit;
# 5. the pre-edit proposal text was overwritten and lost.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_modified_on_green_rung_reintroducing_red_line_creates_exception() -> None:
    """Gap 1: a GREEN-declared rung, edited into text that reintroduces the
    rule's own red line, must open an approval exception -- not silently
    accept, just because the rung was declared green."""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    red_line = SimpleNamespace(
        key="no_cap", condition_type="phrase", pattern="uncapped", negate_if=None
    )
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id, rule_id=rule_id, kind="preferred", rung=0, zone="green"
            )
        ],
    )
    rule.red_lines = [red_line]
    rule.playbook_version_id = None
    r = _redline(
        status="proposed",
        position_id=position_id,
        clause_key=clause_key,
        replacement_text="Liability is capped at fees paid.",
        rationale={},
    )

    session = _mock_session(flag=None)
    full_patches = _patch_full_rule_lookup(rule_id, position_id, rule)
    created: list = []

    async def _capture_create(_session: object, exc: object) -> None:
        created.append(exc)

    with (
        full_patches[0],
        full_patches[1],
        full_patches[2],
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=_capture_create),
        patch.object(
            layer1_structural, "find_red_line_matches", new=lambda text, rl: "uncapped" in text
        ),
    ):
        _, event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "Liability is uncapped for any claim.",
            acknowledge_warnings=True,
            original_clause_text="Original clause.",
        )

    assert event.outcome == "modified"
    assert len(created) == 1
    assert created[0].zone == "red"


def _prior_approved_exception(
    *, rule_id, position_id, clause_key, contract_id, expires_at=None
) -> PlaybookException:
    """An ``approved`` row carrying the kind of state only a real, settled
    approval would have -- ``decided_*``/the original ``agreed_text`` --
    plus a stale ``suspended_at`` left over from an earlier task 6.3
    green-residual auto-suspend while it was still approved. Used to prove
    the "modified" reopen path neither destroys that approval's own
    history nor leaves the staleness behind on whatever replaces it."""
    return PlaybookException(
        id=uuid.uuid4(),
        contract_id=contract_id,
        rule_id=rule_id,
        rule_key="liability_cap",
        position_id=position_id,
        clause_key=clause_key,
        dedup_key="liability_cap|" + str(clause_key),
        zone="yellow",
        agreed_text="Fallback 1 text.",
        parameter_values={},
        required_info=[],
        rationale="Approved earlier.",
        status="approved",
        expires_at=expires_at,
        decided_by="alice",
        decided_at=datetime.now(UTC) - timedelta(days=10),
        decided_role_key="commercial_counsel",
        decision_note="Looks fine.",
        suspended_at=datetime.now(UTC) - timedelta(days=1),
        suspended_reason="green_residual",
    )


@pytest.mark.asyncio
async def test_modified_with_prior_approved_exception_withdraws_it_and_opens_a_fresh_one() -> None:
    """Gap 2, and the staleness fix found in a later review: an edit must
    never be silently covered by an approval of different (pre-edit) text.
    The prior approved row -- here also carrying a stale ``suspended_at``
    from an earlier green-residual auto-suspend -- must be explicitly
    closed out (``withdrawn``, unsuspended, its own approval history
    otherwise untouched) rather than mutated in place, and a brand new row
    opened for the edited text with none of that staleness."""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id, rule_id=rule_id, kind="fallback", rung=1, zone="yellow"
            )
        ],
    )
    rule.red_lines = []
    rule.playbook_version_id = None
    r = _redline(
        status="proposed",
        position_id=position_id,
        clause_key=clause_key,
        replacement_text="Fallback 1 text.",
        rationale={},
    )
    original_expires_at = date.today() + timedelta(days=300)
    existing_exception = _prior_approved_exception(
        rule_id=rule_id,
        position_id=position_id,
        clause_key=clause_key,
        contract_id=r.contract_id,
        expires_at=original_expires_at,
    )
    original_decided_at = existing_exception.decided_at

    session = _mock_session(flag=None)
    full_patches = _patch_full_rule_lookup(rule_id, position_id, rule)
    create_mock = AsyncMock(side_effect=lambda _s, e: e)
    with (
        full_patches[0],
        full_patches[1],
        full_patches[2],
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=existing_exception),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=create_mock),
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "Fallback 1 text, with an added carve-out.",
            acknowledge_warnings=True,
            original_clause_text="Original clause.",
        )

    # The old row: explicitly closed out, never silently rewritten to look
    # like a fresh, undecided request, and never left suspended once it no
    # longer describes anything live -- but its own approval history
    # (who/when decided it, its note, what it was agreed against, and
    # when it was due to expire) survives untouched.
    assert existing_exception.status == "withdrawn"
    assert existing_exception.suspended_at is None
    assert existing_exception.suspended_reason is None
    assert existing_exception.agreed_text == "Fallback 1 text."
    assert existing_exception.expires_at == original_expires_at
    assert existing_exception.decided_by == "alice"
    assert existing_exception.decided_at == original_decided_at
    assert existing_exception.decided_role_key == "commercial_counsel"
    assert "Looks fine." in existing_exception.decision_note
    assert "Superseded" in existing_exception.decision_note

    # The new row: a clean request for the edited text, with none of the
    # old row's staleness (or its decision history) carried over.
    create_mock.assert_awaited_once()
    created: PlaybookException = create_mock.call_args[0][1]
    assert created.id != existing_exception.id
    assert created.dedup_key == existing_exception.dedup_key
    assert created.agreed_text == "Fallback 1 text, with an added carve-out."
    assert created.status in ("requested", "unassigned")
    assert created.suspended_at is None
    assert created.suspended_reason is None
    assert created.expires_at is None
    assert created.decided_by is None
    assert created.decided_at is None
    assert created.decided_role_key is None
    assert "covered_by_exception" not in (r.rationale or {})


@pytest.mark.asyncio
async def test_modified_withdraws_prior_approved_before_inserting_the_new_row() -> None:
    """The withdraw must be flushed before the new row is inserted -- never
    relying on ordering within a single flush against the partial unique
    index (``uq_playbook_exception_contract_dedup_open``), which a mocked
    session/repo wouldn't catch a violation of anyway."""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id, rule_id=rule_id, kind="fallback", rung=1, zone="yellow"
            )
        ],
    )
    rule.red_lines = []
    rule.playbook_version_id = None
    r = _redline(
        status="proposed",
        position_id=position_id,
        clause_key=clause_key,
        replacement_text="Fallback 1 text.",
        rationale={},
    )
    existing_exception = _prior_approved_exception(
        rule_id=rule_id, position_id=position_id, clause_key=clause_key, contract_id=r.contract_id
    )

    events: list[str] = []

    async def recording_flush() -> None:
        if existing_exception.status == "withdrawn":
            events.append(f"flush:withdrawn={existing_exception.status}")

    async def recording_create(_session, exception) -> PlaybookException:
        events.append("create")
        return exception

    session = _mock_session(flag=None)
    session.flush = AsyncMock(side_effect=recording_flush)
    full_patches = _patch_full_rule_lookup(rule_id, position_id, rule)
    with (
        full_patches[0],
        full_patches[1],
        full_patches[2],
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=existing_exception),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=recording_create),
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "Fallback 1 text, with an added carve-out.",
            acknowledge_warnings=True,
            original_clause_text="Original clause.",
        )

    # At least one flush saw the old row already withdrawn, and that
    # flush happened strictly before the insert.
    assert "flush:withdrawn=withdrawn" in events
    assert events.index("flush:withdrawn=withdrawn") < events.index("create")


@pytest.mark.asyncio
async def test_modified_with_expired_prior_approval_materialises_not_withdraws() -> None:
    """An already-expired approval is treated exactly as the plain-accept
    path always treated it -- materialised to ``expired`` and replaced by a
    brand new row -- never withdrawn (expiry is checked before
    ``require_fresh_approval`` gets a say)."""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id, rule_id=rule_id, kind="fallback", rung=1, zone="yellow"
            )
        ],
    )
    rule.red_lines = []
    rule.playbook_version_id = None
    r = _redline(
        status="proposed",
        position_id=position_id,
        clause_key=clause_key,
        replacement_text="Fallback 1 text.",
        rationale={},
    )
    existing_exception = _prior_approved_exception(
        rule_id=rule_id,
        position_id=position_id,
        clause_key=clause_key,
        contract_id=r.contract_id,
        expires_at=date.today() - timedelta(days=1),
    )

    session = _mock_session(flag=None)
    full_patches = _patch_full_rule_lookup(rule_id, position_id, rule)
    materialize_mock = AsyncMock()
    create_mock = AsyncMock(side_effect=lambda _s, e: e)
    with (
        full_patches[0],
        full_patches[1],
        full_patches[2],
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=existing_exception),
        ),
        patch.object(
            ops_module.exception_repo, "materialize_expired_exceptions", new=materialize_mock
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=create_mock),
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "Fallback 1 text, with an added carve-out.",
            acknowledge_warnings=True,
            original_clause_text="Original clause.",
        )

    materialize_mock.assert_awaited_once()
    create_mock.assert_awaited_once()
    # Never withdrawn -- materialize_expired_exceptions (mocked above) is
    # the thing responsible for the expired flip; this helper never
    # mutates the old row's status itself in this branch.
    assert existing_exception.status == "approved"
    created: PlaybookException = create_mock.call_args[0][1]
    assert created.id != existing_exception.id
    assert created.agreed_text == "Fallback 1 text, with an added carve-out."


@pytest.mark.asyncio
async def test_modified_with_requested_suspended_row_clears_suspension_in_place() -> None:
    """The ordinary (never-approved) update-in-place path must still
    behave exactly as before for everything but suspension: a
    ``requested``/``unassigned`` row -- carrying a stale ``suspended_at``
    from an earlier accept/gate cycle -- is updated in place (same row, no
    second insert), with its suspension cleared since it no longer
    describes the current decision."""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id, rule_id=rule_id, kind="fallback", rung=1, zone="yellow"
            )
        ],
    )
    rule.red_lines = []
    rule.playbook_version_id = None
    r = _redline(
        status="proposed",
        position_id=position_id,
        clause_key=clause_key,
        replacement_text="Fallback 1 text.",
        rationale={},
    )
    existing_exception = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_id=rule_id,
        rule_key="liability_cap",
        position_id=position_id,
        clause_key=clause_key,
        dedup_key="liability_cap|" + str(clause_key),
        zone="yellow",
        parameter_values={},
        required_info=[],
        rationale="Gate-created.",
        status="requested",
        suspended_at=datetime.now(UTC) - timedelta(days=1),
        suspended_reason="green_residual",
    )

    session = _mock_session(flag=None)
    full_patches = _patch_full_rule_lookup(rule_id, position_id, rule)
    create_mock = AsyncMock()
    with (
        full_patches[0],
        full_patches[1],
        full_patches[2],
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=existing_exception),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=create_mock),
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "Fallback 1 text, with an added carve-out.",
            acknowledge_warnings=True,
            original_clause_text="Original clause.",
        )

    create_mock.assert_not_awaited()
    assert existing_exception.status in ("requested", "unassigned")
    assert existing_exception.agreed_text == "Fallback 1 text, with an added carve-out."
    assert existing_exception.suspended_at is None
    assert existing_exception.suspended_reason is None


@pytest.mark.asyncio
async def test_accepted_with_different_final_text_is_promoted_to_modified() -> None:
    """Gap 3: the server, not the client, decides what counts as an edit --
    outcome="accepted" with a final_text that differs from the redline's
    own replacement_text takes the "modified" path (re-validated, residual
    recomputed), never the unchecked plain-accept path."""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id, rule_id=rule_id, kind="preferred", rung=0, zone="green"
            )
        ],
    )
    rule.red_lines = []
    rule.playbook_version_id = None
    r = _redline(
        status="proposed",
        position_id=position_id,
        replacement_text="Original replacement.",
        rationale={},
    )

    session = _mock_session(flag=None)
    full_patches = _patch_full_rule_lookup(rule_id, position_id, rule)
    # No flag, so no single deciding parameter to re-verify the edit
    # against (see the new green-edit-verification tests below) --
    # unverified falls back to the ordinary exception path, same as a
    # yellow rung, so this now needs the same exception-repo patches that
    # path always needed.
    with (
        full_patches[0],
        full_patches[1],
        full_patches[2],
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()),
    ):
        redline, event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "accepted",
            "An edited replacement.",
            acknowledge_warnings=True,
            original_clause_text="Original clause.",
        )

    assert event.outcome == "modified"
    assert redline.status == "accepted"
    assert redline.replacement_text == "An edited replacement."


@pytest.mark.asyncio
async def test_accepted_with_different_final_text_and_no_clause_raises() -> None:
    """The same promotion, but with no clause available to re-validate
    against -- refused rather than silently falling back to the unchecked
    plain-accept behaviour."""
    r = _redline(status="proposed", replacement_text="Original replacement.")
    session = _mock_session()
    with pytest.raises(ValueError, match="requires both final_text"):
        await record_decision(
            session, r, uuid.uuid4(), "liability", "accepted", "An edited replacement."
        )


@pytest.mark.asyncio
async def test_modified_rescans_secondary_rule_and_requires_acknowledgement() -> None:
    """Gap 4: an edit changes the text for every rule a redline addresses,
    not only the primary one. A secondary rule whose own red line the edit
    reintroduces must surface a warning, caught by the same acknowledge-
    required gate a primary-rule regression would hit."""
    primary_rule_id, primary_position_id = uuid.uuid4(), uuid.uuid4()
    secondary_rule_id, secondary_position_id = uuid.uuid4(), uuid.uuid4()

    primary_rule = _n11_rule(
        primary_rule_id,
        [
            _n11_position(
                position_id=primary_position_id,
                rule_id=primary_rule_id,
                kind="preferred",
                rung=0,
                zone="green",
            )
        ],
    )
    primary_rule.red_lines = []
    primary_rule.playbook_version_id = None

    secondary_red_line = SimpleNamespace(
        key="no_waiver", condition_type="phrase", pattern="waives all rights", negate_if=None
    )
    secondary_rule = SimpleNamespace(
        id=secondary_rule_id,
        rule_key="waiver_clause",
        objections=[],
        red_lines=[secondary_red_line],
        parameters=[],
    )
    secondary_position = SimpleNamespace(
        id=secondary_position_id,
        rule_id=secondary_rule_id,
        zone="green",
        parameter_values={},
        language="Secondary language.",
        rung=2,
        label="Secondary fallback",
    )

    rules_by_id = {primary_rule_id: primary_rule, secondary_rule_id: secondary_rule}
    positions_by_id = {
        primary_position_id: primary_rule.positions[0],
        secondary_position_id: secondary_position,
    }

    r = _redline(
        status="proposed",
        position_id=primary_position_id,
        replacement_text="Original replacement.",
        rationale={
            "addressed_rules": [
                {
                    "rule_key": "liability_cap",
                    "rule_id": str(primary_rule_id),
                    "position_id": str(primary_position_id),
                    "playbook_version_id": None,
                },
                {
                    "rule_key": "waiver_clause",
                    "rule_id": str(secondary_rule_id),
                    "position_id": str(secondary_position_id),
                    "playbook_version_id": None,
                },
            ]
        },
    )

    session = _mock_session(flag=None)
    edited_text = "The counterparty waives all rights to object."

    async def _fake_get_rule_position(_session: object, pid: uuid.UUID) -> object | None:
        return positions_by_id.get(pid)

    async def _fake_get_rule_with_children(_session: object, pid: uuid.UUID) -> object | None:
        position = positions_by_id.get(pid)
        return rules_by_id.get(position.rule_id) if position is not None else None

    async def _fake_get_rule(_session: object, rid: uuid.UUID) -> object | None:
        return rules_by_id.get(rid)

    async def _fake_get_rule_with_children_by_rule_id(
        _session: object, rid: uuid.UUID
    ) -> object | None:
        return rules_by_id.get(rid)

    with (
        patch.object(ops_module.playbook_repo, "get_rule_position", new=_fake_get_rule_position),
        patch.object(
            ops_module.playbook_repo,
            "get_rule_with_children",
            new=AsyncMock(side_effect=_fake_get_rule_with_children_by_rule_id),
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=_fake_get_rule),
        patch.object(
            layer1_structural,
            "find_red_line_matches",
            new=lambda text, rl: "waives all rights" in text,
        ),
        # The primary rule's own rung is green with no flag -- no single
        # deciding parameter to re-verify the edit against, so it's
        # unverified and falls back to the ordinary exception path once
        # the second call below gets past the acknowledge gate.
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()) as create_mock,
    ):
        with pytest.raises(AcknowledgeRequiredError):
            await record_decision(
                session,
                r,
                uuid.uuid4(),
                "liability",
                "modified",
                edited_text,
                original_clause_text="Original clause.",
            )

        # Refused decision: the quality-signal gate must raise before either
        # the primary's own or the secondary's own exception is ever
        # created -- a gap fix elsewhere in this task must not have given
        # `_create_exception_for_acceptance` any side effect that survives
        # a decision this function itself goes on to refuse.
        create_mock.assert_not_awaited()

        redline, event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            edited_text,
            acknowledge_warnings=True,
            original_clause_text="Original clause.",
        )

    assert event.outcome == "modified"
    assert redline.rationale["residual"]["waiver_clause"]["zone"] == "red"
    assert any(
        w.get("code") == "secondary_rule_residual_elevated" and w.get("rule_key") == "waiver_clause"
        for w in redline.rationale["validation_warnings"]
    )


# ---------------------------------------------------------------------------
# Task 5.6/5.11 gap fix (advisor-reviewed): a degraded secondary rule must
# open/reopen a real ``PlaybookException``, not just the dismissable
# ``secondary_rule_residual_elevated`` warning above.
# ---------------------------------------------------------------------------


def _secondary_degradation_fixture(*, primary_zone: str = "green"):
    """Shared primary/secondary rule+position fixture for the exception-
    creation tests below -- the same shape as
    ``test_modified_rescans_secondary_rule_and_requires_acknowledgement``,
    with ``rung``/``label`` added to ``secondary_position`` (read directly
    by ``_create_exception_for_acceptance``'s secondary path, unlike the
    warning-only rescan that test alone exercises)."""
    primary_rule_id, primary_position_id = uuid.uuid4(), uuid.uuid4()
    secondary_rule_id, secondary_position_id = uuid.uuid4(), uuid.uuid4()

    primary_rule = _n11_rule(
        primary_rule_id,
        [
            _n11_position(
                position_id=primary_position_id,
                rule_id=primary_rule_id,
                kind="preferred" if primary_zone == "green" else "fallback",
                rung=0 if primary_zone == "green" else 1,
                zone=primary_zone,
            )
        ],
    )
    primary_rule.red_lines = []
    primary_rule.playbook_version_id = None

    secondary_red_line = SimpleNamespace(
        key="no_waiver", condition_type="phrase", pattern="waives all rights", negate_if=None
    )
    secondary_rule = SimpleNamespace(
        id=secondary_rule_id,
        rule_key="waiver_clause",
        objections=[],
        red_lines=[secondary_red_line],
        parameters=[],
    )
    secondary_position = SimpleNamespace(
        id=secondary_position_id,
        rule_id=secondary_rule_id,
        zone="green",
        parameter_values={},
        language="Secondary language.",
        rung=2,
        label="Secondary fallback",
    )
    rules_by_id = {primary_rule_id: primary_rule, secondary_rule_id: secondary_rule}
    positions_by_id = {
        primary_position_id: primary_rule.positions[0],
        secondary_position_id: secondary_position,
    }
    return (
        primary_rule_id,
        primary_position_id,
        primary_rule,
        secondary_rule_id,
        secondary_position_id,
        secondary_rule,
        secondary_position,
        rules_by_id,
        positions_by_id,
    )


def _secondary_rule_lookup_patches(rules_by_id: dict, positions_by_id: dict):
    async def _fake_get_rule_position(_session: object, pid: uuid.UUID) -> object | None:
        return positions_by_id.get(pid)

    async def _fake_get_rule_with_children(_session: object, rid: uuid.UUID) -> object | None:
        return rules_by_id.get(rid)

    async def _fake_get_rule(_session: object, rid: uuid.UUID) -> object | None:
        return rules_by_id.get(rid)

    return (
        patch.object(ops_module.playbook_repo, "get_rule_position", new=_fake_get_rule_position),
        patch.object(
            ops_module.playbook_repo,
            "get_rule_with_children",
            new=AsyncMock(side_effect=_fake_get_rule_with_children),
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=_fake_get_rule),
    )


@pytest.mark.asyncio
async def test_modified_secondary_rule_degradation_creates_exception() -> None:
    """A secondary rule's own red line, reintroduced by the edit, must open
    a real ``PlaybookException`` -- routed through ``resolver.
    resolve_for_flag`` for the secondary rule's own recovered flag, not an
    unrouted fallback -- not just the dismissable warning."""
    (
        primary_rule_id,
        primary_position_id,
        primary_rule,
        secondary_rule_id,
        secondary_position_id,
        secondary_rule,
        secondary_position,
        rules_by_id,
        positions_by_id,
    ) = _secondary_degradation_fixture()

    clause_key = uuid.uuid4()
    secondary_flag = _flag_row(
        rule_key="waiver_clause", zone="green", red_line_id=uuid.uuid4(), clause_key=clause_key
    )

    r = _redline(
        status="proposed",
        position_id=primary_position_id,
        clause_key=clause_key,
        replacement_text="Original replacement.",
        rationale={
            "addressed_flag_ids": [str(uuid.uuid4()), str(secondary_flag.id)],
            "addressed_rules": [
                {
                    "rule_key": "liability_cap",
                    "rule_id": str(primary_rule_id),
                    "position_id": str(primary_position_id),
                    "playbook_version_id": None,
                },
                {
                    "rule_key": "waiver_clause",
                    "rule_id": str(secondary_rule_id),
                    "position_id": str(secondary_position_id),
                    "playbook_version_id": None,
                },
            ],
        },
    )

    flags_by_id = {secondary_flag.id: secondary_flag}
    session = _mock_session(flag=None)
    session.get = AsyncMock(side_effect=lambda _model, fid: flags_by_id.get(fid))
    edited_text = "The counterparty waives all rights to object."

    approver = Approver(role_key="commercial_counsel", role_id=uuid.uuid4(), sla_hours=48)
    create_mock = AsyncMock(side_effect=lambda _s, e: e)
    resolve_for_flag_mock = AsyncMock(return_value=approver)
    lookup_patches = _secondary_rule_lookup_patches(rules_by_id, positions_by_id)

    with (
        lookup_patches[0],
        lookup_patches[1],
        lookup_patches[2],
        patch.object(
            layer1_structural,
            "find_red_line_matches",
            new=lambda text, rl: "waives all rights" in text,
        ),
        patch.object(ops_module.resolver, "resolve_for_flag", new=resolve_for_flag_mock),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=create_mock),
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            edited_text,
            acknowledge_warnings=True,
            original_clause_text="Original clause.",
        )

    secondary_created = [
        call.args[1]
        for call in create_mock.call_args_list
        if call.args[1].rule_key == "waiver_clause"
    ]
    assert len(secondary_created) == 1
    created = secondary_created[0]
    assert created.flag_id == secondary_flag.id
    assert created.rule_id == secondary_rule_id
    assert created.position_id == secondary_position_id
    assert created.rung == secondary_position.rung
    assert created.zone == "red"
    assert created.approver_role_id == approver.role_id
    assert created.dedup_key == "waiver_clause|" + str(clause_key)
    assert created.status == "requested"
    # The approver was resolved for the secondary's own recovered flag --
    # never the primary's (there isn't one here).
    resolved_flag_arg = resolve_for_flag_mock.call_args_list[0].args[1]
    assert resolved_flag_arg.id == secondary_flag.id


@pytest.mark.asyncio
async def test_modified_secondary_rule_degradation_reopens_approved_exception() -> None:
    """A prior ``approved`` exception for the secondary rule's own
    dedup_key must never silently cover the edited text -- it is withdrawn
    (``require_fresh_approval``, same as the primary path) and a fresh row
    opened, exactly mirroring ``test_modified_with_prior_approved_
    exception_withdraws_it_and_opens_a_fresh_one``."""
    (
        primary_rule_id,
        primary_position_id,
        primary_rule,
        secondary_rule_id,
        secondary_position_id,
        secondary_rule,
        secondary_position,
        rules_by_id,
        positions_by_id,
    ) = _secondary_degradation_fixture()

    clause_key = uuid.uuid4()
    secondary_flag = _flag_row(
        rule_key="waiver_clause", zone="green", red_line_id=uuid.uuid4(), clause_key=clause_key
    )

    r = _redline(
        status="proposed",
        position_id=primary_position_id,
        clause_key=clause_key,
        replacement_text="Original replacement.",
        rationale={
            "addressed_flag_ids": [str(uuid.uuid4()), str(secondary_flag.id)],
            "addressed_rules": [
                {
                    "rule_key": "liability_cap",
                    "rule_id": str(primary_rule_id),
                    "position_id": str(primary_position_id),
                    "playbook_version_id": None,
                },
                {
                    "rule_key": "waiver_clause",
                    "rule_id": str(secondary_rule_id),
                    "position_id": str(secondary_position_id),
                    "playbook_version_id": None,
                },
            ],
        },
    )

    existing_secondary_exception = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_id=secondary_rule_id,
        rule_key="waiver_clause",
        position_id=secondary_position_id,
        clause_key=clause_key,
        dedup_key="waiver_clause|" + str(clause_key),
        zone="green",
        agreed_text="Original replacement.",
        parameter_values={},
        required_info=[],
        rationale="Approved earlier.",
        status="approved",
        expires_at=date.today() + timedelta(days=300),
        decided_by="alice",
        decided_at=datetime.now(UTC) - timedelta(days=10),
        decided_role_key="commercial_counsel",
        decision_note="Looks fine.",
    )

    async def _get_open_by_dedup_async(_session, _contract_id, key):
        if key == existing_secondary_exception.dedup_key:
            return existing_secondary_exception
        return None

    flags_by_id = {secondary_flag.id: secondary_flag}
    session = _mock_session(flag=None)
    session.get = AsyncMock(side_effect=lambda _model, fid: flags_by_id.get(fid))
    edited_text = "The counterparty waives all rights to object."

    approver = Approver(role_key="commercial_counsel", role_id=uuid.uuid4(), sla_hours=48)
    create_mock = AsyncMock(side_effect=lambda _s, e: e)
    lookup_patches = _secondary_rule_lookup_patches(rules_by_id, positions_by_id)

    with (
        lookup_patches[0],
        lookup_patches[1],
        lookup_patches[2],
        patch.object(
            layer1_structural,
            "find_red_line_matches",
            new=lambda text, rl: "waives all rights" in text,
        ),
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(side_effect=_get_open_by_dedup_async),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=create_mock),
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            edited_text,
            acknowledge_warnings=True,
            original_clause_text="Original clause.",
        )

    assert existing_secondary_exception.status == "withdrawn"
    assert "Superseded" in existing_secondary_exception.decision_note

    secondary_created = [
        call.args[1]
        for call in create_mock.call_args_list
        if call.args[1].rule_key == "waiver_clause"
    ]
    assert len(secondary_created) == 1
    created = secondary_created[0]
    assert created.id != existing_secondary_exception.id
    assert created.dedup_key == existing_secondary_exception.dedup_key
    assert created.status == "requested"
    assert created.decided_by is None


@pytest.mark.asyncio
async def test_modified_secondary_rule_stays_clean_creates_no_exception() -> None:
    """A secondary rule whose residual stays green on the edited text gets
    neither a warning nor an exception."""
    (
        primary_rule_id,
        primary_position_id,
        primary_rule,
        secondary_rule_id,
        secondary_position_id,
        secondary_rule,
        secondary_position,
        rules_by_id,
        positions_by_id,
    ) = _secondary_degradation_fixture()

    clause_key = uuid.uuid4()
    secondary_flag = _flag_row(
        rule_key="waiver_clause", zone="green", red_line_id=uuid.uuid4(), clause_key=clause_key
    )

    r = _redline(
        status="proposed",
        position_id=primary_position_id,
        clause_key=clause_key,
        replacement_text="Original replacement.",
        rationale={
            "addressed_flag_ids": [str(uuid.uuid4()), str(secondary_flag.id)],
            "addressed_rules": [
                {
                    "rule_key": "liability_cap",
                    "rule_id": str(primary_rule_id),
                    "position_id": str(primary_position_id),
                    "playbook_version_id": None,
                },
                {
                    "rule_key": "waiver_clause",
                    "rule_id": str(secondary_rule_id),
                    "position_id": str(secondary_position_id),
                    "playbook_version_id": None,
                },
            ],
        },
    )

    flags_by_id = {secondary_flag.id: secondary_flag}
    session = _mock_session(flag=None)
    session.get = AsyncMock(side_effect=lambda _model, fid: flags_by_id.get(fid))
    # Nothing in the edited text matches the secondary rule's own red line.
    edited_text = "A clean edit that touches neither rule's own red line."

    approver = Approver(role_key="commercial_counsel", role_id=uuid.uuid4(), sla_hours=48)
    create_mock = AsyncMock(side_effect=lambda _s, e: e)
    lookup_patches = _secondary_rule_lookup_patches(rules_by_id, positions_by_id)

    with (
        lookup_patches[0],
        lookup_patches[1],
        lookup_patches[2],
        patch.object(layer1_structural, "find_red_line_matches", new=lambda text, rl: False),
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=create_mock),
    ):
        redline, _event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            edited_text,
            original_clause_text="Original clause.",
        )

    assert redline.rationale["residual"]["waiver_clause"]["zone"] == "green"
    assert not any(
        w.get("code") == "secondary_rule_residual_elevated"
        for w in (redline.rationale.get("validation_warnings") or [])
    )
    secondary_created = [
        call.args[1]
        for call in create_mock.call_args_list
        if call.args[1].rule_key == "waiver_clause"
    ]
    assert secondary_created == []


@pytest.mark.asyncio
async def test_modified_primary_and_secondary_exceptions_are_independent() -> None:
    """A "modified" decision whose edit degrades BOTH the primary rule's
    own yellow-rung residual AND a secondary rule's residual must open two
    independent ``PlaybookException`` rows, neither clobbering the other's
    dedup_key/row."""
    (
        primary_rule_id,
        primary_position_id,
        primary_rule,
        secondary_rule_id,
        secondary_position_id,
        secondary_rule,
        secondary_position,
        rules_by_id,
        positions_by_id,
    ) = _secondary_degradation_fixture(primary_zone="yellow")

    clause_key = uuid.uuid4()
    # Each rule gets its own flag, deliberately distinct from the other --
    # proves the primary and secondary exceptions each carry their own
    # flag_id rather than one silently borrowing the other's (a redline
    # with no flag_id at all, as the other secondary tests use, can't
    # catch that kind of mix-up).
    primary_flag = _flag_row(rule_key="liability_cap", zone="yellow", clause_key=clause_key)
    secondary_flag = _flag_row(
        rule_key="waiver_clause", zone="green", red_line_id=uuid.uuid4(), clause_key=clause_key
    )

    r = _redline(
        status="proposed",
        position_id=primary_position_id,
        flag_id=primary_flag.id,
        clause_key=clause_key,
        replacement_text="Fallback 1 text.",
        rationale={
            "addressed_flag_ids": [str(primary_flag.id), str(secondary_flag.id)],
            "addressed_rules": [
                {
                    "rule_key": "liability_cap",
                    "rule_id": str(primary_rule_id),
                    "position_id": str(primary_position_id),
                    "playbook_version_id": None,
                },
                {
                    "rule_key": "waiver_clause",
                    "rule_id": str(secondary_rule_id),
                    "position_id": str(secondary_position_id),
                    "playbook_version_id": None,
                },
            ],
        },
    )

    flags_by_id = {primary_flag.id: primary_flag, secondary_flag.id: secondary_flag}
    session = _mock_session(flag=None)
    session.get = AsyncMock(side_effect=lambda _model, fid: flags_by_id.get(fid))
    edited_text = "Fallback 1 text, which also waives all rights to object."

    approver = Approver(role_key="commercial_counsel", role_id=uuid.uuid4(), sla_hours=48)
    create_mock = AsyncMock(side_effect=lambda _s, e: e)
    lookup_patches = _secondary_rule_lookup_patches(rules_by_id, positions_by_id)

    with (
        lookup_patches[0],
        lookup_patches[1],
        lookup_patches[2],
        patch.object(
            layer1_structural,
            "find_red_line_matches",
            new=lambda text, rl: "waives all rights" in text,
        ),
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=create_mock),
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            edited_text,
            acknowledge_warnings=True,
            original_clause_text="Original clause.",
        )

    created_by_rule_key = {
        call.args[1].rule_key: call.args[1] for call in create_mock.call_args_list
    }
    assert "liability_cap" in created_by_rule_key
    assert "waiver_clause" in created_by_rule_key
    primary_created = created_by_rule_key["liability_cap"]
    secondary_created = created_by_rule_key["waiver_clause"]
    assert primary_created.id != secondary_created.id
    assert primary_created.dedup_key != secondary_created.dedup_key
    assert primary_created.dedup_key == "liability_cap|" + str(clause_key)
    assert secondary_created.dedup_key == "waiver_clause|" + str(clause_key)
    assert primary_created.position_id == primary_position_id
    assert secondary_created.position_id == secondary_position_id
    # Each row carries its own flag -- neither silently took the other's.
    assert primary_created.flag_id == primary_flag.id
    assert secondary_created.flag_id == secondary_flag.id
    assert primary_created.flag_id != secondary_created.flag_id


@pytest.mark.asyncio
async def test_resolve_secondary_flag_prefers_the_strictest_candidate() -> None:
    """Advisor round 2: when more than one flag on the clause shares the
    secondary rule's own rule_key (e.g. a yellow deviation flag and a
    separate red-line flag), ``_resolve_secondary_flag`` must pick the
    strictest one -- never merely the one whose own ``position_id``
    happens to match the frozen provenance snapshot -- so a hard
    ``general_counsel`` floor a less severe candidate would have skipped
    is never silently missed."""
    sec_position_id = uuid.uuid4()
    yellow_flag = _flag_row(
        flag_id=uuid.uuid4(), rule_key="waiver_clause", zone="yellow", position_id=sec_position_id
    )
    red_line_flag = _flag_row(
        flag_id=uuid.uuid4(),
        rule_key="waiver_clause",
        zone="red",
        red_line_id=uuid.uuid4(),
        position_id=None,
    )
    r = _redline(
        status="proposed",
        rationale={
            "addressed_flag_ids": [
                str(uuid.uuid4()),
                str(yellow_flag.id),
                str(red_line_flag.id),
            ]
        },
    )
    flags_by_id = {yellow_flag.id: yellow_flag, red_line_flag.id: red_line_flag}
    session = _mock_session(flag=None)
    session.get = AsyncMock(side_effect=lambda _model, fid: flags_by_id.get(fid))

    resolved = await ops_module._resolve_secondary_flag(
        session, r, "waiver_clause", str(sec_position_id)
    )

    assert resolved is not None
    assert resolved.id == red_line_flag.id


@pytest.mark.asyncio
async def test_modified_secondary_rule_degradation_with_no_recoverable_flag_is_unassigned() -> None:
    """When no flag can be recovered for the secondary rule at all (e.g. no
    ``addressed_flag_ids`` at all), the documented fallback applies: an
    unrouted, unassigned exception keyed on the secondary rule's own
    rule_key/clause_key -- never a borrow of the primary's own flag or
    approver."""
    (
        primary_rule_id,
        primary_position_id,
        primary_rule,
        secondary_rule_id,
        secondary_position_id,
        secondary_rule,
        secondary_position,
        rules_by_id,
        positions_by_id,
    ) = _secondary_degradation_fixture()

    clause_key = uuid.uuid4()
    r = _redline(
        status="proposed",
        position_id=primary_position_id,
        clause_key=clause_key,
        replacement_text="Original replacement.",
        rationale={
            # No "addressed_flag_ids" at all -- `_resolve_secondary_flag`
            # has nothing to recover a flag from.
            "addressed_rules": [
                {
                    "rule_key": "liability_cap",
                    "rule_id": str(primary_rule_id),
                    "position_id": str(primary_position_id),
                    "playbook_version_id": None,
                },
                {
                    "rule_key": "waiver_clause",
                    "rule_id": str(secondary_rule_id),
                    "position_id": str(secondary_position_id),
                    "playbook_version_id": None,
                },
            ],
        },
    )

    session = _mock_session(flag=None)
    edited_text = "The counterparty waives all rights to object."

    create_mock = AsyncMock(side_effect=lambda _s, e: e)
    resolve_for_flag_mock = AsyncMock()
    lookup_patches = _secondary_rule_lookup_patches(rules_by_id, positions_by_id)

    with (
        lookup_patches[0],
        lookup_patches[1],
        lookup_patches[2],
        patch.object(
            layer1_structural,
            "find_red_line_matches",
            new=lambda text, rl: "waives all rights" in text,
        ),
        patch.object(ops_module.resolver, "resolve_for_flag", new=resolve_for_flag_mock),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=create_mock),
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            edited_text,
            acknowledge_warnings=True,
            original_clause_text="Original clause.",
        )

    # No flag at all to resolve an approver for -- `resolve_for_flag` is
    # never even called for the secondary rule.
    resolve_for_flag_mock.assert_not_awaited()
    secondary_created = [
        call.args[1]
        for call in create_mock.call_args_list
        if call.args[1].rule_key == "waiver_clause"
    ]
    assert len(secondary_created) == 1
    created = secondary_created[0]
    assert created.flag_id is None
    assert created.approver_role_id is None
    assert created.status == "unassigned"
    assert created.dedup_key == "waiver_clause|" + str(clause_key)


@pytest.mark.asyncio
async def test_modified_primary_with_no_position_still_files_secondary_exception() -> None:
    """A primary redline with no ``RulePosition`` at all (``position_id``
    never set, no ``flag_id`` either, so neither the primary's own yellow/
    residual branch nor its ungoverned-red-line ``elif`` branch above ever
    runs) must not skip a degraded SECONDARY rule's own exception -- the
    creation loop sits outside that whole ``if position is not None /
    elif`` chain precisely so a primary with nothing to file of its own
    still lets a secondary's real exception through."""
    (
        primary_rule_id,
        primary_position_id,
        primary_rule,
        secondary_rule_id,
        secondary_position_id,
        secondary_rule,
        secondary_position,
        rules_by_id,
        positions_by_id,
    ) = _secondary_degradation_fixture()

    clause_key = uuid.uuid4()
    secondary_flag = _flag_row(
        rule_key="waiver_clause", zone="green", red_line_id=uuid.uuid4(), clause_key=clause_key
    )

    r = _redline(
        status="proposed",
        position_id=None,
        flag_id=None,
        clause_key=clause_key,
        replacement_text="Original replacement.",
        rationale={
            "addressed_flag_ids": [str(uuid.uuid4()), str(secondary_flag.id)],
            "addressed_rules": [
                {
                    "rule_key": "liability_cap",
                    "rule_id": str(primary_rule_id),
                    "position_id": str(primary_position_id),
                    "playbook_version_id": None,
                },
                {
                    "rule_key": "waiver_clause",
                    "rule_id": str(secondary_rule_id),
                    "position_id": str(secondary_position_id),
                    "playbook_version_id": None,
                },
            ],
        },
    )

    flags_by_id = {secondary_flag.id: secondary_flag}
    session = _mock_session(flag=None)
    session.get = AsyncMock(side_effect=lambda _model, fid: flags_by_id.get(fid))
    edited_text = "The counterparty waives all rights to object."

    approver = Approver(role_key="commercial_counsel", role_id=uuid.uuid4(), sla_hours=48)
    create_mock = AsyncMock(side_effect=lambda _s, e: e)
    lookup_patches = _secondary_rule_lookup_patches(rules_by_id, positions_by_id)

    with (
        lookup_patches[0],
        lookup_patches[1],
        lookup_patches[2],
        patch.object(
            layer1_structural,
            "find_red_line_matches",
            new=lambda text, rl: "waives all rights" in text,
        ),
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=create_mock),
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            edited_text,
            acknowledge_warnings=True,
            original_clause_text="Original clause.",
        )

    # Nothing filed for the (nonexistent) primary, exactly one filed for
    # the secondary.
    assert len(create_mock.call_args_list) == 1
    created = create_mock.call_args_list[0].args[1]
    assert created.rule_key == "waiver_clause"
    assert created.flag_id == secondary_flag.id
    assert created.dedup_key == "waiver_clause|" + str(clause_key)


@pytest.mark.asyncio
async def test_accepted_clean_secondary_flag_withdraws_its_gate_exception() -> None:
    """Bug fix (this task): a plain, UNEDITED `outcome="accepted"` must
    still reconcile a SECONDARY flag's own gate row when that flag's
    residual is clean -- not only a "modified" decision. Read straight off
    the secondary `Flag`'s own `matched_rule_id`/`position_id` (never the
    frozen `addressed_rules` snapshot -- `persist._rule_provenance_entries`
    writes that snapshot at generation time regardless of outcome, but only
    `_rescan_secondary_rules_for_modified`'s own RESCAN of it is limited to
    a "modified" decision). The flag was raised RED -- the gate never opens
    a row for a green flag in the first place -- and its residual recomputes
    clean."""
    clause_key = uuid.uuid4()
    secondary_rule_id = uuid.uuid4()
    secondary_position_id = uuid.uuid4()
    secondary_flag = _flag_row(
        rule_key="waiver_clause", zone="red", red_line_id=None, clause_key=clause_key
    )
    secondary_flag.matched_rule_id = secondary_rule_id
    secondary_flag.position_id = secondary_position_id

    r = _redline(
        status="proposed",
        position_id=None,
        flag_id=None,
        clause_key=clause_key,
        replacement_text="Original replacement, never edited.",
        rationale={"addressed_flag_ids": [str(uuid.uuid4()), str(secondary_flag.id)]},
    )

    gate_row = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_key="waiver_clause",
        clause_key=clause_key,
        dedup_key="waiver_clause|" + str(clause_key),
        zone="red",
        parameter_values={},
        required_info=[],
        rationale="Deviation on rule waiver_clause requires approval",
        status="requested",
    )

    flags_by_id = {secondary_flag.id: secondary_flag}
    session = _mock_session(flag=None)
    session.get = AsyncMock(side_effect=lambda _model, fid: flags_by_id.get(fid))

    with (
        patch.object(
            ops_module.playbook_repo,
            "get_rule_with_children",
            new=AsyncMock(return_value=SimpleNamespace(id=secondary_rule_id)),
        ),
        patch.object(
            ops_module.playbook_repo,
            "get_rule_position",
            new=AsyncMock(return_value=SimpleNamespace(id=secondary_position_id)),
        ),
        patch.object(
            ops_module.residual,
            "compute_residual",
            return_value={"zone": "green", "basis": "full", "checks": {}},
        ),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=_gate_row_store(gate_row),
        ),
        patch.object(
            ops_module.exception_repo,
            "get_exception_for_update",
            new=AsyncMock(return_value=gate_row),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()) as create_mock,
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "accepted",
            r.replacement_text,
        )

    create_mock.assert_not_awaited()
    assert gate_row.status == "withdrawn"


@pytest.mark.asyncio
async def test_accepted_dirty_secondary_flag_leaves_its_gate_exception_open() -> None:
    """Companion to the test just above: the secondary flag's residual is
    NOT clean (still yellow) on a plain accept -- its gate row must stay
    open, never withdrawn just because the primary decision happened to
    be a clean accept."""
    clause_key = uuid.uuid4()
    secondary_rule_id = uuid.uuid4()
    secondary_position_id = uuid.uuid4()
    secondary_flag = _flag_row(
        rule_key="waiver_clause", zone="yellow", red_line_id=None, clause_key=clause_key
    )
    secondary_flag.matched_rule_id = secondary_rule_id
    secondary_flag.position_id = secondary_position_id

    r = _redline(
        status="proposed",
        position_id=None,
        flag_id=None,
        clause_key=clause_key,
        replacement_text="Original replacement, never edited.",
        rationale={"addressed_flag_ids": [str(uuid.uuid4()), str(secondary_flag.id)]},
    )

    gate_row = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_key="waiver_clause",
        clause_key=clause_key,
        dedup_key="waiver_clause|" + str(clause_key),
        zone="yellow",
        parameter_values={},
        required_info=[],
        rationale="Deviation on rule waiver_clause requires approval",
        status="requested",
    )

    flags_by_id = {secondary_flag.id: secondary_flag}
    session = _mock_session(flag=None)
    session.get = AsyncMock(side_effect=lambda _model, fid: flags_by_id.get(fid))
    withdraw_mock = AsyncMock()

    with (
        patch.object(
            ops_module.playbook_repo,
            "get_rule_with_children",
            new=AsyncMock(return_value=SimpleNamespace(id=secondary_rule_id)),
        ),
        patch.object(
            ops_module.playbook_repo,
            "get_rule_position",
            new=AsyncMock(return_value=SimpleNamespace(id=secondary_position_id)),
        ),
        patch.object(
            ops_module.residual,
            "compute_residual",
            return_value={"zone": "yellow", "basis": "full", "checks": {}},
        ),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=_gate_row_store(gate_row),
        ),
        patch.object(ops_module.workflow, "withdraw_exception", new=withdraw_mock),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()) as create_mock,
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "accepted",
            r.replacement_text,
        )

    create_mock.assert_not_awaited()
    withdraw_mock.assert_not_awaited()
    assert gate_row.status == "requested"


@pytest.mark.asyncio
async def test_accepted_ruleless_red_line_secondary_withdraws_its_gate_exception() -> None:
    """A secondary flag with no `matched_rule_id`/`position_id` at all --
    only its own `red_line_id` -- must still be reconciled via the
    ruleless red-line fallback path (mirroring the PRIMARY flag's own
    position-less branch), on a plain accept. The red line's flagged
    phrase is genuinely absent from the (never-edited) replacement text,
    so `red_line_requires_approval` clears it deterministically."""
    clause_key = uuid.uuid4()
    red_line_id = uuid.uuid4()
    secondary_flag = _ungoverned_flag_row(
        flag_id=uuid.uuid4(), red_line_id=red_line_id, clause_key=clause_key
    )
    red_line = _ungoverned_red_line(red_line_id=red_line_id, phrase="automatic renewal")

    r = _redline(
        status="proposed",
        position_id=None,
        flag_id=None,
        clause_key=clause_key,
        replacement_text="This agreement terminates with no renewal of any kind.",
        rationale={"addressed_flag_ids": [str(uuid.uuid4()), str(secondary_flag.id)]},
    )

    gate_row = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_key=None,
        clause_key=clause_key,
        dedup_key=f"rl:{red_line_id}|{clause_key}",
        zone="red",
        parameter_values={},
        required_info=[],
        rationale="Deviation on red line auto_renewal requires approval",
        status="requested",
    )

    flags_by_id = {secondary_flag.id: secondary_flag}
    session = _mock_session(flag=None)
    session.get = AsyncMock(side_effect=lambda _model, fid: flags_by_id.get(fid))

    with (
        patch.object(
            ops_module.playbook_repo, "get_red_line", new=AsyncMock(return_value=red_line)
        ),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=_gate_row_store(gate_row),
        ),
        patch.object(
            ops_module.exception_repo,
            "get_exception_for_update",
            new=AsyncMock(return_value=gate_row),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()) as create_mock,
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "accepted",
            r.replacement_text,
        )

    create_mock.assert_not_awaited()
    assert gate_row.status == "withdrawn"


@pytest.mark.asyncio
async def test_modified_clean_secondary_rule_withdraws_its_gate_exception() -> None:
    """Bug fix (this task): the same shared rule/position fixture
    `test_modified_secondary_rule_stays_clean_creates_no_exception` already
    uses (real `residual.compute_residual`, run against a real rule/
    position pair -- only the red-line phrase matcher itself,
    `layer1_structural.find_red_line_matches`, is stubbed to "absent",
    same as that test does), but on the POSITIVE side -- the secondary
    rule's residual stays clean after the edit, so its own real, already-
    open gate row must be withdrawn (proven against the real `workflow.
    withdraw_exception`, keyed by the real `dedup_key` this task's own fix
    computes for it)."""
    (
        primary_rule_id,
        primary_position_id,
        primary_rule,
        secondary_rule_id,
        secondary_position_id,
        secondary_rule,
        secondary_position,
        rules_by_id,
        positions_by_id,
    ) = _secondary_degradation_fixture()

    clause_key = uuid.uuid4()
    secondary_flag = _flag_row(
        rule_key="waiver_clause", zone="red", red_line_id=None, clause_key=clause_key
    )
    secondary_flag.matched_rule_id = secondary_rule_id
    secondary_flag.position_id = secondary_position_id

    r = _redline(
        status="proposed",
        position_id=primary_position_id,
        clause_key=clause_key,
        flag_id=None,
        replacement_text="Original replacement.",
        rationale={
            "addressed_flag_ids": [str(uuid.uuid4()), str(secondary_flag.id)],
            "addressed_rules": [
                {
                    "rule_key": "liability_cap",
                    "rule_id": str(primary_rule_id),
                    "position_id": str(primary_position_id),
                    "playbook_version_id": None,
                },
                {
                    "rule_key": "waiver_clause",
                    "rule_id": str(secondary_rule_id),
                    "position_id": str(secondary_position_id),
                    "playbook_version_id": None,
                },
            ],
        },
    )

    gate_row = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_key="waiver_clause",
        clause_key=clause_key,
        dedup_key="waiver_clause|" + str(clause_key),
        zone="red",
        parameter_values={},
        required_info=[],
        rationale="Deviation on rule waiver_clause requires approval",
        status="requested",
    )

    flags_by_id = {secondary_flag.id: secondary_flag}
    session = _mock_session(flag=None)
    session.get = AsyncMock(side_effect=lambda _model, fid: flags_by_id.get(fid))
    edited_text = "A clean edit that touches neither rule's own red line."

    approver = Approver(role_key="commercial_counsel", role_id=uuid.uuid4(), sla_hours=48)
    lookup_patches = _secondary_rule_lookup_patches(rules_by_id, positions_by_id)

    with (
        lookup_patches[0],
        lookup_patches[1],
        lookup_patches[2],
        patch.object(layer1_structural, "find_red_line_matches", new=lambda text, rl: False),
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=_gate_row_store(gate_row),
        ),
        patch.object(
            ops_module.exception_repo,
            "get_exception_for_update",
            new=AsyncMock(return_value=gate_row),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()) as create_mock,
    ):
        redline, _event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            edited_text,
            original_clause_text="Original clause.",
        )

    assert redline.rationale["residual"]["waiver_clause"]["zone"] == "green"
    secondary_created = [
        call.args[1]
        for call in create_mock.call_args_list
        if call.args[1].rule_key == "waiver_clause"
    ]
    assert secondary_created == []
    assert gate_row.status == "withdrawn"


async def _run_two_secondaries_sharing_a_rule_key(
    *, flag_order: tuple[str, str]
) -> PlaybookException:
    """Shared body for the two ordering variants just below: TWO different
    secondary flags happen to share one `rule_key` (`resolver.dedup_key`'s
    own COALESCE puts `rule_key` ahead of `red_line_id`/`flag_id`, so this
    is a real possible collision, not a contrived one) -- flag "a" reads
    clear via the ruleless red-line path, flag "b" reads NOT clear via the
    rule+position path. Bug fix (this task): their shared gate row must
    stay open regardless of which one `record_decision` happens to
    process first -- a naive "withdraw the moment any one flag on this key
    reads clear" would wrongly close it out whenever "a" was processed
    before "b"."""
    clause_key = uuid.uuid4()
    flag_a = _flag_row(
        rule_key="waiver_clause", zone="green", red_line_id=uuid.uuid4(), clause_key=clause_key
    )
    flag_b = _flag_row(
        rule_key="waiver_clause", zone="yellow", red_line_id=None, clause_key=clause_key
    )
    flag_b.matched_rule_id = uuid.uuid4()
    flag_b.position_id = uuid.uuid4()
    flags = {"a": flag_a, "b": flag_b}
    ordered_ids = [str(flags[name].id) for name in flag_order]

    r = _redline(
        status="proposed",
        position_id=None,
        flag_id=None,
        clause_key=clause_key,
        replacement_text="Some unedited text.",
        rationale={"addressed_flag_ids": [str(uuid.uuid4()), *ordered_ids]},
    )

    gate_row = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_key="waiver_clause",
        clause_key=clause_key,
        dedup_key="waiver_clause|" + str(clause_key),
        zone="yellow",
        parameter_values={},
        required_info=[],
        rationale="Deviation on rule waiver_clause requires approval",
        status="requested",
    )

    flags_by_id = {flag_a.id: flag_a, flag_b.id: flag_b}
    session = _mock_session(flag=None)
    session.get = AsyncMock(side_effect=lambda _model, fid: flags_by_id.get(fid))
    withdraw_mock = AsyncMock()

    with (
        patch.object(
            ops_module.playbook_repo, "get_red_line", new=AsyncMock(return_value=SimpleNamespace())
        ),
        patch.object(ops_module.residual, "red_line_requires_approval", new=lambda rl, text: False),
        patch.object(
            ops_module.playbook_repo,
            "get_rule_with_children",
            new=AsyncMock(return_value=SimpleNamespace()),
        ),
        patch.object(
            ops_module.playbook_repo,
            "get_rule_position",
            new=AsyncMock(return_value=SimpleNamespace()),
        ),
        patch.object(
            ops_module.residual,
            "compute_residual",
            return_value={"zone": "yellow", "basis": "full", "checks": {}},
        ),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=_gate_row_store(gate_row),
        ),
        patch.object(ops_module.workflow, "withdraw_exception", new=withdraw_mock),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()) as create_mock,
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "accepted",
            r.replacement_text,
        )

    create_mock.assert_not_awaited()
    withdraw_mock.assert_not_awaited()
    return gate_row


@pytest.mark.asyncio
async def test_two_secondaries_sharing_a_rule_key_one_dirty_leaves_row_open_ab() -> None:
    """ "a" (clear) processed before "b" (not clear) -- see shared body
    `_run_two_secondaries_sharing_a_rule_key` for the full scenario."""
    gate_row = await _run_two_secondaries_sharing_a_rule_key(flag_order=("a", "b"))
    assert gate_row.status == "requested"


@pytest.mark.asyncio
async def test_two_secondaries_sharing_a_rule_key_one_dirty_leaves_row_open_ba() -> None:
    """ "b" (not clear) processed before "a" (clear) -- same assertion,
    opposite order, to prove this isn't an accident of iteration order.
    See shared body `_run_two_secondaries_sharing_a_rule_key`."""
    gate_row = await _run_two_secondaries_sharing_a_rule_key(flag_order=("b", "a"))
    assert gate_row.status == "requested"


@pytest.mark.asyncio
async def test_positionless_primary_dirty_shares_key_with_clear_secondary_leaves_row_open() -> None:
    """Bug fix (this task): a position-less PRIMARY flag (no deterministic
    check possible at all, so always NOT clear -- see the primary branch's
    own position-less/red-line-less case) shares a `rule_key` with a
    SEPARATE, genuinely clear secondary flag. The shared row must stay
    open: the primary's own lack of verification must not be overridden
    by a sibling secondary's unrelated clearance, any more than the
    reverse (the test above) is allowed to happen."""
    clause_key = uuid.uuid4()
    primary_flag = _flag_row(
        rule_key="waiver_clause", zone="red", red_line_id=None, clause_key=clause_key
    )
    secondary_flag = _flag_row(
        rule_key="waiver_clause", zone="green", red_line_id=uuid.uuid4(), clause_key=clause_key
    )

    r = _redline(
        status="proposed",
        position_id=None,
        clause_key=clause_key,
        flag_id=primary_flag.id,
        replacement_text="Some unedited text.",
        rationale={"addressed_flag_ids": [str(primary_flag.id), str(secondary_flag.id)]},
    )

    gate_row = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_key="waiver_clause",
        clause_key=clause_key,
        dedup_key="waiver_clause|" + str(clause_key),
        zone="red",
        parameter_values={},
        required_info=[],
        rationale="Deviation on rule waiver_clause requires approval",
        status="requested",
    )

    flags_by_id = {primary_flag.id: primary_flag, secondary_flag.id: secondary_flag}
    session = _mock_session(flag=None)
    session.get = AsyncMock(side_effect=lambda _model, fid: flags_by_id.get(fid))
    withdraw_mock = AsyncMock()

    with (
        patch.object(
            ops_module.playbook_repo, "get_red_line", new=AsyncMock(return_value=SimpleNamespace())
        ),
        patch.object(ops_module.residual, "red_line_requires_approval", new=lambda rl, text: False),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=_gate_row_store(gate_row),
        ),
        patch.object(ops_module.workflow, "withdraw_exception", new=withdraw_mock),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()) as create_mock,
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "accepted",
            r.replacement_text,
        )

    create_mock.assert_not_awaited()
    withdraw_mock.assert_not_awaited()
    assert gate_row.status == "requested"


@pytest.mark.asyncio
async def test_modified_preserves_original_proposal_text_and_edit_history() -> None:
    """Gap 5: the pre-edit text must survive the overwrite, for audit."""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id, rule_id=rule_id, kind="preferred", rung=0, zone="green"
            )
        ],
    )
    rule.red_lines = []
    rule.playbook_version_id = None
    r = _redline(
        status="proposed",
        position_id=position_id,
        replacement_text="Original replacement.",
        rationale={},
    )

    session = _mock_session(flag=None)
    full_patches = _patch_full_rule_lookup(rule_id, position_id, rule)
    # No flag -- no single deciding parameter to verify the edit against,
    # so this is unverified and falls back to the ordinary exception path.
    with (
        full_patches[0],
        full_patches[1],
        full_patches[2],
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()),
    ):
        redline, _ = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "An edited replacement.",
            acknowledge_warnings=True,
            original_clause_text="Original clause.",
        )

    assert redline.rationale["original_proposal_text"] == "Original replacement."
    assert redline.rationale["edit_history"] == [
        {
            "text": "Original replacement.",
            "replaced_at": redline.rationale["edit_history"][0]["replaced_at"],
        }
    ]
    assert redline.replacement_text == "An edited replacement."


# ---------------------------------------------------------------------------
# Found during this review: a GREEN-declared rung's own residual coming
# back "green, basis=full" from `compute_residual` means it found no
# problem -- never that it positively confirmed the *edited* text is safe
# (`compute_residual`'s presence/absence checks need a single deciding
# parameter and a parseable rung value to run at all; with neither, they
# never ran). `_reselect_objection_and_revalidate`'s "modified"-only
# downgrade now also re-parses the edited text's own value with
# `validators.worst_candidate_zone` and zones it directly before trusting
# a GREEN rung's residual as green -- anything less than a positive
# green re-parse falls back to the ordinary exception path.
# ---------------------------------------------------------------------------


def _duration_parameter(
    *, key: str = "cap_months", green_limit: float = 12, yellow_limit: float = 24
) -> SimpleNamespace:
    return SimpleNamespace(
        key=key,
        label="Liability cap",
        field_key=None,
        value_type="duration_days",
        unit="months",
        direction="lower_is_better",
        green_limit=green_limit,
        yellow_limit=yellow_limit,
        allowed_values=None,
        preferred_value=None,
        context_overrides=None,
    )


@pytest.mark.asyncio
async def test_modified_green_rung_changed_number_reparses_red_creates_exception() -> None:
    """(a) A GREEN-declared rung is edited so its deciding parameter's own
    re-extracted value zones red -- `compute_residual`'s presence/absence
    check never catches this (the new number is a different token, not a
    retained old one), but re-parsing and re-zoning the edited text
    directly (`validators.worst_candidate_zone`) does, and an exception is
    opened for the real (red) risk."""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    flag_id = uuid.uuid4()
    parameter = _duration_parameter()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id,
                rule_id=rule_id,
                kind="preferred",
                rung=0,
                zone="green",
                language="Liability is capped at a defined term.",
            )
        ],
    )
    rule.red_lines = []
    rule.parameters = [parameter]
    rule.playbook_version_id = None
    flag = _flag_row(
        flag_id=flag_id,
        rule_key="liability_cap",
        clause_key=clause_key,
        parameter_values={"cap_months": "12 months"},
    )
    r = _redline(
        status="proposed",
        position_id=position_id,
        clause_key=clause_key,
        flag_id=flag_id,
        replacement_text="Liability is capped at 12 months.",
        rationale={},
    )

    session = _mock_session(flag=flag)
    full_patches = _patch_full_rule_lookup(rule_id, position_id, rule)
    approver = Approver(role_key=None, role_id=None, sla_hours=None)
    created: list = []

    async def _capture_create(_session: object, exc: object) -> None:
        created.append(exc)

    with (
        full_patches[0],
        full_patches[1],
        full_patches[2],
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=_capture_create),
    ):
        _, event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "Liability is capped at 36 months.",
            acknowledge_warnings=True,
            original_clause_text="Liability is capped at 12 months.",
        )

    assert event.outcome == "modified"
    assert len(created) == 1
    assert created[0].zone == "red"


@pytest.mark.asyncio
async def test_modified_green_rung_ambiguous_parameter_values_creates_exception() -> None:
    """(b) The flag behind this redline has *two* `parameter_values` keys
    (the spec's own example of an unresolvable deciding parameter) -- there
    is nothing unambiguous to re-parse, so `compute_residual`'s clean
    green/full result is unverified, not a pass. The fail-safe direction
    still opens an exception on this genuine edit rather than silently
    letting it through."""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    flag_id = uuid.uuid4()
    # The rule DOES carry a `cap_months` parameter that would resolve the
    # edited text's own "10 months" to a clean green re-parse -- proving
    # the exception below comes from the ambiguity itself (two keys on the
    # flag, so `deciding_parameter` can't pick one), not from the
    # parameter simply being absent from the rule.
    parameter = _duration_parameter()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id,
                rule_id=rule_id,
                kind="preferred",
                rung=0,
                zone="green",
                language="Liability is capped at a defined term.",
            )
        ],
    )
    rule.red_lines = []
    rule.parameters = [parameter]
    rule.playbook_version_id = None
    flag = _flag_row(
        flag_id=flag_id,
        rule_key="liability_cap",
        clause_key=clause_key,
        parameter_values={"cap_months": "12 months", "notice_days": "30 days"},
    )
    r = _redline(
        status="proposed",
        position_id=position_id,
        clause_key=clause_key,
        flag_id=flag_id,
        replacement_text="Liability is capped at 12 months.",
        rationale={},
    )

    session = _mock_session(flag=flag)
    full_patches = _patch_full_rule_lookup(rule_id, position_id, rule)
    approver = Approver(role_key=None, role_id=None, sla_hours=None)
    created: list = []

    async def _capture_create(_session: object, exc: object) -> None:
        created.append(exc)

    with (
        full_patches[0],
        full_patches[1],
        full_patches[2],
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=_capture_create),
    ):
        _, event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "Liability is capped at 10 months.",
            acknowledge_warnings=True,
            original_clause_text="Liability is capped at 12 months.",
        )

    assert event.outcome == "modified"
    assert len(created) == 1
    assert created[0].zone == "yellow"


@pytest.mark.asyncio
async def test_modified_green_rung_with_no_rule_key_has_no_residual_entry_creates_exception() -> (
    None
):
    """``rule.rule_key`` is ``None`` at decision time (ungoverned edge
    case) -- `_reselect_objection_and_revalidate` never has a dict key to
    store the recomputed residual under, so `record_decision` finds no
    residual entry at all for this GREEN-declared rung's "modified"
    decision. The fail-safe direction treats that missing entry as
    unverified (yellow), not as a silent pass."""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id,
                rule_id=rule_id,
                kind="preferred",
                rung=0,
                zone="green",
                language="Liability is capped at a defined term.",
            )
        ],
    )
    rule.red_lines = []
    rule.parameters = []
    rule.playbook_version_id = None
    rule.rule_key = None
    r = _redline(
        status="proposed",
        position_id=position_id,
        replacement_text="Liability is capped at a defined term.",
        rationale={},
    )

    session = _mock_session(flag=None)
    full_patches = _patch_full_rule_lookup(rule_id, position_id, rule)
    created: list = []

    async def _capture_create(_session: object, exc: object) -> None:
        created.append(exc)

    with (
        full_patches[0],
        full_patches[1],
        full_patches[2],
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=_capture_create),
    ):
        _, event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "Liability is capped at a different but still undefined term.",
            acknowledge_warnings=True,
            original_clause_text="Liability is capped at a defined term.",
        )

    assert event.outcome == "modified"
    assert "residual" not in (r.rationale or {}) or r.rationale["residual"] == {}
    assert len(created) == 1
    assert created[0].zone == "yellow"


@pytest.mark.asyncio
async def test_modified_green_rung_multiple_values_worst_one_wins_creates_exception() -> None:
    """A second scenario for (a)/condition 3: the edited text carries two
    parseable candidate values for the deciding parameter, one green and
    one red -- `validators.worst_candidate_zone`'s own point of departure
    from `_candidate_zone` (which would stop at whichever one an unordered
    set's iteration happened to land on first). The worse of the two must
    win, so the exception still opens."""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    flag_id = uuid.uuid4()
    parameter = _duration_parameter()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id,
                rule_id=rule_id,
                kind="preferred",
                rung=0,
                zone="green",
                language="Liability is capped at a defined term.",
            )
        ],
    )
    rule.red_lines = []
    rule.parameters = [parameter]
    rule.playbook_version_id = None
    flag = _flag_row(
        flag_id=flag_id,
        rule_key="liability_cap",
        clause_key=clause_key,
        parameter_values={"cap_months": "12 months"},
    )
    r = _redline(
        status="proposed",
        position_id=position_id,
        clause_key=clause_key,
        flag_id=flag_id,
        replacement_text="Liability is capped at 12 months.",
        rationale={},
    )

    session = _mock_session(flag=flag)
    full_patches = _patch_full_rule_lookup(rule_id, position_id, rule)
    approver = Approver(role_key=None, role_id=None, sla_hours=None)
    created: list = []

    async def _capture_create(_session: object, exc: object) -> None:
        created.append(exc)

    with (
        full_patches[0],
        full_patches[1],
        full_patches[2],
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=_capture_create),
    ):
        _, event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "capped at 10 months, or 36 months for data breaches",
            acknowledge_warnings=True,
            original_clause_text="Liability is capped at 12 months.",
        )

    assert event.outcome == "modified"
    assert len(created) == 1
    assert created[0].zone == "red"


@pytest.mark.asyncio
async def test_modified_green_rung_with_semantic_red_line_still_escalates_to_red() -> None:
    """A GREEN-declared rung whose rule also carries an unassessed
    *semantic* red line (``basis="partial"``) must not cap
    the re-parsed zone at "yellow" -- a confirmed red re-parse has to win
    over the partial-residual downgrade's own yellow ceiling, since real
    red risk stored as merely yellow would route to the wrong approval
    path."""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    flag_id = uuid.uuid4()
    parameter = _duration_parameter()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id,
                rule_id=rule_id,
                kind="preferred",
                rung=0,
                zone="green",
                language="Liability is capped at a defined term.",
            )
        ],
    )
    rule.red_lines = [
        SimpleNamespace(key="semantic_one", condition_type="semantic", pattern=None, negate_if=None)
    ]
    rule.parameters = [parameter]
    rule.playbook_version_id = None
    flag = _flag_row(
        flag_id=flag_id,
        rule_key="liability_cap",
        clause_key=clause_key,
        parameter_values={"cap_months": "12 months"},
    )
    r = _redline(
        status="proposed",
        position_id=position_id,
        clause_key=clause_key,
        flag_id=flag_id,
        replacement_text="Liability is capped at 12 months.",
        rationale={},
    )

    session = _mock_session(flag=flag)
    full_patches = _patch_full_rule_lookup(rule_id, position_id, rule)
    approver = Approver(role_key=None, role_id=None, sla_hours=None)
    created: list = []

    async def _capture_create(_session: object, exc: object) -> None:
        created.append(exc)

    with (
        full_patches[0],
        full_patches[1],
        full_patches[2],
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=_capture_create),
    ):
        _, event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "Liability is capped at 36 months.",
            acknowledge_warnings=True,
            original_clause_text="Liability is capped at 12 months.",
        )

    assert event.outcome == "modified"
    assert len(created) == 1
    assert created[0].zone == "red"


@pytest.mark.asyncio
async def test_modified_green_rung_with_semantic_red_line_safe_edit_is_yellow() -> None:
    """Same rule as above (unassessed semantic red line), but the edit's
    own re-parsed value is green -- the partial-residual downgrade's
    yellow ceiling applies (an unassessed semantic red line is still a
    lower bound, never a clean green), and the re-parse doesn't escalate
    it any further."""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    flag_id = uuid.uuid4()
    parameter = _duration_parameter()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id,
                rule_id=rule_id,
                kind="preferred",
                rung=0,
                zone="green",
                language="Liability is capped at a defined term.",
            )
        ],
    )
    rule.red_lines = [
        SimpleNamespace(key="semantic_one", condition_type="semantic", pattern=None, negate_if=None)
    ]
    rule.parameters = [parameter]
    rule.playbook_version_id = None
    flag = _flag_row(
        flag_id=flag_id,
        rule_key="liability_cap",
        clause_key=clause_key,
        parameter_values={"cap_months": "12 months"},
    )
    r = _redline(
        status="proposed",
        position_id=position_id,
        clause_key=clause_key,
        flag_id=flag_id,
        replacement_text="Liability is capped at 12 months.",
        rationale={},
    )

    session = _mock_session(flag=flag)
    full_patches = _patch_full_rule_lookup(rule_id, position_id, rule)
    approver = Approver(role_key=None, role_id=None, sla_hours=None)
    created: list = []

    async def _capture_create(_session: object, exc: object) -> None:
        created.append(exc)

    with (
        full_patches[0],
        full_patches[1],
        full_patches[2],
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=_capture_create),
    ):
        _, event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "Liability is capped at 10 months.",
            acknowledge_warnings=True,
            original_clause_text="Liability is capped at 12 months.",
        )

    assert event.outcome == "modified"
    assert len(created) == 1
    assert created[0].zone == "yellow"


@pytest.mark.asyncio
async def test_modified_green_rung_changed_number_reparses_green_no_exception() -> None:
    """(c) The edited text's own re-extracted value still zones green --
    the edit is genuinely verified safe (not just "nothing broke"), so no
    exception opens. Proves the fix hasn't over-restricted the honest
    case."""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    flag_id = uuid.uuid4()
    parameter = _duration_parameter()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id,
                rule_id=rule_id,
                kind="preferred",
                rung=0,
                zone="green",
                language="Liability is capped at a defined term.",
            )
        ],
    )
    rule.red_lines = []
    rule.parameters = [parameter]
    rule.playbook_version_id = None
    flag = _flag_row(
        flag_id=flag_id,
        rule_key="liability_cap",
        clause_key=clause_key,
        parameter_values={"cap_months": "12 months"},
    )
    r = _redline(
        status="proposed",
        position_id=position_id,
        clause_key=clause_key,
        flag_id=flag_id,
        replacement_text="Liability is capped at 12 months.",
        rationale={},
    )

    session = _mock_session(flag=flag)
    full_patches = _patch_full_rule_lookup(rule_id, position_id, rule)
    approver = Approver(role_key=None, role_id=None, sla_hours=None)

    with (
        full_patches[0],
        full_patches[1],
        full_patches[2],
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()) as create_mock,
        # Bug fix (this task): record_decision's own gate-reconciliation
        # sweep now also looks up any open gate row for this clean green
        # outcome (to withdraw it, if one exists) -- a bare AsyncMock
        # session can't answer that real lookup, so it's explicitly
        # stubbed "nothing open" here, same as every other exception-aware
        # test in this file already does.
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
    ):
        _, event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "Liability is capped at 10 months.",
            acknowledge_warnings=True,
            original_clause_text="Liability is capped at 12 months.",
        )

    assert event.outcome == "modified"
    create_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_accepted_unedited_green_rung_skips_new_verification_check() -> None:
    """(d) A plain, unedited `outcome="accepted"` (final_text equals the
    redline's own replacement_text, so the server never promotes this to
    "modified") must behave exactly as before this review -- no new
    approval requirement, even for text that would fail the new
    modified-only verification if it ever ran against it."""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    r = _redline(
        status="proposed",
        position_id=position_id,
        replacement_text="Liability is capped at 36 months.",
        rationale={"residual": {"liability_cap": {"zone": "green", "basis": "full", "checks": {}}}},
    )
    position = _mock_rule_position(rule_id, position_id, zone="green")
    rule = _mock_playbook_rule(rule_id, rule_key="liability_cap")

    session = _mock_session(flag=None)
    with (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position)
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=rule)),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()) as create_mock,
    ):
        redline_out, event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "accepted",
            "Liability is capped at 36 months.",
        )

    assert event.outcome == "accepted"
    assert redline_out.status == "accepted"
    create_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# record_decision — the true ungoverned/red-line-only path (`position is
# None`, no `RulePosition`/`PlaybookRule` behind this redline at all):
# "modified" must re-scan the edited text against the flag's own
# `red_line_id` and require approval exactly like the rule-backed path does
# for a reintroduced red line, while a plain unedited "accepted" is
# unaffected.
# ---------------------------------------------------------------------------


def _ungoverned_flag_row(
    *, flag_id: uuid.UUID, red_line_id: uuid.UUID | None, clause_key: uuid.UUID, zone: str = "red"
) -> SimpleNamespace:
    """A red-line-only flag: no `rule_key`, carrying only `red_line_id`."""
    return _flag_row(
        flag_id=flag_id,
        rule_key=None,
        red_line_id=red_line_id,
        clause_key=clause_key,
        zone=zone,
    )


def _ungoverned_red_line(
    *,
    red_line_id: uuid.UUID,
    condition_type: str = "phrase",
    phrase: str = "automatic renewal",
) -> SimpleNamespace:
    """A stand-in for the ORM `RedLine` row `playbook_repo.get_red_line`
    would return -- real enough for `layer1_structural.find_red_line_matches`
    (the un-patched, real matcher) to run against it for a phrase condition."""
    return SimpleNamespace(
        id=red_line_id,
        key="auto_renewal",
        condition_type=condition_type,
        condition={"any": [phrase]} if condition_type == "phrase" else {},
        action="escalate",
    )


@pytest.mark.asyncio
async def test_modified_ungoverned_red_line_reintroduced_creates_exception_with_no_position() -> (
    None
):
    """A red-line-only redline (`position_id=None`, no playbook rule
    matched at all) edited to reintroduce the exact red line its flag was
    raised against must open an approval exception -- `position is None`
    skips every check keyed off a rung, but the new sibling branch must
    still catch this via `Flag.red_line_id`. The created row carries
    `position_id`/`rule_id`/`rung` all `None` (there is nothing to name)
    and `zone` from the flag's own (red) zone."""
    flag_id = uuid.uuid4()
    red_line_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    red_line = _ungoverned_red_line(red_line_id=red_line_id)
    flag = _ungoverned_flag_row(flag_id=flag_id, red_line_id=red_line_id, clause_key=clause_key)
    r = _redline(
        position="preferred",
        position_id=None,
        clause_key=clause_key,
        flag_id=flag_id,
        replacement_text="This agreement terminates automatically with no renewal.",
        rationale={},
    )

    session = _mock_session(flag=flag)
    approver = Approver(role_key=None, role_id=None, sla_hours=None)
    created: list = []

    async def _capture_create(_session: object, exc: object) -> None:
        created.append(exc)

    with (
        patch.object(
            ops_module.playbook_repo, "get_red_line", new=AsyncMock(return_value=red_line)
        ),
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=_capture_create),
    ):
        _, event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "general",
            "modified",
            "This agreement includes automatic renewal unless either party objects in writing.",
            acknowledge_warnings=True,
            original_clause_text="This agreement terminates automatically with no renewal.",
        )

    assert event.outcome == "modified"
    assert len(created) == 1
    exc = created[0]
    assert exc.zone == "red"
    assert exc.position_id is None
    assert exc.rule_id is None
    assert exc.rung is None
    assert exc.flag_id == flag_id


@pytest.mark.asyncio
async def test_modified_ungoverned_red_line_reintroduced_updates_existing_row_in_place() -> None:
    """The common production shape: the gate already opened a `requested`
    row for this ungoverned flag before the reviewer ever touched it. The
    edit's re-scan must update that row in place (never insert a second
    one), and `_create_exception_for_acceptance`'s own `position`/`rule`
    dereferences (now both `None`) must not blow up doing it."""
    flag_id = uuid.uuid4()
    red_line_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    red_line = _ungoverned_red_line(red_line_id=red_line_id)
    flag = _ungoverned_flag_row(flag_id=flag_id, red_line_id=red_line_id, clause_key=clause_key)
    r = _redline(
        position="preferred",
        position_id=None,
        clause_key=clause_key,
        flag_id=flag_id,
        replacement_text="This agreement terminates automatically with no renewal.",
        rationale={},
    )
    existing_exception = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_id=None,
        rule_key=None,
        position_id=None,
        flag_id=flag_id,
        clause_key=clause_key,
        rung=None,
        dedup_key=f"rl:{red_line_id}|{clause_key}",
        zone="red",
        agreed_text=None,
        parameter_values={},
        required_info=[],
        rationale="Ungoverned deviation requires approval",
        status="requested",
    )

    session = _mock_session(flag=flag)
    # A real resolved approver role (the production shape: the gate's own
    # row is almost always already `requested` for a known approver, not
    # `unassigned`) -- proves the row flips to `requested`, not merely
    # stays whatever it already was.
    role_id = uuid.uuid4()
    approver = Approver(role_key="commercial_counsel", role_id=role_id, sla_hours=24)
    create_mock = AsyncMock()

    with (
        patch.object(
            ops_module.playbook_repo, "get_red_line", new=AsyncMock(return_value=red_line)
        ),
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=existing_exception),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=create_mock),
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "general",
            "modified",
            "This agreement includes automatic renewal unless either party objects in writing.",
            acknowledge_warnings=True,
            original_clause_text="This agreement terminates automatically with no renewal.",
        )

    create_mock.assert_not_awaited()
    assert existing_exception.status == "requested"
    assert existing_exception.approver_role_id == role_id
    assert existing_exception.zone == "red"
    assert existing_exception.position_id is None
    assert existing_exception.rule_id is None
    assert existing_exception.rung is None
    assert existing_exception.agreed_text == (
        "This agreement includes automatic renewal unless either party objects in writing."
    )


@pytest.mark.asyncio
async def test_modified_position_less_rule_scoped_red_line_preserves_rule_id() -> None:
    """A *rule-scoped* red line (`flag.rule_key`/`flag.matched_rule_id` set)
    whose redline still has no resolvable position (e.g. the matched
    position row no longer exists) must not lose its rule link just
    because `position`/`rule` are both unavailable in
    `_create_exception_for_acceptance` -- the gate's own prior row (and
    any fresh one) must keep `rule_id` from the flag's own
    `matched_rule_id`, exactly as `app.workflows.gate` itself would set
    it."""
    flag_id = uuid.uuid4()
    red_line_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    rule_id = uuid.uuid4()
    red_line = _ungoverned_red_line(red_line_id=red_line_id)
    flag = _flag_row(
        flag_id=flag_id,
        rule_key="renewal_terms",
        red_line_id=red_line_id,
        clause_key=clause_key,
        zone="red",
    )
    flag.matched_rule_id = rule_id
    r = _redline(
        position="preferred",
        position_id=None,
        clause_key=clause_key,
        flag_id=flag_id,
        replacement_text="This agreement terminates automatically with no renewal.",
        rationale={},
    )
    existing_exception = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_id=rule_id,
        rule_key="renewal_terms",
        position_id=None,
        flag_id=flag_id,
        clause_key=clause_key,
        rung=None,
        dedup_key=f"renewal_terms|{clause_key}",
        zone="red",
        agreed_text=None,
        parameter_values={},
        required_info=[],
        rationale="Deviation on rule renewal_terms requires approval",
        status="requested",
    )

    session = _mock_session(flag=flag)
    approver = Approver(role_key=None, role_id=None, sla_hours=None)

    with (
        patch.object(
            ops_module.playbook_repo, "get_red_line", new=AsyncMock(return_value=red_line)
        ),
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=existing_exception),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()) as create_mock,
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "general",
            "modified",
            "This agreement includes automatic renewal unless either party objects in writing.",
            acknowledge_warnings=True,
            original_clause_text="This agreement terminates automatically with no renewal.",
        )

    create_mock.assert_not_awaited()
    assert existing_exception.rule_id == rule_id
    assert existing_exception.position_id is None
    assert existing_exception.zone == "red"


@pytest.mark.asyncio
async def test_modified_ungoverned_red_line_not_reintroduced_creates_no_exception() -> None:
    """The edit does NOT bring back the red line's own phrase -- no
    exception, same as the rule-backed path's own clean-edit behaviour."""
    flag_id = uuid.uuid4()
    red_line_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    red_line = _ungoverned_red_line(red_line_id=red_line_id)
    flag = _ungoverned_flag_row(flag_id=flag_id, red_line_id=red_line_id, clause_key=clause_key)
    r = _redline(
        position="preferred",
        position_id=None,
        clause_key=clause_key,
        flag_id=flag_id,
        replacement_text="This agreement includes automatic renewal unless either party objects.",
        rationale={},
    )

    session = _mock_session(flag=flag)
    with (
        patch.object(
            ops_module.playbook_repo, "get_red_line", new=AsyncMock(return_value=red_line)
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()) as create_mock,
        # Bug fix (this task): the gate-reconciliation sweep now also
        # looks up any open gate row for this flag (to withdraw it, since
        # the edit cleared the red line) -- stubbed "nothing open" here;
        # the withdrawal itself is covered by its own dedicated test.
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
    ):
        _, event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "general",
            "modified",
            "This agreement does not renew automatically and requires a new written term.",
            acknowledge_warnings=True,
            original_clause_text=(
                "This agreement includes automatic renewal unless either party objects."
            ),
        )

    assert event.outcome == "modified"
    create_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_modified_ungoverned_semantic_red_line_cannot_be_rescanned_creates_exception() -> (
    None
):
    """A red line this module cannot deterministically rescan (`semantic`)
    is never a clean pass for an edit it can't verify -- fail-safe to
    "needs approval", exactly as `residual.compute_residual`'s own
    `basis="partial"` treats an unassessed semantic red line for the
    rule-backed path."""
    flag_id = uuid.uuid4()
    red_line_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    red_line = _ungoverned_red_line(red_line_id=red_line_id, condition_type="semantic")
    flag = _ungoverned_flag_row(flag_id=flag_id, red_line_id=red_line_id, clause_key=clause_key)
    r = _redline(
        position="preferred",
        position_id=None,
        clause_key=clause_key,
        flag_id=flag_id,
        replacement_text="Original text with no bearing on the semantic red line.",
        rationale={},
    )

    session = _mock_session(flag=flag)
    approver = Approver(role_key=None, role_id=None, sla_hours=None)
    created: list = []

    async def _capture_create(_session: object, exc: object) -> None:
        created.append(exc)

    with (
        patch.object(
            ops_module.playbook_repo, "get_red_line", new=AsyncMock(return_value=red_line)
        ),
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=_capture_create),
    ):
        _, event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "general",
            "modified",
            "An edit that is entirely unrelated to the matched phrase.",
            acknowledge_warnings=True,
            original_clause_text="Original text with no bearing on the semantic red line.",
        )

    assert event.outcome == "modified"
    assert len(created) == 1
    assert created[0].zone == "red"


@pytest.mark.asyncio
async def test_accepted_unedited_ungoverned_red_line_creates_no_exception() -> None:
    """A plain, unedited `outcome="accepted"` on a red-line-only redline
    (final_text equals the redline's own replacement_text, so the server
    never promotes this to "modified") never creates a brand-new approval
    requirement -- task 5.11's own rescan-and-create branch stays scoped to
    `outcome == "modified"` only, exactly as before this task's fix.

    This task's own bug-1 fix (reconciling the gate's provisional row on a
    clean final outcome) DOES now look up the red line even for a plain
    "accepted" -- unlike the exception-creation path above, the
    reconciliation sweep must know whether this flag's deviation is still
    live regardless of whether the text was ever edited, so an untouched
    acceptance of an originally-clean ungoverned red line can still have
    its gate row withdrawn. ``get_red_line`` is therefore now awaited --
    the opposite of this test's old assertion -- but still creates no
    exception. The replacement text still contains the red line's own
    flagged phrase ("automatic renewal"), so the deviation this row was
    opened for is genuinely still live: a REAL open gate row (not a
    trivial ``None`` lookup, which would make "not withdrawn" unprovable
    either way) is asserted to stay ``requested``. See
    ``test_modified_ungoverned_red_line_clear_withdraws_gate_exception``
    just below for the positive (phrase genuinely edited out) withdrawal
    case."""
    flag_id = uuid.uuid4()
    red_line_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    flag = _ungoverned_flag_row(flag_id=flag_id, red_line_id=red_line_id, clause_key=clause_key)
    r = _redline(
        position="preferred",
        position_id=None,
        clause_key=clause_key,
        flag_id=flag_id,
        replacement_text="This agreement includes automatic renewal unless either party objects.",
        rationale={},
    )
    red_line = _ungoverned_red_line(red_line_id=red_line_id)

    gate_row = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_key=None,
        clause_key=clause_key,
        dedup_key=f"rl:{red_line_id}|{clause_key}",
        zone="red",
        parameter_values={},
        required_info=[],
        rationale="Deviation on red line auto_renewal requires approval",
        status="requested",
    )

    session = _mock_session(flag=flag)
    get_red_line_mock = AsyncMock(return_value=red_line)
    withdraw_mock = AsyncMock()
    with (
        patch.object(ops_module.playbook_repo, "get_red_line", new=get_red_line_mock),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()) as create_mock,
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=_gate_row_store(gate_row),
        ),
        patch.object(ops_module.workflow, "withdraw_exception", new=withdraw_mock),
    ):
        redline_out, event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "general",
            "accepted",
            "This agreement includes automatic renewal unless either party objects.",
        )

    assert event.outcome == "accepted"
    assert redline_out.status == "accepted"
    get_red_line_mock.assert_awaited_once()
    create_mock.assert_not_awaited()
    withdraw_mock.assert_not_awaited()
    assert gate_row.status == "requested"


@pytest.mark.asyncio
async def test_modified_ungoverned_red_line_clear_withdraws_gate_exception() -> None:
    """Companion to the test just above, with the opposite (positive)
    outcome: the red line's own flagged phrase is genuinely no longer in
    the final text (an edit promoting this to "modified" is simulated the
    same way the route layer would -- `final_text != redline.
    replacement_text`), so `red_line_requires_approval` deterministically
    clears it. The gate's own provisional row for this ungoverned flag
    must be withdrawn -- proven against the REAL `workflow.withdraw_
    exception`, keyed by the same `rl:<red_line_id>|<clause_key>` dedup_key
    the gate itself would have used to open it."""
    flag_id = uuid.uuid4()
    red_line_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    flag = _ungoverned_flag_row(flag_id=flag_id, red_line_id=red_line_id, clause_key=clause_key)
    r = _redline(
        position="preferred",
        position_id=None,
        clause_key=clause_key,
        flag_id=flag_id,
        replacement_text="This agreement includes automatic renewal unless either party objects.",
        rationale={},
    )
    red_line = _ungoverned_red_line(red_line_id=red_line_id)

    gate_row = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_key=None,
        clause_key=clause_key,
        dedup_key=f"rl:{red_line_id}|{clause_key}",
        zone="red",
        parameter_values={},
        required_info=[],
        rationale="Deviation on red line auto_renewal requires approval",
        status="requested",
    )

    session = _mock_session(flag=flag)
    with (
        patch.object(
            ops_module.playbook_repo, "get_red_line", new=AsyncMock(return_value=red_line)
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()) as create_mock,
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=_gate_row_store(gate_row),
        ),
        patch.object(
            ops_module.exception_repo,
            "get_exception_for_update",
            new=AsyncMock(return_value=gate_row),
        ),
    ):
        redline_out, event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "general",
            "modified",
            "This agreement does not renew automatically; either party may decline.",
            acknowledge_warnings=True,
            original_clause_text=(
                "This agreement includes automatic renewal unless either party objects."
            ),
        )

    assert event.outcome == "modified"
    # `record_decision` maps a "modified" outcome onto the REDLINE's own
    # `status="accepted"` (it was, after all, accepted -- just with edited
    # text) -- distinct from `event.outcome`, which keeps "modified".
    assert redline_out.status == "accepted"
    create_mock.assert_not_awaited()
    assert gate_row.status == "withdrawn"


# ---------------------------------------------------------------------------
# record_decision -- bug fix (this task): reconciling the GATE's own
# provisional `playbook_exception` row (opened the moment a non-green flag
# is first raised, well before any human decision) against the decision's
# ACTUAL final outcome. A flag raised yellow/red whose redline is later
# accepted onto a different, safe rung, edited clean, or rejected outright
# must have that provisional row withdrawn, not left open forever.
# ---------------------------------------------------------------------------


def _gate_row_store(*rows: PlaybookException) -> AsyncMock:
    """A key-aware stand-in for ``exception_repo.get_open_exception_by_
    dedup_key`` (mirrors ``test_double_accept_creates_exactly_one_
    exception_row``'s own ``fake_get_open``) -- returns the row whose own
    ``dedup_key`` matches the key the caller actually asked for, ``None``
    otherwise. Catches a wrong/mismatched dedup_key computation that a
    key-agnostic ``AsyncMock(return_value=...)`` never would."""
    store = {row.dedup_key: row for row in rows}
    return AsyncMock(side_effect=lambda _s, _cid, key: store.get(key))


@pytest.mark.asyncio
async def test_accepting_different_green_rung_withdraws_gate_exception() -> None:
    """A flag was raised yellow (the gate opened a `requested` row for it
    the moment review ran). The reviewer ends up accepting a DIFFERENT,
    safe GREEN rung for this same redline/flag instead -- the gate's row
    for the original yellow flag must be withdrawn, not left open.

    Runs the REAL ``workflow.withdraw_exception`` (only ``exception_repo.
    get_exception_for_update`` -- its own row-lock load -- is mocked),
    proving the row's status actually transitions to ``withdrawn``, not
    just that some mock was called. ``get_open_exception_by_dedup_key`` is
    key-aware (``_gate_row_store``), so this also proves this task's own
    dedup_key computation for the withdrawal matches the gate's row --
    not merely that *some* lookup happened to return it."""
    flag_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    rule_id = uuid.uuid4()
    green_position_id = uuid.uuid4()
    flag = _flag_row(
        flag_id=flag_id, rule_key="liability_cap", clause_key=clause_key, zone="yellow"
    )
    r = _redline(
        status="proposed",
        position="fallback_1",
        position_id=green_position_id,
        clause_key=clause_key,
        flag_id=flag_id,
        rationale={"residual": {"liability_cap": {"zone": "green", "basis": "full", "checks": {}}}},
    )
    position = _mock_rule_position(rule_id, green_position_id, zone="green")
    rule = _mock_playbook_rule(rule_id, rule_key="liability_cap")

    gate_row = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_key="liability_cap",
        clause_key=clause_key,
        dedup_key="liability_cap|" + str(clause_key),
        zone="yellow",
        parameter_values={},
        required_info=[],
        rationale="Deviation on rule liability_cap requires approval",
        status="requested",
    )

    session = _mock_session(flag=flag)
    with (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position)
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=rule)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=_gate_row_store(gate_row),
        ),
        patch.object(
            ops_module.exception_repo,
            "get_exception_for_update",
            new=AsyncMock(return_value=gate_row),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()) as create_mock,
    ):
        await record_decision(session, r, uuid.uuid4(), "liability", "accepted", None)

    create_mock.assert_not_awaited()
    assert gate_row.status == "withdrawn"
    assert gate_row.decided_by
    assert gate_row.decision_note


@pytest.mark.asyncio
async def test_rejecting_yellow_flagged_redline_leaves_gate_exception_open() -> None:
    """Same setup, but the reviewer rejects the redline outright. Rejecting
    only discards the PROPOSED fix -- the clause's original, still-flagged
    text stays in the contract untouched, so the gate's row for the flag it
    would have fixed must stay open, not be withdrawn."""
    flag_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    position_id = uuid.uuid4()
    flag = _flag_row(
        flag_id=flag_id, rule_key="liability_cap", clause_key=clause_key, zone="yellow"
    )
    r = _redline(
        status="proposed",
        position_id=position_id,
        clause_key=clause_key,
        flag_id=flag_id,
    )

    gate_row = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_key="liability_cap",
        clause_key=clause_key,
        dedup_key="liability_cap|" + str(clause_key),
        zone="yellow",
        parameter_values={},
        required_info=[],
        rationale="Deviation on rule liability_cap requires approval",
        status="requested",
    )

    session = _mock_session(flag=flag)
    with (
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=_gate_row_store(gate_row),
        ),
        patch.object(
            ops_module.exception_repo,
            "get_exception_for_update",
            new=AsyncMock(return_value=gate_row),
        ),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()) as create_mock,
    ):
        await record_decision(session, r, uuid.uuid4(), "liability", "rejected", None)

    create_mock.assert_not_awaited()
    assert gate_row.status == "requested"
    assert gate_row.decision_note is None


@pytest.mark.asyncio
async def test_modified_edit_on_toggled_green_rung_withdraws_gate_exception() -> None:
    """The reviewer toggled off the originally-flagged yellow rung onto a
    green one, then also edited its text -- the edit re-verifies clean
    (residual stays green), so the gate's row for the original yellow flag
    must still be withdrawn, exactly as a plain accept of that same green
    rung would do (`test_accepting_different_green_rung_withdraws_gate_
    exception`'s own "modified" sibling). The separate yellow-DECLARED-
    rung-with-a-green-residual combination (reachable only by stubbing
    `compute_residual` -- the real function can never improve on a rung's
    own declared zone) has its own dedicated test,
    `test_modified_yellow_rung_with_stubbed_green_residual_withdraws_gate_
    exception`."""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    flag_id = uuid.uuid4()
    parameter = _duration_parameter()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id,
                rule_id=rule_id,
                kind="preferred",
                rung=0,
                zone="green",
                language="Liability is capped at a defined term.",
            )
        ],
    )
    rule.red_lines = []
    rule.parameters = [parameter]
    rule.playbook_version_id = None
    # The flag was originally raised YELLOW (simulating a different,
    # now-superseded rung the gate opened a row for) -- the redline's own
    # *current* rung (reached via an earlier toggle, not modelled here
    # directly) is this fixture's GREEN preferred position.
    flag = _flag_row(
        flag_id=flag_id,
        rule_key="liability_cap",
        clause_key=clause_key,
        zone="yellow",
        parameter_values={"cap_months": "12 months"},
    )
    r = _redline(
        status="proposed",
        position_id=position_id,
        clause_key=clause_key,
        flag_id=flag_id,
        replacement_text="Liability is capped at 12 months.",
        rationale={},
    )

    gate_row = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_key="liability_cap",
        clause_key=clause_key,
        dedup_key="liability_cap|" + str(clause_key),
        zone="yellow",
        parameter_values={},
        required_info=[],
        rationale="Deviation on rule liability_cap requires approval",
        status="requested",
    )

    session = _mock_session(flag=flag)
    full_patches = _patch_full_rule_lookup(rule_id, position_id, rule)
    approver = Approver(role_key=None, role_id=None, sla_hours=None)

    with (
        full_patches[0],
        full_patches[1],
        full_patches[2],
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()) as create_mock,
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=_gate_row_store(gate_row),
        ),
        patch.object(
            ops_module.exception_repo,
            "get_exception_for_update",
            new=AsyncMock(return_value=gate_row),
        ),
    ):
        _, event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "Liability is capped at 10 months.",
            acknowledge_warnings=True,
            original_clause_text="Liability is capped at 12 months.",
        )

    assert event.outcome == "modified"
    create_mock.assert_not_awaited()
    assert gate_row.status == "withdrawn"


@pytest.mark.asyncio
async def test_modified_yellow_rung_with_stubbed_green_residual_withdraws_gate_exception() -> None:
    """Bug fix (this task): the literal combination the task's own spec
    asked for -- a YELLOW-DECLARED rung whose edited text's residual
    recomputes GREEN -- withdraws the gate's row on a "modified" outcome,
    rather than D8's ordinary suspend-only treatment of that same
    combination on a plain, unedited "accepted".

    The real `residual.compute_residual` can never legitimately report a
    zone better than the rung's own declared zone (confirmed by reading
    it: it only ever starts at `declared_zone` and worsens), so this exact
    combination is unreachable through any genuine edit against a real
    rule/position -- it is only ever reachable by directly stubbing
    `compute_residual`'s return value, as this test does. (A real-world
    equivalent would need the playbook's own yellow rung to itself be
    mis-declared more strictly than its own red lines actually require --
    out of scope for a redline-decision-time fix.)"""
    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    flag_id = uuid.uuid4()
    parameter = _duration_parameter()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id,
                rule_id=rule_id,
                kind="fallback",
                rung=1,
                zone="yellow",
                language="Liability is capped at a defined term.",
            )
        ],
    )
    rule.red_lines = []
    rule.parameters = [parameter]
    rule.playbook_version_id = None
    flag = _flag_row(
        flag_id=flag_id,
        rule_key="liability_cap",
        clause_key=clause_key,
        zone="yellow",
        parameter_values={"cap_months": "12 months"},
    )
    r = _redline(
        status="proposed",
        position_id=position_id,
        clause_key=clause_key,
        flag_id=flag_id,
        replacement_text="Liability is capped at 12 months.",
        rationale={},
    )

    gate_row = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_key="liability_cap",
        clause_key=clause_key,
        dedup_key="liability_cap|" + str(clause_key),
        zone="yellow",
        parameter_values={},
        required_info=[],
        rationale="Deviation on rule liability_cap requires approval",
        status="requested",
    )

    session = _mock_session(flag=flag)
    full_patches = _patch_full_rule_lookup(rule_id, position_id, rule)
    approver = Approver(role_key=None, role_id=None, sla_hours=None)
    stubbed_residual = {"zone": "green", "basis": "full", "checks": {}}

    with (
        full_patches[0],
        full_patches[1],
        full_patches[2],
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(ops_module.exception_repo, "create_exception", new=AsyncMock()) as create_mock,
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=_gate_row_store(gate_row),
        ),
        patch.object(
            ops_module.exception_repo,
            "get_exception_for_update",
            new=AsyncMock(return_value=gate_row),
        ),
        patch.object(ops_module.residual, "compute_residual", return_value=stubbed_residual),
        patch.object(
            ops_module, "_suspend_exception_for_acceptance", new=AsyncMock()
        ) as suspend_mock,
    ):
        _, event = await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "Liability is capped at 10 months.",
            acknowledge_warnings=True,
            original_clause_text="Liability is capped at 12 months.",
        )

    assert event.outcome == "modified"
    create_mock.assert_not_awaited()
    suspend_mock.assert_not_awaited()
    assert gate_row.status == "withdrawn"


@pytest.mark.asyncio
async def test_accepting_yellow_rung_never_withdraws_gate_exception() -> None:
    """Regression guard: the ordinary case where the final outcome
    genuinely still needs approval (an unedited accept of a yellow rung)
    must be completely unaffected by this task's reconciliation sweep --
    no premature withdrawal alongside the (still-correct) exception
    creation/update."""
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    flag_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    flag = _flag_row(
        flag_id=flag_id, rule_key="liability_cap", clause_key=clause_key, zone="yellow"
    )
    r = _redline(
        status="proposed",
        position_id=position_id,
        replacement_text="Agreed text.",
        flag_id=flag_id,
        clause_key=clause_key,
    )
    position = _mock_rule_position(
        rule_id, position_id, zone="yellow", approver_role_id=uuid.uuid4()
    )
    rule = _mock_playbook_rule(rule_id, rule_key="liability_cap")
    approver = Approver(role_key="commercial_counsel", role_id=uuid.uuid4(), sla_hours=24)

    # A real OPEN gate row for this exact dedup_key -- not `None` (bug fix,
    # this task): `None` would make withdrawal structurally impossible no
    # matter what the code under test does, proving nothing. Returning a
    # real row and asserting it STAYS `requested` (never flips to
    # `withdrawn`) is the only way this guards against a regression where
    # a yellow rung's own unedited accept wrongly reads as "clear".
    gate_row = PlaybookException(
        id=uuid.uuid4(),
        contract_id=r.contract_id,
        rule_key="liability_cap",
        clause_key=clause_key,
        dedup_key="liability_cap|" + str(clause_key),
        zone="yellow",
        parameter_values={},
        required_info=[],
        rationale="Deviation on rule liability_cap requires approval",
        status="requested",
    )

    session = _mock_session(flag=flag)
    withdraw_mock = AsyncMock()
    with (
        patch.object(
            ops_module.playbook_repo, "get_rule_position", new=AsyncMock(return_value=position)
        ),
        patch.object(ops_module.playbook_repo, "get_rule", new=AsyncMock(return_value=rule)),
        patch.object(ops_module.contract_repo, "get_contract", new=AsyncMock(return_value=None)),
        patch.object(ops_module.resolver, "resolve_for_flag", new=AsyncMock(return_value=approver)),
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=_gate_row_store(gate_row),
        ),
        patch.object(
            ops_module.exception_repo, "create_exception", new=AsyncMock(side_effect=lambda s, e: e)
        ) as create_mock,
        patch.object(ops_module.workflow, "withdraw_exception", new=withdraw_mock),
    ):
        await record_decision(session, r, uuid.uuid4(), "liability", "accepted", r.replacement_text)

    # The gate's own row for this exact dedup_key already exists --
    # updated in place (never a second, duplicate row inserted).
    create_mock.assert_not_awaited()
    withdraw_mock.assert_not_awaited()
    assert gate_row.status == "requested"


@pytest.mark.asyncio
async def test_modified_green_rung_escalated_to_red_routes_stricter_than_original_zone() -> None:
    """Bug fix (this task): an edit that escalates a GREEN rung's residual
    all the way to RED must route the resulting exception's approver
    against that real (red) risk, not the flag's own original (green,
    lower) zone -- a stricter approver (resolved from the escalation
    matrix's own "red" policy) must be assigned than the flag's original
    zone would ever have resolved to (no policy at all, "none_configured").

    No `position.approver_role_id` is set on the fixture's position, so
    `resolver.position_approver` -- which runs ahead of the matrix and
    ignores zone entirely -- never short-circuits this; the real
    `escalation_matrix_approver` chain is exercised end to end, keyed
    purely on the zone this redline's own exception actually carries.
    """
    from app.db.models.authority import ApproverRole, EscalationPolicy

    rule_id = uuid.uuid4()
    position_id = uuid.uuid4()
    flag_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    parameter = _duration_parameter()
    rule = _n11_rule(
        rule_id,
        [
            _n11_position(
                position_id=position_id,
                rule_id=rule_id,
                kind="preferred",
                rung=0,
                zone="green",
                language="Liability is capped at a defined term.",
            )
        ],
    )
    rule.red_lines = []
    rule.parameters = [parameter]
    rule.playbook_version_id = None
    flag = _flag_row(
        flag_id=flag_id,
        rule_key="liability_cap",
        clause_key=clause_key,
        zone="green",
        parameter_values={"cap_months": "12 months"},
    )
    r = _redline(
        status="proposed",
        position_id=position_id,
        clause_key=clause_key,
        flag_id=flag_id,
        replacement_text="Liability is capped at 12 months.",
        rationale={},
    )

    general_counsel = ApproverRole(
        id=uuid.uuid4(),
        key="general_counsel",
        name="GC",
        function="legal",
        level=4,
        default_sla_hours=8,
    )
    red_policy = EscalationPolicy(
        id=uuid.uuid4(),
        zone="red",
        playbook_id=None,
        clause_type=None,
        conditions=None,
        approver_role_id=general_counsel.id,
        sla_hours=8,
        required_info={},
        priority=0,
    )

    async def _list_escalation_policies(session, *, zone):
        return [red_policy] if zone == "red" else []

    async def _get_approver_role(session, role_id):
        return general_counsel if role_id == general_counsel.id else None

    session = _mock_session(flag=flag)
    full_patches = _patch_full_rule_lookup(rule_id, position_id, rule)

    with (
        full_patches[0],
        full_patches[1],
        full_patches[2],
        patch.object(
            approvals_resolver.authority_repo,
            "list_escalation_policies",
            new=_list_escalation_policies,
        ),
        patch.object(
            approvals_resolver.authority_repo, "get_approver_role", new=_get_approver_role
        ),
        patch.object(
            ops_module.exception_repo, "create_exception", new=AsyncMock(side_effect=lambda s, e: e)
        ) as create_mock,
        patch.object(
            ops_module.exception_repo,
            "get_open_exception_by_dedup_key",
            new=AsyncMock(return_value=None),
        ),
    ):
        await record_decision(
            session,
            r,
            uuid.uuid4(),
            "liability",
            "modified",
            "Liability is capped at 10,000 months.",
            acknowledge_warnings=True,
            original_clause_text="Liability is capped at 12 months.",
        )

    create_mock.assert_awaited_once()
    created: PlaybookException = create_mock.call_args[0][1]
    assert created.zone == "red"
    assert created.approver_role_id == general_counsel.id


# ---------------------------------------------------------------------------
# Heading-repair fix (upstream of the DOCX-export heading/numbering bug):
# `toggle_fallback`/`jump_to_rung`/`_apply_rung_change`'s new `heading_text`
# parameter, and `record_decision`'s `outcome="modified"` read-only
# `heading_dropped` check. See `app/services/redline/targeting.py`'s own
# `repair_heading`/`heading_dropped` docstrings for the underlying logic
# (covered on its own in `tests/unit/test_heading_repair.py`) -- these
# tests only check the real operations.py wiring: that the warning
# survives `_reselect_objection_and_revalidate`'s own wholesale
# `rationale["validation_warnings"]` overwrite, that a round trip through
# the ladder never doubles or loses the heading, and that
# `tracked_changes` (computed from the REPAIRED text) shows no diff on the
# heading itself when only the body actually changed.
# ---------------------------------------------------------------------------

_HEADING = "5. Service Levels"
_FULL_CLAUSE = f"{_HEADING}\n\nSupplier shall maintain at least 99.9% uptime, measured monthly."


@pytest.mark.asyncio
async def test_toggle_fallback_restores_headless_alternative_text() -> None:
    """The queued alternative's own text is headless (the real bug shape,
    e.g. a playbook rung's raw canonical `language` with no clause-specific
    heading at all) -- toggling onto it must restore the original heading
    before it ever reaches `redline.replacement_text`."""
    session = _mock_session()
    r = _redline(
        position="preferred",
        replacement_text=_FULL_CLAUSE,
        alternatives=[
            {
                "label": "Fallback 1",
                "text": "Supplier shall maintain at least 99.0% uptime, measured monthly.",
                "position_id": None,
                "rung": 1,
            },
        ],
    )
    await toggle_fallback(session, r, _FULL_CLAUSE, heading_text=_HEADING)
    assert r.replacement_text.startswith(_HEADING)
    assert "99.0% uptime" in r.replacement_text


@pytest.mark.asyncio
async def test_toggle_fallback_round_trip_never_doubles_heading() -> None:
    """Toggling forward to a fallback rung and back to the original rung
    (two `toggle_fallback` calls) must never double or lose the heading --
    `repair_heading`'s own idempotency, exercised through the real ladder
    round trip `_apply_rung_change` drives."""
    session = _mock_session()
    r = _redline(
        position="preferred",
        replacement_text=_FULL_CLAUSE,
        alternatives=[
            {
                "label": "Fallback 1",
                "text": "Supplier shall maintain at least 99.0% uptime, measured monthly.",
                "position_id": None,
                "rung": 1,
            },
        ],
    )
    await toggle_fallback(session, r, _FULL_CLAUSE, heading_text=_HEADING)
    assert r.replacement_text.count(_HEADING) == 1
    await toggle_fallback(session, r, _FULL_CLAUSE, heading_text=_HEADING)
    assert r.replacement_text.count(_HEADING) == 1
    assert r.replacement_text == _FULL_CLAUSE


@pytest.mark.asyncio
async def test_apply_rung_change_tracked_changes_no_diff_on_heading() -> None:
    """`tracked_changes` is computed from the REPAIRED text (after the
    heading is restored), not the raw headless `next_text` -- so no
    tracked-change op overlaps the heading's own span in the original
    text when only the body actually changed."""
    session = _mock_session()
    r = _redline(
        position="preferred",
        replacement_text=_FULL_CLAUSE,
        alternatives=[
            {
                "label": "Fallback 1",
                "text": "Supplier shall maintain at least 99.0% uptime, measured monthly.",
                "position_id": None,
                "rung": 1,
            },
        ],
    )
    await toggle_fallback(session, r, _FULL_CLAUSE, heading_text=_HEADING)
    heading_len = len(_HEADING)

    # Positive assertion, not just "nothing non-equal overlaps the
    # heading": the first change is itself an "equal" op whose own text
    # starts with the heading -- i.e. the heading really is present and
    # literally unchanged at the front of the diff, not merely absent
    # from the non-equal ops by coincidence.
    assert r.tracked_changes
    first = r.tracked_changes[0]
    assert first["op"] == "equal"
    assert first["text"].startswith(_HEADING)

    for change in r.tracked_changes:
        if change["op"] == "equal":
            continue
        # A non-equal op's own old-string span must never overlap
        # [0, heading_len) -- the heading itself was never touched.
        if change["old_start"] == -1:
            continue  # pure insert; nothing to check against old offsets
        assert change["old_start"] >= heading_len, (
            f"tracked change {change!r} overlaps the heading's own span"
        )


@pytest.mark.asyncio
async def test_toggle_fallback_surfaces_heading_changed_warning() -> None:
    """A queued alternative that deliberately rewrites the heading itself
    (not just drops it) surfaces `heading_changed` in
    `rationale.validation_warnings` -- and that code survives
    `_reselect_objection_and_revalidate`'s own wholesale overwrite of that
    key, via its `extra_warnings` plumbing."""
    session = _mock_session()
    r = _redline(
        position="preferred",
        replacement_text=_FULL_CLAUSE,
        alternatives=[
            {
                "label": "Fallback 1",
                "text": (
                    "Uptime Commitments\n\nSupplier shall maintain at least 99.0% uptime, "
                    "measured monthly."
                ),
                "position_id": None,
                "rung": 1,
            },
        ],
    )
    await toggle_fallback(session, r, _FULL_CLAUSE, heading_text=_HEADING)
    codes = [w.get("code") for w in (r.rationale or {}).get("validation_warnings", [])]
    assert "heading_changed" in codes


@pytest.mark.asyncio
async def test_toggle_fallback_no_heading_warning_when_restored_silently() -> None:
    """A silently-restored heading (the ordinary bug case) must never
    surface as a `validation_warnings` entry -- it would otherwise trip
    `record_decision`'s own `AcknowledgeRequiredError` gate on every
    single auto-repaired redline (see `targeting.repair_heading`'s own
    docstring for the reasoning)."""
    session = _mock_session()
    r = _redline(
        position="preferred",
        replacement_text=_FULL_CLAUSE,
        alternatives=[
            {
                "label": "Fallback 1",
                "text": "Supplier shall maintain at least 99.0% uptime, measured monthly.",
                "position_id": None,
                "rung": 1,
            },
        ],
    )
    await toggle_fallback(session, r, _FULL_CLAUSE, heading_text=_HEADING)
    codes = [w.get("code") for w in (r.rationale or {}).get("validation_warnings", [])]
    assert "heading_restored" not in codes
    assert "heading_changed" not in codes
    assert "heading_dropped" not in codes


@pytest.mark.asyncio
async def test_toggle_fallback_without_heading_text_is_unchanged() -> None:
    """The new `heading_text` kwarg defaults to `None` -- every pre-
    existing caller that never passes it behaves byte-for-byte as before
    this fix (no repair attempted at all)."""
    session = _mock_session()
    r = _redline(position="preferred", replacement_text="Preferred text.")
    original_fallback_text = r.alternatives[0]["text"]
    await toggle_fallback(session, r, "Original clause.")
    assert r.replacement_text == original_fallback_text


@pytest.mark.asyncio
async def test_record_decision_modified_never_rewrites_final_text_but_warns_heading_dropped() -> (
    None
):
    """`outcome="modified"` must store `final_text` byte-for-byte,
    even when it drops the clause's own heading -- only a read-only
    `heading_dropped` warning is attached, via the same `extra_warnings`
    mechanism every other validation warning already uses here."""
    session = _mock_session()
    r = _redline(position="preferred", replacement_text=_FULL_CLAUSE)
    headless_final = "Supplier shall maintain at least 99.99% uptime, measured monthly."

    redline_out, _event = await record_decision(
        session,
        r,
        uuid.uuid4(),
        "service_levels",
        "modified",
        headless_final,
        acknowledge_warnings=True,
        original_clause_text=_FULL_CLAUSE,
        clause_heading_text=_HEADING,
    )

    assert redline_out.replacement_text == headless_final
    codes = [w.get("code") for w in (redline_out.rationale or {}).get("validation_warnings", [])]
    assert "heading_dropped" in codes


@pytest.mark.asyncio
async def test_record_decision_modified_no_heading_dropped_warning_when_heading_kept() -> None:
    session = _mock_session()
    r = _redline(position="preferred", replacement_text=_FULL_CLAUSE)
    final_text = f"{_HEADING}\n\nSupplier shall maintain at least 99.99% uptime, measured monthly."

    redline_out, _event = await record_decision(
        session,
        r,
        uuid.uuid4(),
        "service_levels",
        "modified",
        final_text,
        acknowledge_warnings=True,
        original_clause_text=_FULL_CLAUSE,
        clause_heading_text=_HEADING,
    )

    assert redline_out.replacement_text == final_text
    codes = [w.get("code") for w in (redline_out.rationale or {}).get("validation_warnings", [])]
    assert "heading_dropped" not in codes


@pytest.mark.asyncio
async def test_refine_restores_headless_replacement_heading() -> None:
    """`refine`'s own heading-repair wiring: it already fetches the real
    `clause` row internally (for `clause_char_start`) -- no new parameter
    needed -- and uses its `.heading_text` to restore a headless model
    response before persisting it."""
    session = _mock_session()
    r = _redline(replacement_text=_FULL_CLAUSE)
    r.clause_id = uuid.uuid4()
    clause_stub = SimpleNamespace(heading_text=_HEADING, char_start=0)
    canned = _canned_redline_out(
        replacement="Supplier shall maintain at least 99.0% uptime, measured monthly."
    )

    with (
        patch.object(ops_module, "gateway") as mock_gw,
        patch.object(ops_module.clause_repo, "get_clause", new=AsyncMock(return_value=clause_stub)),
    ):
        mock_gw.call_structured.return_value = canned
        await refine(session, r, _FULL_CLAUSE, "Shorten it.")

    assert r.replacement_text.startswith(_HEADING)
    assert "99.0% uptime" in r.replacement_text


@pytest.mark.asyncio
async def test_jump_to_rung_never_queued_restores_heading_on_canonical_language() -> None:
    """Jumping to a rung that was never queued in `redline.alternatives`
    uses the rule position's own canonical `language` (no model wording
    exists for it) -- same "complete contract language, no heading
    instruction" gap as a fresh generation, repaired the same way."""
    session = _mock_session()
    r = _redline(position="preferred", replacement_text=_FULL_CLAUSE, alternatives=[])
    r.position_id = uuid.uuid4()

    position = SimpleNamespace(
        id=uuid.uuid4(),
        rung=2,
        kind="fallback",
        zone="green",
        conditions=None,
        language="Supplier shall maintain at least 98.0% uptime, measured monthly.",
    )
    rule = SimpleNamespace(positions=[position], negotiable=True, objections=[], rule_key=None)
    contract = SimpleNamespace(context={})

    with (
        patch.object(ops_module, "_resolve_rule_with_children", new=AsyncMock(return_value=rule)),
        patch.object(
            ops_module.contract_repo, "get_contract", new=AsyncMock(return_value=contract)
        ),
        patch.object(ops_module.routing, "matches", return_value=True),
    ):
        result = await jump_to_rung(session, r, _FULL_CLAUSE, 2, heading_text=_HEADING)

    assert result.replacement_text.startswith(_HEADING)
    assert "98.0% uptime" in result.replacement_text


# ---------------------------------------------------------------------------
# Sub-clause marker check: `targeting.subclause_markers_missing`'s own
# operations.py wiring -- a separate, narrower, read-only warning from
# `heading_dropped`/`heading_changed` above (pure-function coverage lives in
# `tests/unit/test_subclause_markers.py`). These tests only check that
# `toggle_fallback`/`jump_to_rung`/`record_decision` surface the
# `subclause_marker_missing` code through the same `extra_warnings`
# plumbing the heading checks already use, and that `record_decision`'s
# "modified" outcome never rewrites the reviewer's own typed text.
# ---------------------------------------------------------------------------

_SUBCLAUSE_HEADING = "6. Confidentiality."
_SUBCLAUSE_FULL_CLAUSE = (
    f"{_SUBCLAUSE_HEADING}\n\n"
    "Each party shall protect Confidential Information as follows:\n\n"
    "(a) Each party shall use reasonable care.\n\n"
    "(b) Each party shall not disclose Confidential Information to third "
    "parties.\n"
)


@pytest.mark.asyncio
async def test_toggle_fallback_surfaces_subclause_marker_missing_warning() -> None:
    """A queued alternative that drops one of the clause's own real
    sub-item markers surfaces `subclause_marker_missing` in
    `rationale.validation_warnings` the moment that rung actually becomes
    active -- mirroring `heading_changed`'s own wiring test above."""
    session = _mock_session()
    r = _redline(
        position="preferred",
        replacement_text=_SUBCLAUSE_FULL_CLAUSE,
        alternatives=[
            {
                "label": "Fallback 1",
                "text": (
                    f"{_SUBCLAUSE_HEADING}\n\n"
                    "Each party shall protect Confidential Information as "
                    "follows:\n\n(a) Each party shall use reasonable care.\n"
                ),
                "position_id": None,
                "rung": 1,
            },
        ],
    )
    await toggle_fallback(session, r, _SUBCLAUSE_FULL_CLAUSE, heading_text=_SUBCLAUSE_HEADING)
    codes = [w.get("code") for w in (r.rationale or {}).get("validation_warnings", [])]
    assert "subclause_marker_missing" in codes


@pytest.mark.asyncio
async def test_toggle_fallback_no_subclause_warning_when_markers_preserved() -> None:
    """Toggling onto a rung that keeps every one of the clause's own
    sub-item markers (even if reworded) never surfaces the warning."""
    session = _mock_session()
    r = _redline(
        position="preferred",
        replacement_text=_SUBCLAUSE_FULL_CLAUSE,
        alternatives=[
            {
                "label": "Fallback 1",
                "text": (
                    f"{_SUBCLAUSE_HEADING}\n\n"
                    "Each party shall protect Confidential Information as "
                    "follows:\n\n(a) Each party shall use best efforts.\n\n"
                    "(b) Each party shall not disclose Confidential "
                    "Information to any third party.\n"
                ),
                "position_id": None,
                "rung": 1,
            },
        ],
    )
    await toggle_fallback(session, r, _SUBCLAUSE_FULL_CLAUSE, heading_text=_SUBCLAUSE_HEADING)
    codes = [w.get("code") for w in (r.rationale or {}).get("validation_warnings", [])]
    assert "subclause_marker_missing" not in codes


@pytest.mark.asyncio
async def test_record_decision_modified_never_rewrites_but_warns_subclause_marker_missing() -> (
    None
):
    """`outcome="modified"` must store `final_text` byte-for-byte even
    when it drops one of the clause's own real sub-item markers -- only a
    read-only `subclause_marker_missing` warning is attached, via the
    same `extra_warnings` mechanism `heading_dropped` already uses."""
    session = _mock_session()
    r = _redline(position="preferred", replacement_text=_SUBCLAUSE_FULL_CLAUSE)
    final_dropped_b = (
        f"{_SUBCLAUSE_HEADING}\n\n"
        "Each party shall protect Confidential Information as follows:\n\n"
        "(a) Each party shall use reasonable care.\n"
    )

    redline_out, _event = await record_decision(
        session,
        r,
        uuid.uuid4(),
        "confidentiality",
        "modified",
        final_dropped_b,
        acknowledge_warnings=True,
        original_clause_text=_SUBCLAUSE_FULL_CLAUSE,
        clause_heading_text=_SUBCLAUSE_HEADING,
    )

    assert redline_out.replacement_text == final_dropped_b
    codes = [w.get("code") for w in (redline_out.rationale or {}).get("validation_warnings", [])]
    assert "subclause_marker_missing" in codes


@pytest.mark.asyncio
async def test_record_decision_modified_no_subclause_warning_when_markers_kept() -> None:
    session = _mock_session()
    r = _redline(position="preferred", replacement_text=_SUBCLAUSE_FULL_CLAUSE)
    final_kept = (
        f"{_SUBCLAUSE_HEADING}\n\n"
        "Each party shall protect Confidential Information as follows:\n\n"
        "(a) Each party shall use reasonable efforts.\n\n"
        "(b) Each party shall not disclose Confidential Information to any "
        "third party.\n"
    )

    redline_out, _event = await record_decision(
        session,
        r,
        uuid.uuid4(),
        "confidentiality",
        "modified",
        final_kept,
        acknowledge_warnings=True,
        original_clause_text=_SUBCLAUSE_FULL_CLAUSE,
        clause_heading_text=_SUBCLAUSE_HEADING,
    )

    assert redline_out.replacement_text == final_kept
    codes = [w.get("code") for w in (redline_out.rationale or {}).get("validation_warnings", [])]
    assert "subclause_marker_missing" not in codes


@pytest.mark.asyncio
async def test_refine_surfaces_subclause_marker_missing_without_extra_llm_call() -> None:
    """`refine`'s own sub-clause check runs once, against the model's
    settled `replacement_text` -- it must never trigger
    `_call_and_resolve`'s own paid retry (that retry only exists for an
    unresolved anchored edit)."""
    session = _mock_session()
    r = _redline(replacement_text=_SUBCLAUSE_FULL_CLAUSE)
    r.clause_id = uuid.uuid4()
    clause_stub = SimpleNamespace(heading_text=_SUBCLAUSE_HEADING, char_start=0)
    canned = _canned_redline_out(
        replacement=(
            f"{_SUBCLAUSE_HEADING}\n\n"
            "Each party shall protect Confidential Information as follows:\n\n"
            "(a) Each party shall use reasonable care.\n"
        )
    )

    with (
        patch.object(ops_module, "gateway") as mock_gw,
        patch.object(ops_module.clause_repo, "get_clause", new=AsyncMock(return_value=clause_stub)),
    ):
        mock_gw.call_structured.return_value = canned
        await refine(session, r, _SUBCLAUSE_FULL_CLAUSE, "Shorten it.")
        assert mock_gw.call_structured.call_count == 1

    codes = [w.get("code") for w in (r.rationale or {}).get("validation_warnings", [])]
    assert "subclause_marker_missing" in codes
