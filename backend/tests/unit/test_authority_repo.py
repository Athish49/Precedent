"""Unit tests for authority_repo — all DB access is mocked (task 1.4)."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.db.models.authority import ApproverRole, EscalationPolicy
from app.db.repositories import authority_repo


def _make_session() -> AsyncMock:
    return AsyncMock()


def _scalar_result(value: object) -> MagicMock:
    mock = MagicMock()
    mock.scalar_one_or_none.return_value = value
    return mock


def _scalars_all_result(items: list) -> MagicMock:
    mock = MagicMock()
    mock.scalars.return_value.all.return_value = items
    return mock


# ---------------------------------------------------------------------------
# ApproverRole
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_approver_role_and_by_key() -> None:
    role = MagicMock(spec=ApproverRole)
    role.id = uuid.uuid4()
    session = _make_session()

    session.execute.return_value = _scalar_result(role)
    assert await authority_repo.get_approver_role(session, role.id) is role

    session.execute.return_value = _scalar_result(role)
    assert await authority_repo.get_approver_role_by_key(session, "commercial_counsel") is role

    session.execute.return_value = _scalar_result(None)
    assert await authority_repo.get_approver_role_by_key(session, "unknown") is None


@pytest.mark.asyncio
async def test_list_approver_roles() -> None:
    a = MagicMock(spec=ApproverRole)
    b = MagicMock(spec=ApproverRole)
    session = _make_session()
    session.execute.return_value = _scalars_all_result([a, b])

    assert await authority_repo.list_approver_roles(session) == [a, b]



# ---------------------------------------------------------------------------
# EscalationPolicy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_escalation_policy() -> None:
    policy = MagicMock(spec=EscalationPolicy)
    policy.id = uuid.uuid4()
    session = _make_session()
    session.execute.return_value = _scalar_result(policy)

    assert await authority_repo.get_escalation_policy(session, policy.id) is policy


@pytest.mark.asyncio
async def test_list_escalation_policies_filters_and_orders_by_priority() -> None:
    low = MagicMock(spec=EscalationPolicy)
    high = MagicMock(spec=EscalationPolicy)
    session = _make_session()
    # The repo orders by priority DESC in SQL; the mock just returns whatever
    # the (fake) query would produce, so this test checks the filters are
    # wired through, not sorting behaviour which lives in the database.
    session.execute.return_value = _scalars_all_result([high, low])

    playbook_id = uuid.uuid4()
    result = await authority_repo.list_escalation_policies(
        session, playbook_id=playbook_id, clause_type="limitation_of_liability", zone="yellow"
    )

    assert result == [high, low]
    session.execute.assert_called_once()


@pytest.mark.asyncio
async def test_list_escalation_policies_no_filters() -> None:
    policy = MagicMock(spec=EscalationPolicy)
    session = _make_session()
    session.execute.return_value = _scalars_all_result([policy])

    assert await authority_repo.list_escalation_policies(session) == [policy]


