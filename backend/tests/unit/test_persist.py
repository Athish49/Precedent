"""Unit tests for app.services.redline.persist (T-049)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.diff.differ import Change
from app.core.llm.schemas.redline import AlternativeProposal, RedlineOut
from app.db.models.nms import DecisionEvent
from app.db.models.redline import Redline
from app.schemas.analysis import FlagDTO
from app.schemas.playbook import RuleObjectionResponse, RulePositionResponse
from app.services.redline import persist as persist_module
from app.services.redline.render import RenderResult


def _position(position_id: uuid.UUID, rung: int = 1) -> RulePositionResponse:
    now = datetime.now(UTC)
    return RulePositionResponse(
        id=position_id,
        rule_id=uuid.uuid4(),
        kind="fallback",
        rung=rung,
        label="Fallback",
        language="Fallback language.",
        summary=None,
        zone="yellow",
        approver_role_id=None,
        conditions=None,
        give_get=None,
        internal_note=None,
        created_at=now,
        updated_at=now,
    )


def _objection(
    recommended_position_id: uuid.UUID | None, response: str = "Canned response."
) -> RuleObjectionResponse:
    now = datetime.now(UTC)
    return RuleObjectionResponse(
        id=uuid.uuid4(),
        rule_id=uuid.uuid4(),
        objection="They object.",
        their_rationale=None,
        response=response,
        talking_points=None,
        recommended_position_id=recommended_position_id,
        frequency=None,
        counterparty_profile=None,
        created_at=now,
        updated_at=now,
    )


def _rule(positions: list, objections: list):
    from types import SimpleNamespace

    return SimpleNamespace(
        id=uuid.uuid4(),
        rule_key="liability_cap",
        playbook_version_id=uuid.uuid4(),
        positions=positions,
        objections=objections,
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def contract_id() -> uuid.UUID:
    return uuid.uuid4()


@pytest.fixture
def counterparty_id() -> uuid.UUID:
    return uuid.uuid4()


@pytest.fixture
def flag(contract_id: uuid.UUID) -> FlagDTO:
    return FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=uuid.uuid4(),
        flag_type="missing",
        severity="high",
        source="deterministic",
        char_start=10,
        char_end=50,
        detail={},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
    )


@pytest.fixture
def redline_out() -> RedlineOut:
    return RedlineOut(
        replacement_text="Replacement clause text.",
        alternatives=[
            AlternativeProposal(label="Option A", text="Alt text A"),
            AlternativeProposal(label="Option B", text="Alt text B"),
        ],
        explanation="This clause was missing a limitation of liability cap.",
        counterparty_comment="We propose adding a liability cap of 2x fees.",
    )


@pytest.fixture
def render_result() -> RenderResult:
    change = Change(
        op="insert", text=" new text", old_start=-1, old_end=-1, new_start=10, new_end=19
    )
    return RenderResult(tracked_changes=[change], interference_detected=False)


@pytest.fixture
def mock_session() -> MagicMock:
    session = MagicMock()
    session.flush = AsyncMock()
    return session


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_persist_redline_returns_tuple(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    """persist_redline returns a (Redline, DecisionEvent) tuple."""
    from app.services.redline.persist import persist_redline

    result = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language="Liability shall not exceed 2x annual fees.",
    )

    assert isinstance(result, tuple)
    assert len(result) == 2
    redline, event = result
    assert isinstance(redline, Redline)
    assert isinstance(event, DecisionEvent)


@pytest.mark.asyncio
async def test_rationale_dict_keys(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    """rationale dict contains all expected keys with correct values."""
    from app.services.redline.persist import persist_redline

    preferred_language = "Liability shall not exceed 2x annual fees."
    redline, _ = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="firm",
        preferred_language=preferred_language,
    )

    rationale = redline.rationale
    assert "playbook_position" in rationale
    assert "flag_type" in rationale
    assert "flag_severity" in rationale
    assert "explanation" in rationale
    assert "stance_mode" in rationale
    assert "interference_detected" in rationale

    assert rationale["playbook_position"] == preferred_language
    assert rationale["flag_type"] == flag.flag_type
    assert rationale["flag_severity"] == flag.severity
    assert rationale["explanation"] == redline_out.explanation
    assert rationale["stance_mode"] == "firm"
    assert rationale["interference_detected"] is False


@pytest.mark.asyncio
async def test_tracked_changes_serialised_to_dicts(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    """tracked_changes is stored as a list of dicts (not Change objects)."""
    from app.services.redline.persist import persist_redline

    redline, _ = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="light",
        preferred_language=None,
    )

    assert isinstance(redline.tracked_changes, list)
    assert len(redline.tracked_changes) == 1
    change_dict = redline.tracked_changes[0]
    assert isinstance(change_dict, dict)
    assert "op" in change_dict
    assert "text" in change_dict
    assert change_dict["op"] == "insert"


@pytest.mark.asyncio
async def test_decision_event_outcome_pending(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    """DecisionEvent is created with outcome='pending'."""
    from app.services.redline.persist import persist_redline

    _, event = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="indemnification",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language=None,
    )

    assert event.outcome == "pending"
    assert event.position_offered == "preferred"
    assert event.recommended_stance == "balanced"


@pytest.mark.asyncio
async def test_session_add_called_twice(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    """Both Redline and DecisionEvent cause session.add to be called."""
    from app.services.redline.persist import persist_redline

    await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="indemnification",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language=None,
    )

    assert mock_session.add.call_count == 2
    added_objects = [call.args[0] for call in mock_session.add.call_args_list]
    types = {type(o) for o in added_objects}
    assert Redline in types
    assert DecisionEvent in types


# ---------------------------------------------------------------------------
# related_moves (task 5.5 / C4: cross-rule objection recommendations)
# ---------------------------------------------------------------------------


def test_related_moves_no_rule_returns_empty() -> None:
    assert persist_module.related_moves(None, uuid.uuid4()) == []


def test_related_moves_excludes_current_position_match() -> None:
    """An objection matching the current rung is an in-ladder match
    (``ladder.select_best_objection``'s job), not a cross-rule 'related
    move' -- it must not also show up here."""
    current = _position(uuid.uuid4())
    objection = _objection(recommended_position_id=current.id)
    rule = _rule([current], [objection])

    assert persist_module.related_moves(rule, current.id) == []


def test_related_moves_excludes_own_other_rung() -> None:
    """An objection recommending a *different* rung of this same rule's own
    ladder is not cross-rule either -- only a position outside this rule's
    own ``positions`` counts."""
    current = _position(uuid.uuid4(), rung=0)
    other_rung = _position(uuid.uuid4(), rung=1)
    objection = _objection(recommended_position_id=other_rung.id)
    rule = _rule([current, other_rung], [objection])

    assert persist_module.related_moves(rule, current.id) == []


def test_related_moves_includes_cross_rule_recommendation() -> None:
    """An objection recommending a position that belongs to a different
    rule (not in *rule*'s own ``positions``) is surfaced as a related move
    rather than silently dropped."""
    current = _position(uuid.uuid4())
    foreign_position_id = uuid.uuid4()
    objection = _objection(recommended_position_id=foreign_position_id)
    rule = _rule([current], [objection])

    moves = persist_module.related_moves(rule, current.id)

    assert moves == [
        {"objection_id": str(objection.id), "recommended_position_id": str(foreign_position_id)}
    ]


def test_related_moves_ignores_objections_with_no_recommendation() -> None:
    current = _position(uuid.uuid4())
    objection = _objection(recommended_position_id=None)
    rule = _rule([current], [objection])

    assert persist_module.related_moves(rule, current.id) == []


@pytest.mark.asyncio
async def test_persist_redline_writes_related_moves_in_rationale(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    """persist_redline wires ``related_moves`` into ``rationale`` when the
    resolved rule carries a cross-rule objection recommendation."""
    from app.services.redline.persist import persist_redline

    preferred = _position(uuid.uuid4(), rung=0)
    foreign_position_id = uuid.uuid4()
    objection = _objection(recommended_position_id=foreign_position_id)
    rule = _rule([preferred], [objection])

    redline, _ = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language="Liability shall not exceed 2x annual fees.",
        rule=rule,
        preferred_position=preferred,
    )

    assert redline.rationale["related_moves"] == [
        {"objection_id": str(objection.id), "recommended_position_id": str(foreign_position_id)}
    ]


@pytest.mark.asyncio
async def test_persist_redline_no_related_moves_key_when_empty(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    """No ``related_moves`` key at all when there is nothing to report --
    matches the other optional rationale keys (``red_line``, ``input_hash``)."""
    from app.services.redline.persist import persist_redline

    redline, _ = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language=None,
    )

    assert "related_moves" not in redline.rationale


# ---------------------------------------------------------------------------
# Task 5.6 / P2-C + C5: addressed_flag_ids, addressed_rules, one pending
# decision_event per distinct addressed rule_key.
# ---------------------------------------------------------------------------


def _secondary_flag(contract_id: uuid.UUID, rule_key: str | None, position_id=None) -> FlagDTO:
    return FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=uuid.uuid4(),
        flag_type="dependency",
        severity="medium",
        source="deterministic",
        char_start=None,
        char_end=None,
        detail={"reason": "a dependency issue"},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
        rule_key=rule_key,
        position_id=position_id,
    )


