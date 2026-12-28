"""Tests for task 3.4 / C10: the deterministic red-line redline path.

``app.services.redline.red_line_path.build`` is unit-tested directly
(no LLM, no DB), and ``generate_for_flags`` is exercised end to end (with
``persist.persist_redline`` left unmocked, same pattern
``tests/unit/test_persist.py`` uses) to confirm an ungoverned red-line flag
never borrows another rule's ladder and its ``decision_event.rule_key`` is
null.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch


@asynccontextmanager
async def _nested_transaction():
    yield


def _make_session():
    session = AsyncMock()
    session.begin_nested = MagicMock(side_effect=_nested_transaction)
    return session


import pytest

from app.db.models.nms import DecisionEvent
from app.db.models.redline import Redline
from app.schemas.analysis import FlagDTO
from app.services.redline.generate import generate_for_flags
from app.services.redline.red_line_path import Skip, build, match_span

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


_MATCHED_TEXT = "shall not be liable for any damages whatsoever"
_CLAUSE_TEXT = (
    "This is a filler opening sentence. "
    "The vendor shall not be liable for any damages whatsoever. "
    "This is the final sentence."
)


def _red_line_flag(
    flag_type: str = "prohibited",
    rule_key: str | None = None,
    red_line_id: uuid.UUID | None = None,
    detail: dict | None = None,
    clause_id: uuid.UUID | None = None,
) -> FlagDTO:
    return FlagDTO(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=clause_id or uuid.uuid4(),
        flag_type=flag_type,
        severity="high",
        source="deterministic",
        char_start=0,
        char_end=10,
        detail=detail if detail is not None else {},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
        rule_key=rule_key,
        red_line_id=red_line_id or uuid.uuid4(),
        zone="red",
    )


def _rule_with_preferred(language: str) -> SimpleNamespace:
    return SimpleNamespace(positions=[SimpleNamespace(kind="preferred", rung=0, language=language)])


# ---------------------------------------------------------------------------
# red_line_path.build — direct unit tests
# ---------------------------------------------------------------------------


def test_block_red_line_strikes_sentence_no_alternatives() -> None:
    flag = _red_line_flag(
        detail={
            "matched_text": _MATCHED_TEXT,
            "action": "block",
            "red_line_key": "no_liability_cap",
        }
    )

    result = build(_CLAUSE_TEXT, flag, None)

    assert not isinstance(result, Skip)
    assert result.alternatives == []
    assert _MATCHED_TEXT not in result.replacement_text
    assert "filler opening sentence" in result.replacement_text
    assert "final sentence" in result.replacement_text


def test_non_block_red_line_replaces_with_rung0_when_rule_known() -> None:
    rule = _rule_with_preferred("Vendor's liability is capped at fees paid in the prior 12 months.")
    flag = _red_line_flag(
        detail={
            "matched_text": _MATCHED_TEXT,
            "action": "escalate",
            "red_line_key": "uncapped_liability",
        }
    )

    result = build(_CLAUSE_TEXT, flag, rule)

    assert not isinstance(result, Skip)
    assert _MATCHED_TEXT not in result.replacement_text
    assert "capped at fees paid" in result.replacement_text
    assert result.alternatives == []


def test_non_block_red_line_strikes_when_rule_unknown() -> None:
    """Rung-0 language is only substituted when the flag's own rule is
    known — an unidentified rule never gets invented replacement wording."""
    flag = _red_line_flag(
        detail={
            "matched_text": _MATCHED_TEXT,
            "action": "escalate",
            "red_line_key": "uncapped_liability",
        }
    )

    result = build(_CLAUSE_TEXT, flag, None)

    assert not isinstance(result, Skip)
    assert _MATCHED_TEXT not in result.replacement_text
    assert "filler opening sentence" in result.replacement_text
    assert "final sentence" in result.replacement_text


def test_semantic_red_line_no_matched_text_is_skipped() -> None:
    flag = _red_line_flag(detail={"red_line_key": "no_offshoring", "action": "block"})

    result = build(_CLAUSE_TEXT, flag, None)

    assert result == Skip("semantic_red_line_no_clause")


def test_semantic_red_line_no_clause_text_is_skipped() -> None:
    flag = _red_line_flag(
        detail={"matched_text": _MATCHED_TEXT, "action": "block", "red_line_key": "k"}
    )

    result = build(None, flag, None)

    assert result == Skip("semantic_red_line_no_clause")


def test_match_span_locates_full_sentence() -> None:
    flag = _red_line_flag(detail={"matched_text": _MATCHED_TEXT})

    span = match_span(_CLAUSE_TEXT, flag)

    assert span is not None
    start, end = span
    sentence = _CLAUSE_TEXT[start:end]
    assert _MATCHED_TEXT in sentence
    assert "filler" not in sentence


# ---------------------------------------------------------------------------
# generate_for_flags integration
# ---------------------------------------------------------------------------


def _make_contract(contract_id: uuid.UUID) -> MagicMock:
    c = MagicMock()
    c.id = contract_id
    c.contract_type = "nda"
    c.counterparty_id = uuid.uuid4()
    c.party_role = "vendor"
    c.paper_origin = "own"
    c.context = None
    return c


def _make_clause(clause_id: uuid.UUID) -> MagicMock:
    c = MagicMock()
    c.id = clause_id
    c.clause_type = "limitation_of_liability"
    c.text = _CLAUSE_TEXT
    c.char_start = 0
    return c


def _make_resolved_with_unrelated_rule() -> MagicMock:
    """An unrelated rule for the *same* clause_type as the flag's clause --
    the clause-type fallback C10 removes would have borrowed this rule's
    ladder for a null-rule_key flag before this task's fix."""
    unrelated_rule = SimpleNamespace(
        id=uuid.uuid4(),
        rule_key="unrelated_rule_key",
        clause_type="limitation_of_liability",
        playbook_version_id=uuid.uuid4(),
        positions=[
            SimpleNamespace(kind="preferred", rung=0, language="Unrelated preferred language.")
        ],
    )
    r = MagicMock()
    r.rules = [unrelated_rule]
    r.pinned_version_ids = []
    r.context_notices = []
    return r


