"""Tests for app/services/approvals/resolver.py (task 3.13; C7).

Covers the new per-flag entry point ``resolve_for_flag`` (block, non-
negotiable, position, red line, matrix, none-configured cases) and
``dedup_key`` (which a later migration, task 8.2, reproduces in raw SQL —
see the comment above ``_DEDUP_CASES`` for the verbatim SQL each case is
copied from).

``resolve_approver`` (the worst-zone-set entry point moved here unchanged
from ``app/workflows/gate.py``) is already exercised end-to-end by
``tests/unit/test_gate.py``; this file does not re-duplicate that coverage.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.schemas.analysis import FlagDTO
from app.services.approvals.resolver import Approver, dedup_key, resolve_for_flag

_MODULE = "app.services.approvals.resolver"


def _make_flag(
    zone: str | None = "yellow",
    position_id: uuid.UUID | None = None,
    red_line_id: uuid.UUID | None = None,
    matched_rule_id: uuid.UUID | None = None,
    non_negotiable: bool = False,
    clause_type: str = "indemnification",
    rule_key: str | None = None,
) -> FlagDTO:
    return FlagDTO(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=uuid.uuid4(),
        flag_type="deviation",
        severity="medium",
        source="llm",
        char_start=10,
        char_end=20,
        detail={"clause_type": clause_type},
        matched_rule_id=matched_rule_id,
        created_at=datetime.now(UTC),
        rule_key=rule_key,
        zone=zone,
        position_id=position_id,
        red_line_id=red_line_id,
        non_negotiable=non_negotiable,
    )


def _none(*_args, **_kwargs):
    return None


async def _resolve(
    flag: FlagDTO,
    *,
    context: dict | None = None,
    get_rule=None,
    get_rule_position=None,
    get_red_line=None,
    get_approver_role=None,
    get_approver_role_by_key=None,
    escalation_policies: list | None = None,
) -> Approver:
    session = AsyncMock()

    mock_authority_repo = MagicMock()
    mock_authority_repo.list_escalation_policies = AsyncMock(return_value=escalation_policies or [])
    mock_authority_repo.get_approver_role = AsyncMock(side_effect=get_approver_role or _none)
    mock_authority_repo.get_approver_role_by_key = AsyncMock(
        side_effect=get_approver_role_by_key or _none
    )

    mock_playbook_repo = MagicMock()
    mock_playbook_repo.get_rule = AsyncMock(side_effect=get_rule or _none)
    mock_playbook_repo.get_rule_position = AsyncMock(side_effect=get_rule_position or _none)
    mock_playbook_repo.get_red_line = AsyncMock(side_effect=get_red_line or _none)

    with (
        patch(f"{_MODULE}.authority_repo", mock_authority_repo),
        patch(f"{_MODULE}.playbook_repo", mock_playbook_repo),
    ):
        return await resolve_for_flag(session, flag, context or {})


# ---------------------------------------------------------------------------
# resolve_for_flag
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_block_red_line_forces_general_counsel_and_sets_floor():
    red_line_id = uuid.uuid4()
    flag = _make_flag(zone="red", red_line_id=red_line_id)
    red_line = MagicMock(action="block", key="no_unlimited_liability")
    gc_role = MagicMock(id=uuid.uuid4(), key="general_counsel", default_sla_hours=48)

    approver = await _resolve(
        flag,
        get_red_line=lambda _s, rid: red_line if rid == red_line_id else None,
        get_approver_role_by_key=lambda _s, key: gc_role if key == "general_counsel" else None,
    )

    assert approver.role_key == "general_counsel"
    assert approver.role_id == gc_role.id
    assert approver.sla_hours == 48
    assert approver.source == "block_red_line"
    assert approver.floor_role_key == "general_counsel"


@pytest.mark.asyncio
async def test_non_negotiable_forces_general_counsel_and_sets_floor():
    flag = _make_flag(zone="red", non_negotiable=True)
    gc_role = MagicMock(id=uuid.uuid4(), key="general_counsel", default_sla_hours=48)

    approver = await _resolve(
        flag,
        get_approver_role_by_key=lambda _s, key: gc_role if key == "general_counsel" else None,
    )

    assert approver.role_key == "general_counsel"
    assert approver.source == "non_negotiable"
    assert approver.floor_role_key == "general_counsel"


@pytest.mark.asyncio
async def test_position_approver_has_no_floor():
    position_id = uuid.uuid4()
    role_id = uuid.uuid4()
    flag = _make_flag(zone="yellow", position_id=position_id)
    position = MagicMock(approver_role_id=role_id)
    role = MagicMock(id=role_id, key="commercial_counsel", default_sla_hours=24)

    approver = await _resolve(
        flag,
        get_rule_position=lambda _s, pid: position if pid == position_id else None,
        get_approver_role=lambda _s, rid: role if rid == role_id else None,
    )

    assert approver.role_key == "commercial_counsel"
    assert approver.sla_hours == 24
    assert approver.source == "position"
    assert approver.floor_role_key is None


@pytest.mark.asyncio
async def test_red_line_approver_has_no_floor():
    red_line_id = uuid.uuid4()
    role_id = uuid.uuid4()
    flag = _make_flag(zone="yellow", red_line_id=red_line_id)
    red_line = MagicMock(action="escalate", key="late_fee_cap", approver_role_id=role_id)
    role = MagicMock(id=role_id, key="deal_desk", default_sla_hours=12)

    approver = await _resolve(
        flag,
        get_red_line=lambda _s, rid: red_line if rid == red_line_id else None,
        get_approver_role=lambda _s, rid: role if rid == role_id else None,
    )

    assert approver.role_key == "deal_desk"
    assert approver.source == "red_line"
    assert approver.floor_role_key is None


@pytest.mark.asyncio
async def test_escalation_matrix_approver_has_no_floor():
    rule_id = uuid.uuid4()
    playbook_id = uuid.uuid4()
    role_id = uuid.uuid4()
    flag = _make_flag(zone="yellow", matched_rule_id=rule_id, clause_type="payment")
    rule = MagicMock(playbook_id=playbook_id, clause_type="payment")
    policy = MagicMock(
        playbook_id=playbook_id,
        clause_type="payment",
        conditions=None,
        approver_role_id=role_id,
        sla_hours=8,
        required_info={"deal_value": "required"},
        priority=5,
    )
    role = MagicMock(id=role_id, key="deal_desk", default_sla_hours=8)

    approver = await _resolve(
        flag,
        get_rule=lambda _s, rid: rule if rid == rule_id else None,
        escalation_policies=[policy],
        get_approver_role=lambda _s, rid: role if rid == role_id else None,
    )

    assert approver.role_key == "deal_desk"
    assert approver.sla_hours == 8
    assert approver.required_info == {"deal_value": "required"}
    assert approver.source == "escalation_matrix"
    assert approver.floor_role_key is None


@pytest.mark.asyncio
async def test_none_configured_when_nothing_resolves():
    flag = _make_flag(zone="red")

    approver = await _resolve(flag)

    assert approver.role_key is None
    assert approver.role_id is None
    assert approver.source == "none_configured"
    assert approver.floor_role_key is None


# ---------------------------------------------------------------------------
# dedup_key
#
# Each expected string below is copied verbatim from the SQL this task's
# spec gives (task 8.2's migration backfill uses it verbatim):
#
#   COALESCE(rule_key, 'rl:'||red_line_id, 'flag:'||flag_id, 'exc:'||id)
#   || '|' ||
#   COALESCE(clause_key::text, CASE WHEN flag_id IS NULL THEN 'exc:'||id ELSE 'contract' END)
#
# so the Python and SQL forms are provably identical by inspection.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dedup_key_rule_key_present_wins_head():
    exception_id = uuid.uuid4()
    red_line_id = uuid.uuid4()
    flag_id = uuid.uuid4()
    # COALESCE(rule_key, ...) -> rule_key, since it's not null.
    key = dedup_key(
        exception_id=exception_id,
        rule_key="rk.indemnification_cap",
        red_line_id=red_line_id,
        flag_id=flag_id,
        clause_key="clause-7",
    )
    assert key == "rk.indemnification_cap|clause-7"


def test_dedup_key_null_rule_key_falls_back_to_red_line():
    exception_id = uuid.uuid4()
    red_line_id = uuid.uuid4()
    flag_id = uuid.uuid4()
    # rule_key is null -> COALESCE falls through to 'rl:'||red_line_id.
    key = dedup_key(
        exception_id=exception_id,
        rule_key=None,
        red_line_id=red_line_id,
        flag_id=flag_id,
        clause_key="clause-9",
    )
    assert key == f"rl:{red_line_id}|clause-9"


def test_dedup_key_null_rule_key_and_red_line_falls_back_to_flag():
    exception_id = uuid.uuid4()
    flag_id = uuid.uuid4()
    # rule_key AND red_line_id null -> COALESCE falls through to
    # 'flag:'||flag_id.
    key = dedup_key(
        exception_id=exception_id,
        rule_key=None,
        red_line_id=None,
        flag_id=flag_id,
        clause_key="clause-3",
    )
    assert key == f"flag:{flag_id}|clause-3"


def test_dedup_key_null_clause_key_with_a_flag_is_contract_not_none():
    exception_id = uuid.uuid4()
    flag_id = uuid.uuid4()
    # clause_key is null but flag_id is not -> CASE's ELSE branch: 'contract'.
    # Never the string "None" -- an f-string of None is the trap this
    # function exists to avoid.
    key = dedup_key(
        exception_id=exception_id,
        rule_key="rk.foo",
        red_line_id=None,
        flag_id=flag_id,
        clause_key=None,
    )
    assert key == "rk.foo|contract"
    assert "None" not in key


def test_dedup_key_everything_null_falls_back_to_exception_id_both_sides():
    exception_id = uuid.uuid4()
    # rule_key, red_line_id AND flag_id all null -> head is 'exc:'||id.
    # clause_key null and flag_id null -> CASE's THEN branch: 'exc:'||id too.
    key = dedup_key(
        exception_id=exception_id,
        rule_key=None,
        red_line_id=None,
        flag_id=None,
        clause_key=None,
    )
    assert key == f"exc:{exception_id}|exc:{exception_id}"
    assert "None" not in key
    assert key is not None


def test_dedup_key_clause_key_present_is_stringified():
    exception_id = uuid.uuid4()
    flag_id = uuid.uuid4()
    red_line_id = uuid.uuid4()
    # clause_key::text -- a non-string clause_key (e.g. a UUID) must still
    # come out as its string form, not repr().
    clause_key = uuid.uuid4()
    key = dedup_key(
        exception_id=exception_id,
        rule_key=None,
        red_line_id=red_line_id,
        flag_id=flag_id,
        clause_key=clause_key,
    )
    assert key == f"rl:{red_line_id}|{clause_key!s}"