@pytest.mark.asyncio
async def test_addressed_flag_ids_includes_primary_only_when_no_secondary(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    from app.services.redline.persist import persist_redline

    redline, _ = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language=None,
    )

    assert redline.rationale["addressed_flag_ids"] == [str(flag.id)]
    assert "addressed_rules" not in redline.rationale


@pytest.mark.asyncio
async def test_two_flags_one_redline_two_addressed_ids_two_events(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    """The task's own acceptance test: two flags on one clause (the primary
    `flag` fixture, from rule 'liability_cap', plus one secondary flag from
    a different rule) -- one redline, two addressed ids, two pending
    decision_events, each with its own rule's provenance."""
    from app.services.redline.persist import persist_redline

    preferred = _position(uuid.uuid4(), rung=0)
    rule = _rule([preferred], [])
    secondary_rule = _rule([], [])
    secondary_rule.rule_key = "insurance_minimum"
    secondary_position_id = uuid.uuid4()
    secondary_flag = _secondary_flag(
        contract_id, rule_key="insurance_minimum", position_id=secondary_position_id
    )

    redline, primary_event = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language="Liability shall not exceed 2x annual fees.",
        rule=rule,
        preferred_position=preferred,
        secondary_flags=[(secondary_flag, secondary_rule)],
    )

    assert redline.rationale["addressed_flag_ids"] == [str(flag.id), str(secondary_flag.id)]
    provenance = redline.rationale["addressed_rules"]
    assert len(provenance) == 2
    by_key = {e["rule_key"]: e for e in provenance}
    assert by_key["liability_cap"]["position_id"] == str(preferred.id)
    assert by_key["insurance_minimum"]["position_id"] == str(secondary_position_id)
    assert by_key["insurance_minimum"]["rule_id"] == str(secondary_rule.id)

    added_events = [
        call.args[0]
        for call in mock_session.add.call_args_list
        if isinstance(call.args[0], DecisionEvent)
    ]
    assert len(added_events) == 2
    by_rule_key = {e.rule_key: e for e in added_events}
    assert set(by_rule_key) == {"liability_cap", "insurance_minimum"}
    assert all(e.outcome == "pending" for e in added_events)
    assert primary_event.rule_key == "liability_cap"