@pytest.mark.asyncio
async def test_global_red_line_flag_gets_no_unrelated_rule() -> None:
    """A global/playbook-scope red-line flag (no rule_key) must not borrow
    the clause-type's unrelated rule, must not call the LLM, and must not
    build NMS context."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = _make_contract(contract_id)
    clause = _make_clause(clause_id)
    flag = _red_line_flag(
        rule_key=None,
        clause_id=clause_id,
        detail={
            "matched_text": _MATCHED_TEXT,
            "action": "escalate",
            "red_line_key": "uncapped_liability",
            "red_line_scope": "global",
        },
    )
    persist_mock = AsyncMock(return_value=(SimpleNamespace(id=uuid.uuid4()), MagicMock()))

    with (
        patch(
            f"{_GENERATE_MODULE}.routing.resolve",
            new=AsyncMock(return_value=_make_resolved_with_unrelated_rule()),
        ),
        patch(
            f"{_GENERATE_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_GENERATE_MODULE}.nms_repo.get_counterparty_pattern") as nms_mock,
        patch(f"{_GENERATE_MODULE}.llm_call.generate_redline") as llm_mock,
        patch(f"{_GENERATE_MODULE}.persist.persist_redline", new=persist_mock),
        patch(
            f"{_GENERATE_MODULE}.redline_repo.get_existing_redline_for_clause",
            new=AsyncMock(return_value=None),
        ),
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=None
        )

    assert result.redlines
    llm_mock.assert_not_called()
    nms_mock.assert_not_called()
    persist_mock.assert_awaited_once()
    assert persist_mock.call_args.kwargs["rule"] is None


@pytest.mark.asyncio
async def test_semantic_red_line_with_no_located_quote_is_skipped() -> None:
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = _make_contract(contract_id)
    clause = _make_clause(clause_id)
    # A contract-wide semantic red line whose quote the model echoed never
    # anchors in this clause's text -- red_line_path.build can't locate it.
    flag = _red_line_flag(
        rule_key=None,
        clause_id=clause_id,
        detail={
            "matched_text": "some text that never appears in the clause",
            "action": "block",
            "red_line_key": "no_offshoring",
            "red_line_scope": "global",
        },
    )

    with (
        patch(
            f"{_GENERATE_MODULE}.routing.resolve",
            new=AsyncMock(return_value=_make_resolved_with_unrelated_rule()),
        ),
        patch(
            f"{_GENERATE_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_GENERATE_MODULE}.llm_call.generate_redline") as llm_mock,
        patch(
            f"{_GENERATE_MODULE}.redline_repo.get_existing_redline_for_clause",
            new=AsyncMock(return_value=None),
        ),
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=None
        )

    assert result.redlines == []
    assert result.skipped == [{"flag_id": str(flag.id), "reason": "semantic_red_line_no_clause"}]
    llm_mock.assert_not_called()


@pytest.mark.asyncio
async def test_block_red_line_end_to_end_strikes_with_no_alternatives_and_null_rule_key() -> None:
    """Full stack with the real ``persist.persist_redline`` (unmocked, a
    bare ``MagicMock`` session): the persisted redline has no alternatives,
    ``rationale.red_line`` records the key/action, and
    ``decision_event.rule_key`` is null for this ungoverned flag."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = _make_contract(contract_id)
    clause = _make_clause(clause_id)
    flag = _red_line_flag(
        rule_key=None,
        clause_id=clause_id,
        detail={
            "matched_text": _MATCHED_TEXT,
            "action": "block",
            "red_line_key": "no_liability_cap",
            "red_line_scope": "playbook",
        },
    )

    session = MagicMock()
    session.flush = AsyncMock()
    session.begin_nested = MagicMock(side_effect=_nested_transaction)

    with (
        patch(
            f"{_GENERATE_MODULE}.routing.resolve",
            new=AsyncMock(return_value=_make_resolved_with_unrelated_rule()),
        ),
        patch(
            f"{_GENERATE_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_GENERATE_MODULE}.nms_repo.get_counterparty_pattern") as nms_mock,
        patch(f"{_GENERATE_MODULE}.llm_call.generate_redline") as llm_mock,
        patch(
            f"{_GENERATE_MODULE}.redline_repo.get_existing_redline_for_clause",
            new=AsyncMock(return_value=None),
        ),
        patch(
            f"{_GENERATE_MODULE}.redline_repo.delete_proposed_for_clause_in_run",
            new=AsyncMock(),
        ),
    ):
        result = await generate_for_flags(
            session, contract, [flag], "balanced", analysis_run_id=None
        )

    llm_mock.assert_not_called()
    nms_mock.assert_not_called()
    assert len(result.redlines) == 1
    redline = result.redlines[0]

    added = [call.args[0] for call in session.add.call_args_list]
    redline_rows = [o for o in added if isinstance(o, Redline)]
    event_rows = [o for o in added if isinstance(o, DecisionEvent)]
    assert len(redline_rows) == 1
    assert len(event_rows) == 1
    event = event_rows[0]

    assert redline.alternatives == []
    assert _MATCHED_TEXT not in redline.replacement_text
    assert redline.rationale["red_line"] == {"key": "no_liability_cap", "action": "block"}
    assert event.rule_key is None
    assert event.rule_id is None
    assert event.playbook_version_id is None