@pytest.mark.asyncio
async def test_secondary_flag_same_rule_key_as_primary_dedupes_to_one_event(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    from app.services.redline.persist import persist_redline

    preferred = _position(uuid.uuid4(), rung=0)
    rule = _rule([preferred], [])
    same_rule_secondary = _secondary_flag(contract_id, rule_key="liability_cap")
    # Resolved to the *same* rule as the primary (same rule_key) -- this is
    # the real dedup case, distinct from "unresolved rule" (sec_rule=None),
    # which is covered separately below.
    same_rule_resolved = _rule([preferred], [])

    redline, _ = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language=None,
        rule=rule,
        preferred_position=preferred,
        secondary_flags=[(same_rule_secondary, same_rule_resolved)],
    )

    assert redline.rationale["addressed_flag_ids"] == [str(flag.id), str(same_rule_secondary.id)]
    assert "addressed_rules" not in redline.rationale

    added_events = [
        call.args[0]
        for call in mock_session.add.call_args_list
        if isinstance(call.args[0], DecisionEvent)
    ]
    assert len(added_events) == 1


@pytest.mark.asyncio
async def test_secondary_flag_with_unresolved_rule_contributes_no_extra_event(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    """A secondary flag *does* carry a rule_key, but that rule never
    resolved (not in this run's pinned playbook versions -- mirroring the
    C6 check already applied to the primary flag) -- `generate.py` passes
    `sec_rule=None` for it. No provenance entry, no event: never fall back
    to the flag's own `rule_key` string, which would manufacture an event
    with no real rule_id/playbook_version_id behind it."""
    from app.services.redline.persist import persist_redline

    unresolved_secondary = _secondary_flag(contract_id, rule_key="insurance_minimum")

    redline, _ = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language=None,
        secondary_flags=[(unresolved_secondary, None)],
    )

    assert redline.rationale["addressed_flag_ids"] == [
        str(flag.id),
        str(unresolved_secondary.id),
    ]
    assert "addressed_rules" not in redline.rationale

    added_events = [
        call.args[0]
        for call in mock_session.add.call_args_list
        if isinstance(call.args[0], DecisionEvent)
    ]
    assert len(added_events) == 1


@pytest.mark.asyncio
async def test_secondary_flag_with_no_rule_at_all_contributes_no_extra_event(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    """A secondary flag with no rule_key at all (neither its own
    ``flag.rule_key`` nor a resolved rule) never produces a provenance
    entry -- there is no rule_key to dedupe or attach an event to."""
    from app.services.redline.persist import persist_redline

    unruled_secondary = _secondary_flag(contract_id, rule_key=None)

    redline, _ = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language=None,
        secondary_flags=[(unruled_secondary, None)],
    )

    assert redline.rationale["addressed_flag_ids"] == [str(flag.id), str(unruled_secondary.id)]
    assert "addressed_rules" not in redline.rationale

    added_events = [
        call.args[0]
        for call in mock_session.add.call_args_list
        if isinstance(call.args[0], DecisionEvent)
    ]
    assert len(added_events) == 1


# ---------------------------------------------------------------------------
# Task 5.7 / N7: deterministic explanation on the rule-matched path.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_explanation_deterministic_regardless_of_model_text(
    mock_session, contract_id, counterparty_id, flag, render_result
):
    """Two calls with the same rule/position but different model-produced
    `explanation` text must persist the exact same explanation -- it is
    computed in code from the position/rule, never trusted from the LLM,
    once a rule actually matched."""
    from app.services.redline.persist import persist_redline

    preferred = _position(uuid.uuid4(), rung=0)
    preferred.summary = "Mutual 12-month liability cap."
    rule = _rule([preferred], [])
    rule.risk_rationale = "Uncapped liability creates open-ended exposure."

    redline_out_a = RedlineOut(
        replacement_text="Replacement A.",
        alternatives=[],
        explanation="Random model explanation A, totally different each time.",
        counterparty_comment="Comment A.",
    )
    redline_out_b = RedlineOut(
        replacement_text="Replacement B.",
        alternatives=[],
        explanation="A completely different random explanation B.",
        counterparty_comment="Comment B.",
    )

    redline_a, _ = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out_a,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language="Liability shall not exceed 2x annual fees.",
        rule=rule,
        preferred_position=preferred,
    )
    redline_b, _ = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out_b,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language="Liability shall not exceed 2x annual fees.",
        rule=rule,
        preferred_position=preferred,
    )

    assert redline_a.explanation == redline_b.explanation
    assert redline_a.explanation == (
        "Mutual 12-month liability cap. Uncapped liability creates open-ended exposure."
    )
    assert redline_a.rationale["explanation"] == redline_a.explanation
    # Neither model's own text leaked through.
    assert "Random model explanation" not in redline_a.explanation
    assert "completely different random" not in redline_b.explanation


@pytest.mark.asyncio
async def test_explanation_uses_model_text_on_free_form_path(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    """No rule matched (the free-form path, rule=None) -- the model's own
    `explanation` is kept, exactly as before this task."""
    from app.services.redline.persist import persist_redline

    redline, _ = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language=None,
    )

    assert redline.explanation == redline_out.explanation