@pytest.mark.asyncio
async def test_rule_scoped_red_line_flag_unaffected() -> None:
    """A rule-scoped red-line flag (``rule_key`` set) is not an ungoverned
    red line -- it keeps going through the normal ladder/LLM path exactly
    as before this task, with its own (correctly resolved) rule."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = _make_contract(contract_id)
    clause = _make_clause(clause_id)
    own_rule = SimpleNamespace(
        id=uuid.uuid4(),
        rule_key="liability_cap_rule",
        clause_type="limitation_of_liability",
        playbook_version_id=uuid.uuid4(),
        positions=[
            SimpleNamespace(
                id=uuid.uuid4(), kind="preferred", rung=0, language="Own rule preferred language."
            )
        ],
        # Task 5.5: select_best_objection now matches against the rung this
        # redline opens at (preferred_position.id), which needs `.id` on the
        # position above, and reads `rule.objections` directly (no fallback
        # positions list any more).
        objections=[],
    )
    resolved = MagicMock()
    resolved.rules = [own_rule]
    resolved.pinned_version_ids = []
    resolved.context_notices = []

    flag = _red_line_flag(
        rule_key="liability_cap_rule",
        clause_id=clause_id,
        detail={"matched_text": _MATCHED_TEXT, "action": "block"},
    )

    redline_out = MagicMock(
        replacement_text="Revised.", explanation="x", counterparty_comment="y", alternatives=[]
    )
    render_result = MagicMock(tracked_changes=[], interference_detected=False, unanchored=False)
    persist_mock = AsyncMock(
        return_value=(SimpleNamespace(id=uuid.uuid4(), rationale={}), MagicMock())
    )

    with (
        patch(f"{_GENERATE_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
        patch(
            f"{_GENERATE_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(
            f"{_GENERATE_MODULE}.nms_repo.get_counterparty_pattern",
            new=AsyncMock(return_value=None),
        ),
        patch(
            f"{_GENERATE_MODULE}.llm_call.generate_redline", return_value=redline_out
        ) as llm_mock,
        patch(f"{_GENERATE_MODULE}.render.render", return_value=render_result),
        patch(f"{_GENERATE_MODULE}.persist.persist_redline", new=persist_mock),
        patch(
            f"{_GENERATE_MODULE}.redline_repo.get_existing_redline_for_clause",
            new=AsyncMock(return_value=None),
        ),
    ):
        result = await generate_for_flags(
            _make_session(),
            contract,
            [flag],
            "balanced",
            analysis_run_id=None,
            playbook_version_ids=[own_rule.playbook_version_id],
        )

    assert result.redlines
    llm_mock.assert_called_once()
    assert persist_mock.call_args.kwargs["rule"] is own_rule


# ---------------------------------------------------------------------------
# Task 5.6 / P2-C + C5: the ungoverned red-line path never calls the model,
# so a qualifying secondary flag on the same clause must never be recorded
# as "addressed" by it -- no secondary_flags reach persist.persist_redline
# for this path, real (unmocked) persist.persist_redline included.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ungoverned_red_line_never_addresses_a_secondary_flag() -> None:
    """A real `persist.persist_redline` call (unmocked, same pattern as
    `test_block_red_line_end_to_end_strikes_with_no_alternatives_and_null_rule_key`
    above): the ungoverned red-line primary plus one qualifying ordinary
    secondary flag on the same clause -- the persisted redline's rationale
    carries only the primary's own flag id, no `addressed_rules`, and
    exactly one pending decision_event."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = _make_contract(contract_id)
    clause = _make_clause(clause_id)

    flag = _red_line_flag(
        rule_key=None,
        clause_id=clause_id,
        detail={
            "matched_text": _MATCHED_TEXT,
            "action": "block",
            "red_line_key": "no_liability_cap",
        },
    )
    secondary = FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type="high_risk",
        severity="high",
        source="deterministic",
        char_start=0,
        char_end=10,
        detail={"reason": "a secondary issue"},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
        rule_key="some_other_rule",
    )

    session = MagicMock()
    session.flush = AsyncMock()
    session.begin_nested = MagicMock(side_effect=_nested_transaction)

    with (
        patch(
            f"{_GENERATE_MODULE}.routing.resolve_pinned",
            new=AsyncMock(return_value=_make_resolved_with_unrelated_rule()),
        ),
        patch(
            f"{_GENERATE_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_GENERATE_MODULE}.nms_repo.get_counterparty_pattern") as nms_mock,
        patch(f"{_GENERATE_MODULE}.llm_call.generate_redline") as llm_mock,
        patch(
            f"{_GENERATE_MODULE}.redline_repo.get_existing_redline_for_clause",
            new=AsyncMock(return_value=None),
        ),
        patch(
            f"{_GENERATE_MODULE}.redline_repo.delete_proposed_for_clause_in_run",
            new=AsyncMock(),
        ),
    ):
        result = await generate_for_flags(
            session, contract, [flag, secondary], "balanced", analysis_run_id=None
        )

    llm_mock.assert_not_called()
    nms_mock.assert_not_called()
    assert len(result.redlines) == 1
    redline = result.redlines[0]

    assert redline.rationale["addressed_flag_ids"] == [str(flag.id)]
    assert "addressed_rules" not in redline.rationale

    added = [call.args[0] for call in session.add.call_args_list]
    event_rows = [o for o in added if isinstance(o, DecisionEvent)]
    assert len(event_rows) == 1