# ---------------------------------------------------------------------------
# Task 5.7 / N8: rung metadata on alternatives / active rung, and
# internal_note never leaking into the counterparty comment.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_active_rung_metadata_in_rationale(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    from app.services.redline.persist import persist_redline

    role_id = uuid.uuid4()
    preferred = _position(uuid.uuid4(), rung=0)
    preferred.zone = "yellow"
    preferred.approver_role_id = role_id
    preferred.give_get = "We hold the cap in exchange for a shorter term."
    preferred.summary = "12-month mutual cap."
    preferred.internal_note = "Do not go below 12 months without GC sign-off."
    rule = _rule([preferred], [])

    role = MagicMock()
    role.key = "general_counsel"
    with patch(
        "app.services.redline.persist.authority_repo.get_approver_role",
        new=AsyncMock(return_value=role),
    ):
        redline, _ = await persist_redline(
            session=mock_session,
            contract_id=contract_id,
            counterparty_id=counterparty_id,
            clause_type="limitation_of_liability",
            flag=flag,
            redline_out=redline_out,
            render_result=render_result,
            stance_mode="balanced",
            preferred_language=None,
            rule=rule,
            preferred_position=preferred,
        )

    active_rung = redline.rationale["active_rung"]
    assert active_rung["zone"] == "yellow"
    assert active_rung["approver_role_key"] == "general_counsel"
    assert active_rung["give_get"] == "We hold the cap in exchange for a shorter term."
    assert active_rung["summary"] == "12-month mutual cap."
    assert active_rung["internal_note"] == "Do not go below 12 months without GC sign-off."


@pytest.mark.asyncio
async def test_alternative_rung_metadata_serialised(
    mock_session, contract_id, counterparty_id, flag, render_result
):
    from app.services.redline.persist import persist_redline

    alt_position_id = uuid.uuid4()
    role_id = uuid.uuid4()
    redline_out = RedlineOut(
        replacement_text="Replacement text.",
        alternatives=[
            AlternativeProposal(
                label="Fallback",
                text="Fallback text.",
                position_id=alt_position_id,
                rung=1,
                zone="green",
                approver_role_id=role_id,
                give_get="Shorter cure period for a lower cap.",
                summary="18-month cap.",
                internal_note="Pre-approved fallback, no escalation needed.",
            )
        ],
        explanation="Explanation.",
        counterparty_comment="Comment.",
    )

    role = MagicMock()
    role.key = "legal_ops"
    with patch(
        "app.services.redline.persist.authority_repo.get_approver_role",
        new=AsyncMock(return_value=role),
    ):
        redline, _ = await persist_redline(
            session=mock_session,
            contract_id=contract_id,
            counterparty_id=counterparty_id,
            clause_type="limitation_of_liability",
            flag=flag,
            redline_out=redline_out,
            render_result=render_result,
            stance_mode="balanced",
            preferred_language=None,
        )

    alt = redline.alternatives[0]
    assert alt["zone"] == "green"
    assert alt["give_get"] == "Shorter cure period for a lower cap."
    assert alt["summary"] == "18-month cap."
    assert alt["internal_note"] == "Pre-approved fallback, no escalation needed."
    assert alt["approver_role_key"] == "legal_ops"


@pytest.mark.asyncio
async def test_internal_note_never_in_counterparty_comment(
    mock_session, contract_id, counterparty_id, flag, render_result
):
    """internal_note must never be substituted into (or otherwise appear
    in) the counterparty-facing comment, whichever source wins it."""
    from app.services.redline.persist import persist_redline

    preferred = _position(uuid.uuid4(), rung=0)
    preferred.internal_note = "SECRET_INTERNAL_MARKER_do_not_send"
    rule = _rule([preferred], [])

    redline_out = RedlineOut(
        replacement_text="Replacement text.",
        alternatives=[
            AlternativeProposal(
                label="A",
                text="A text.",
                position_id=preferred.id,
                rung=0,
                internal_note="ANOTHER_SECRET_MARKER",
            )
        ],
        explanation="Explanation.",
        counterparty_comment="We propose a 12-month mutual cap.",
    )

    redline, _ = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language=None,
        rule=rule,
        preferred_position=preferred,
    )

    assert "SECRET_INTERNAL_MARKER_do_not_send" not in redline.counterparty_comment
    assert "ANOTHER_SECRET_MARKER" not in redline.counterparty_comment


# ---------------------------------------------------------------------------
# Task 5.7 / N9: withheld_rungs surfaced into rationale.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_withheld_rungs_written_into_rationale(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    from app.services.redline.persist import persist_redline

    withheld = [{"rung": 2, "reason": "missing_context", "missing_keys": ["deal_value_band"]}]

    redline, _ = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language=None,
        withheld_rungs=withheld,
    )

    assert redline.rationale["withheld_rungs"] == withheld
    # And it never leaked into the actually-offered alternatives list.
    assert all("missing_context" not in str(a) for a in redline.alternatives)


@pytest.mark.asyncio
async def test_no_withheld_rungs_key_when_empty(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    from app.services.redline.persist import persist_redline

    redline, _ = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language=None,
    )

    assert "withheld_rungs" not in redline.rationale


# ---------------------------------------------------------------------------
# Task 6.1 follow-up / D4: `opening_position` -- the rung this redline
# actually opens at, when it differs from the rung-0 `preferred_position`.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_opening_position_omitted_is_byte_for_byte_unchanged(
    mock_session, contract_id, counterparty_id, flag, render_result
):
    """No `opening_position` argument at all (every call site this task
    didn't touch) must behave exactly as before this parameter existed:
    `position` is the literal "preferred" string even though
    `preferred_position` here is a rung-1 fallback row -- the pre-task
    behaviour hard-coded `ladder.PREFERRED_POSITION` unconditionally,
    never derived from `preferred_position.rung` at all."""
    from app.services.redline.persist import persist_redline

    preferred = _position(uuid.uuid4(), rung=1)
    redline_out = RedlineOut(
        replacement_text="Replacement text.",
        alternatives=[],
        explanation="Explanation.",
        counterparty_comment="Comment.",
    )

    redline, event = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language=None,
        preferred_position=preferred,
    )

    assert redline.position == "preferred"
    assert redline.position_id == preferred.id
    assert redline.rationale["active_rung"]["position_id"] == str(preferred.id)
    assert event.position_offered == "preferred"


@pytest.mark.asyncio
async def test_opening_position_equal_to_preferred_is_unchanged(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    """`opening_position` naming the SAME position as `preferred_position`
    (Balanced/Firm, or Light with no offerable green rung -- D4's
    `selection.opening == selection.preferred`) must produce exactly the
    same redline as not passing it at all."""
    from app.services.redline.persist import persist_redline

    preferred = _position(uuid.uuid4(), rung=0)

    kwargs = {
        "session": mock_session,
        "contract_id": contract_id,
        "counterparty_id": counterparty_id,
        "clause_type": "limitation_of_liability",
        "flag": flag,
        "redline_out": redline_out,
        "render_result": render_result,
        "stance_mode": "balanced",
        "preferred_language": None,
        "preferred_position": preferred,
    }

    redline_without, event_without = await persist_redline(**kwargs)
    redline_with, event_with = await persist_redline(**kwargs, opening_position=preferred)

    assert redline_without.position == redline_with.position == "preferred"
    assert redline_without.position_id == redline_with.position_id == preferred.id
    assert redline_without.rationale["active_rung"] == redline_with.rationale["active_rung"]
    assert event_without.position_offered == event_with.position_offered == "preferred"


@pytest.mark.asyncio
async def test_opening_position_fallback_sets_fallback_label_and_id(
    mock_session, contract_id, counterparty_id, flag, render_result
):
    """D4: a Light-stance redline opening at a fallback green rung must be
    persisted with the fallback's own `position`/`position_id` -- never
    the literal "preferred" string, and never rung 0's id."""
    from app.services.redline.persist import persist_redline

    preferred = _position(uuid.uuid4(), rung=0)
    opening = _position(uuid.uuid4(), rung=2)
    opening.zone = "green"
    opening.summary = "24-month mutual cap."
    opening.give_get = "We hold the longer cap in exchange for a shorter cure period."
    opening.internal_note = "Pre-approved for this fallback rung."

    redline_out = RedlineOut(
        replacement_text="Rung-0 wording.",
        alternatives=[
            AlternativeProposal(
                label="Fallback 2",
                text="Rung-2 wording.",
                position_id=opening.id,
                rung=2,
                zone="green",
            )
        ],
        explanation="Model explanation.",
        counterparty_comment="Model comment.",
    )

    redline, event = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="light",
        preferred_language="Rung-0 playbook language.",
        preferred_position=preferred,
        opening_position=opening,
    )

    assert redline.position == "fallback_2"
    assert redline.position_id == opening.id
    assert redline.position_id != preferred.id

    active_rung = redline.rationale["active_rung"]
    assert active_rung["position_id"] == str(opening.id)
    assert active_rung["rung"] == 2
    assert active_rung["zone"] == "green"
    assert active_rung["summary"] == "24-month mutual cap."
    assert active_rung["give_get"] == (
        "We hold the longer cap in exchange for a shorter cure period."
    )
    assert active_rung["internal_note"] == "Pre-approved for this fallback rung."

    assert event.position_offered == "fallback_2"
    assert event.position_id == opening.id


@pytest.mark.asyncio
async def test_opening_position_explanation_describes_opening_rung(
    mock_session, contract_id, counterparty_id, flag, render_result
):
    """`rationale.explanation` (built by `ladder.deterministic_explanation`
    when a rule matched) must describe the rung actually being opened at,
    not always rung 0 -- a human reading the explanation should be reading
    about the text they are actually shown."""
    from app.services.redline.persist import persist_redline

    preferred = _position(uuid.uuid4(), rung=0)
    preferred.summary = "Rung-0 summary: should NOT appear."
    opening = _position(uuid.uuid4(), rung=1)
    opening.summary = "Rung-1 summary: should appear."
    rule = _rule([preferred, opening], [])

    redline_out = RedlineOut(
        replacement_text="Rung-0 wording.",
        alternatives=[
            AlternativeProposal(
                label="Fallback 1", text="Rung-1 wording.", position_id=opening.id, rung=1
            )
        ],
        explanation="Model explanation (ignored on the rule-matched path).",
        counterparty_comment="Comment.",
    )

    redline, _ = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="light",
        preferred_language=None,
        rule=rule,
        preferred_position=preferred,
        opening_position=opening,
    )

    assert "Rung-1 summary: should appear." in redline.explanation
    assert "Rung-0 summary: should NOT appear." not in redline.explanation


@pytest.mark.asyncio
async def test_opening_position_related_moves_uses_opening_id(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    """`related_moves`'s own `current_position_id` argument must be the
    opening rung's id, not rung 0's. Asserted directly on the call
    `persist_redline` makes to it (rather than indirectly, through its
    exclusion behaviour) since `related_moves` already excludes any
    recommendation matching *either* `current_position_id` or one of the
    rule's own position ids, which would make an end-to-end assertion
    unable to distinguish "used preferred.id" from "used opening.id" for
    any objection shape that fits this rule's ladder."""
    from app.services.redline.persist import persist_redline

    preferred = _position(uuid.uuid4(), rung=0)
    opening = _position(uuid.uuid4(), rung=1)
    rule = _rule([preferred, opening], [])

    with patch("app.services.redline.persist.related_moves", return_value=[]) as mock_related_moves:
        await persist_redline(
            session=mock_session,
            contract_id=contract_id,
            counterparty_id=counterparty_id,
            clause_type="limitation_of_liability",
            flag=flag,
            redline_out=redline_out,
            render_result=render_result,
            stance_mode="light",
            preferred_language=None,
            rule=rule,
            preferred_position=preferred,
            opening_position=opening,
        )

    mock_related_moves.assert_called_once_with(rule, opening.id)


# ---------------------------------------------------------------------------
# Task 6.3 / N15, R7, D8: rationale["residual"].
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_residual_written_to_rationale(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    """A non-empty `residual` dict is stored verbatim under
    `rationale["residual"]`."""
    from app.services.redline.persist import persist_redline

    residual_payload = {
        "liability_cap": {"zone": "yellow", "basis": "full", "checks": {"declared_zone": "yellow"}}
    }
    redline, _ = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language="Liability shall not exceed 2x annual fees.",
        residual=residual_payload,
    )

    assert redline.rationale["residual"] == residual_payload


@pytest.mark.asyncio
async def test_residual_omitted_when_none_or_empty(
    mock_session, contract_id, counterparty_id, flag, redline_out, render_result
):
    """No `residual` kwarg (the default) and an empty dict both leave
    `rationale["residual"]` absent entirely -- same optional-key pattern
    as `red_line`/`input_hash`/`withheld_rungs`."""
    from app.services.redline.persist import persist_redline

    redline, _ = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language="Liability shall not exceed 2x annual fees.",
    )
    assert "residual" not in redline.rationale

    redline2, _ = await persist_redline(
        session=mock_session,
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type="limitation_of_liability",
        flag=flag,
        redline_out=redline_out,
        render_result=render_result,
        stance_mode="balanced",
        preferred_language="Liability shall not exceed 2x annual fees.",
        residual={},
    )
    assert "residual" not in redline2.rationale
