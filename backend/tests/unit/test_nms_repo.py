"""Tests for the NMS repository (T-045).

Note on coverage: these tests verify parameter-passing and parsing in the repo
layer.  The counterparty_pattern view's SQL arithmetic (accept_rate, last_closed_text
aggregation) is verified by construction from Data_Model §7 SQL — no Postgres-backed
integration fixture exists in this repo to run the view against a real DB.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from app.db.models.nms import DecisionEvent
from app.db.repositories.nms_repo import (
    CounterpartyPattern,
    counterparty_accepted_rung0,
    create_decision_event,
    get_closed_events_for_contract,
    get_counterparty_pattern,
    get_events_for_contract,
    get_patterns_for_counterparty,
    get_reviewer_pattern,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _event(
    contract_id: uuid.UUID | None = None,
    counterparty_id: uuid.UUID | None = None,
    clause_type: str = "indemnification",
    position_offered: str = "preferred",
    recommended_stance: str = "firm",
    outcome: str | None = "pending",
    final_text: str | None = None,
) -> DecisionEvent:
    return DecisionEvent(
        contract_id=contract_id or uuid.uuid4(),
        counterparty_id=counterparty_id or uuid.uuid4(),
        clause_type=clause_type,
        position_offered=position_offered,
        recommended_stance=recommended_stance,
        outcome=outcome,
        final_text=final_text,
    )


def _mock_session() -> AsyncMock:
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()
    return session


# ---------------------------------------------------------------------------
# create_decision_event
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_decision_event_adds_to_session() -> None:
    session = _mock_session()
    event = _event()
    await create_decision_event(session, event)
    session.add.assert_called_once_with(event)


@pytest.mark.asyncio
async def test_create_decision_event_flushes() -> None:
    session = _mock_session()
    event = _event()
    await create_decision_event(session, event)
    session.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_decision_event_returns_event() -> None:
    session = _mock_session()
    event = _event()
    result = await create_decision_event(session, event)
    assert result is event


@pytest.mark.asyncio
async def test_create_decision_event_with_pending_outcome() -> None:
    """Initial events are created with outcome=pending (T-049 appends resolved events)."""
    session = _mock_session()
    event = _event(outcome="pending")
    result = await create_decision_event(session, event)
    assert result.outcome == "pending"


@pytest.mark.asyncio
async def test_create_decision_event_null_final_text() -> None:
    session = _mock_session()
    event = _event(final_text=None)
    result = await create_decision_event(session, event)
    assert result.final_text is None


# ---------------------------------------------------------------------------
# get_events_for_contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_events_for_contract_returns_list() -> None:
    contract_id = uuid.uuid4()
    event1 = _event(contract_id=contract_id)
    event2 = _event(contract_id=contract_id, clause_type="termination")

    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalars.return_value.all.return_value = [event1, event2]
    session.execute = AsyncMock(return_value=mock_result)

    events = await get_events_for_contract(session, contract_id)
    assert len(events) == 2


@pytest.mark.asyncio
async def test_get_events_for_contract_returns_empty_when_none() -> None:
    contract_id = uuid.uuid4()
    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalars.return_value.all.return_value = []
    session.execute = AsyncMock(return_value=mock_result)

    events = await get_events_for_contract(session, contract_id)
    assert events == []


# ---------------------------------------------------------------------------
# get_counterparty_pattern — view query and result parsing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_counterparty_pattern_returns_none_when_no_history() -> None:
    """No rows in the view GROUP BY → None (no prior decisions)."""
    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.first.return_value = None
    session.execute = AsyncMock(return_value=mock_result)

    result = await get_counterparty_pattern(session, uuid.uuid4(), "indemnification")
    assert result is None


@pytest.mark.asyncio
async def test_get_counterparty_pattern_returns_pattern_when_found() -> None:
    counterparty_id = uuid.uuid4()
    session = AsyncMock()
    mock_row = SimpleNamespace(
        counterparty_id=str(counterparty_id),
        clause_type="indemnification",
        decided_count=4,
        accept_rate=0.75,
        last_closed_text="Mutual indemnification for gross negligence.",
    )
    mock_result = MagicMock()
    mock_result.first.return_value = mock_row
    session.execute = AsyncMock(return_value=mock_result)

    pattern = await get_counterparty_pattern(session, counterparty_id, "indemnification")
    assert pattern is not None
    assert isinstance(pattern, CounterpartyPattern)
    assert pattern.decided_count == 4


@pytest.mark.asyncio
async def test_get_counterparty_pattern_accept_rate_value() -> None:
    counterparty_id = uuid.uuid4()
    session = AsyncMock()
    mock_row = SimpleNamespace(
        counterparty_id=str(counterparty_id),
        clause_type="indemnification",
        decided_count=2,
        accept_rate=0.5,
        last_closed_text=None,
    )
    mock_result = MagicMock()
    mock_result.first.return_value = mock_row
    session.execute = AsyncMock(return_value=mock_result)

    pattern = await get_counterparty_pattern(session, counterparty_id, "indemnification")
    assert pattern.accept_rate == 0.5


@pytest.mark.asyncio
async def test_get_counterparty_pattern_last_closed_text() -> None:
    counterparty_id = uuid.uuid4()
    expected_text = "Vendor indemnifies Client only for direct damages."
    session = AsyncMock()
    mock_row = SimpleNamespace(
        counterparty_id=str(counterparty_id),
        clause_type="indemnification",
        decided_count=3,
        accept_rate=1.0,
        last_closed_text=expected_text,
    )
    mock_result = MagicMock()
    mock_result.first.return_value = mock_row
    session.execute = AsyncMock(return_value=mock_result)

    pattern = await get_counterparty_pattern(session, counterparty_id, "indemnification")
    assert pattern.last_closed_text == expected_text


@pytest.mark.asyncio
async def test_get_counterparty_pattern_null_accept_rate_when_no_closed() -> None:
    """accept_rate=None is valid — means events exist but none were accepted."""
    counterparty_id = uuid.uuid4()
    session = AsyncMock()
    mock_row = SimpleNamespace(
        counterparty_id=str(counterparty_id),
        clause_type="termination",
        decided_count=0,
        accept_rate=None,
        last_closed_text=None,
    )
    mock_result = MagicMock()
    mock_result.first.return_value = mock_row
    session.execute = AsyncMock(return_value=mock_result)

    pattern = await get_counterparty_pattern(session, counterparty_id, "termination")
    assert pattern is not None
    assert pattern.accept_rate is None


@pytest.mark.asyncio
async def test_get_counterparty_pattern_none_counterparty_returns_none_without_query() -> None:
    """Task 4.6 item 6: an unknown counterparty is None (not a zero/nil UUID
    placeholder) — no history can exist for it, and no query is needed."""
    session = AsyncMock()
    session.execute = AsyncMock()

    result = await get_counterparty_pattern(session, None, "indemnification")

    assert result is None
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_counterparty_pattern_queries_view_with_correct_params() -> None:
    """Verify the view is queried with both counterparty_id and clause_type."""
    counterparty_id = uuid.uuid4()
    clause_type = "governing_law"

    captured_params: list[dict] = []
    session = AsyncMock()

    async def _capture_execute(stmt, params=None):
        if params:
            captured_params.append(params)
        mock_result = MagicMock()
        mock_result.first.return_value = None
        return mock_result

    session.execute = _capture_execute

    await get_counterparty_pattern(session, counterparty_id, clause_type)

    assert len(captured_params) == 1
    assert captured_params[0]["clause_type"] == clause_type
    assert str(counterparty_id) in str(captured_params[0]["counterparty_id"])


# ---------------------------------------------------------------------------
# get_patterns_for_counterparty
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_patterns_for_counterparty_returns_all_clause_types() -> None:
    counterparty_id = uuid.uuid4()
    session = AsyncMock()
    rows = [
        SimpleNamespace(
            counterparty_id=str(counterparty_id),
            clause_type="indemnification",
            decided_count=5,
            accept_rate=0.8,
            last_closed_text="Mutual indemnification.",
        ),
        SimpleNamespace(
            counterparty_id=str(counterparty_id),
            clause_type="termination",
            decided_count=1,
            accept_rate=0.2,
            last_closed_text=None,
        ),
    ]
    mock_result = MagicMock()
    mock_result.all.return_value = rows
    session.execute = AsyncMock(return_value=mock_result)

    patterns = await get_patterns_for_counterparty(session, counterparty_id)
    assert len(patterns) == 2
    clause_types = {p.clause_type for p in patterns}
    assert "indemnification" in clause_types
    assert "termination" in clause_types


@pytest.mark.asyncio
async def test_get_patterns_for_counterparty_returns_empty_when_none() -> None:
    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.all.return_value = []
    session.execute = AsyncMock(return_value=mock_result)

    patterns = await get_patterns_for_counterparty(session, uuid.uuid4())
    assert patterns == []


# ---------------------------------------------------------------------------
# get_reviewer_pattern (task 9.4 / P1-F step 2) — same shape as
# get_counterparty_pattern, queries the new reviewer_pattern view instead.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_reviewer_pattern_returns_none_when_no_history() -> None:
    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.first.return_value = None
    session.execute = AsyncMock(return_value=mock_result)

    result = await get_reviewer_pattern(session, uuid.uuid4(), "indemnification")
    assert result is None


@pytest.mark.asyncio
async def test_get_reviewer_pattern_returns_pattern_when_found() -> None:
    counterparty_id = uuid.uuid4()
    session = AsyncMock()
    mock_row = SimpleNamespace(
        counterparty_id=str(counterparty_id),
        clause_type="indemnification",
        decided_count=4,
        accept_rate=0.75,
        last_closed_text="Mutual indemnification for gross negligence.",
    )
    mock_result = MagicMock()
    mock_result.first.return_value = mock_row
    session.execute = AsyncMock(return_value=mock_result)

    pattern = await get_reviewer_pattern(session, counterparty_id, "indemnification")
    assert pattern is not None
    assert isinstance(pattern, CounterpartyPattern)
    assert pattern.decided_count == 4


@pytest.mark.asyncio
async def test_get_reviewer_pattern_none_counterparty_returns_none_without_query() -> None:
    session = AsyncMock()
    session.execute = AsyncMock()

    result = await get_reviewer_pattern(session, None, "indemnification")

    assert result is None
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_reviewer_pattern_queries_reviewer_pattern_view() -> None:
    """The reviewer-side query hits the reviewer_pattern view, not
    counterparty_pattern -- the whole point of the task 9.4 split."""
    counterparty_id = uuid.uuid4()
    captured: dict = {}
    session = AsyncMock()

    async def _capture_execute(stmt, params=None):
        captured["sql"] = str(stmt)
        mock_result = MagicMock()
        mock_result.first.return_value = None
        return mock_result

    session.execute = _capture_execute

    await get_reviewer_pattern(session, counterparty_id, "governing_law")
    assert "reviewer_pattern" in captured["sql"]
    assert "FROM" in captured["sql"] or "from" in captured["sql"].lower()


# ---------------------------------------------------------------------------
# counterparty_accepted_rung0 (task 9.4 / D3)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_counterparty_accepted_rung0_false_when_counterparty_none() -> None:
    session = AsyncMock()
    session.execute = AsyncMock()

    result = await counterparty_accepted_rung0(session, None, "liability_cap")
    assert result is False
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_counterparty_accepted_rung0_false_when_rule_key_none() -> None:
    session = AsyncMock()
    session.execute = AsyncMock()

    result = await counterparty_accepted_rung0(session, uuid.uuid4(), None)
    assert result is False
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_counterparty_accepted_rung0_true_when_row_found() -> None:
    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.first.return_value = (uuid.uuid4(),)
    session.execute = AsyncMock(return_value=mock_result)

    result = await counterparty_accepted_rung0(session, uuid.uuid4(), "liability_cap")
    assert result is True


@pytest.mark.asyncio
async def test_counterparty_accepted_rung0_false_when_no_row_found() -> None:
    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.first.return_value = None
    session.execute = AsyncMock(return_value=mock_result)

    result = await counterparty_accepted_rung0(session, uuid.uuid4(), "liability_cap")
    assert result is False


@pytest.mark.asyncio
async def test_counterparty_accepted_rung0_filters_actor_outcome_and_position() -> None:
    """D3's exact predicate: actor='counterparty', outcome='accepted',
    position_offered='preferred', matched on rule_key and counterparty_id."""
    counterparty_id = uuid.uuid4()
    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.first.return_value = None
    captured = {}

    async def _capture_execute(stmt):
        captured["sql"] = str(stmt)
        return mock_result

    session.execute = _capture_execute

    await counterparty_accepted_rung0(session, counterparty_id, "liability_cap")
    sql = captured["sql"].lower()
    assert "actor" in sql
    assert "outcome" in sql
    assert "position_offered" in sql
    assert "rule_key" in sql
    assert "counterparty_id" in sql


@pytest.mark.asyncio
async def test_counterparty_accepted_rung0_excludes_edited_text_null_safely() -> None:
    """D3 gap fix (advisor-reviewed): a row whose response_detail carries
    our_text_edited=true must be excluded from this check -- otherwise a
    counterparty's clean acceptance of a reviewer-edited rewrite reads
    identically to accepting the rung's own unedited, canonical language.
    The exclusion must be IS DISTINCT FROM (null-safe), never a plain !=,
    so an ordinary row with no such key (the common case) is never
    silently dropped by a NULL comparison."""
    counterparty_id = uuid.uuid4()
    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.first.return_value = None
    captured: dict = {}

    async def _capture_execute(stmt):
        captured["sql"] = str(
            stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        )
        return mock_result

    session.execute = _capture_execute

    await counterparty_accepted_rung0(session, counterparty_id, "liability_cap")
    sql = captured["sql"]
    assert "our_text_edited" in sql
    assert "IS DISTINCT FROM" in sql


# ---------------------------------------------------------------------------
# get_closed_events_for_contract (task 4.2 / plan P2-I)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_closed_events_for_contract_excludes_pending() -> None:
    """The query filters outcome != 'pending' server-side; this test checks
    that the repo issues that filter rather than filtering in Python, by
    asserting the SQL text contains the outcome predicate."""
    contract_id = uuid.uuid4()
    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalars.return_value.all.return_value = []
    captured = {}

    async def _capture_execute(stmt):
        captured["stmt"] = str(stmt)
        return mock_result

    session.execute = _capture_execute

    await get_closed_events_for_contract(session, contract_id)
    assert "outcome" in captured["stmt"]
    assert "order by" in captured["stmt"].lower()


@pytest.mark.asyncio
async def test_get_closed_events_for_contract_returns_events_oldest_first() -> None:
    contract_id = uuid.uuid4()
    event1 = _event(contract_id=contract_id, outcome="accepted")
    event2 = _event(contract_id=contract_id, outcome="rejected")

    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalars.return_value.all.return_value = [event1, event2]
    session.execute = AsyncMock(return_value=mock_result)

    events = await get_closed_events_for_contract(session, contract_id)
    assert events == [event1, event2]


@pytest.mark.asyncio
async def test_get_closed_events_for_contract_returns_empty_when_none() -> None:
    contract_id = uuid.uuid4()
    session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalars.return_value.all.return_value = []
    session.execute = AsyncMock(return_value=mock_result)

    events = await get_closed_events_for_contract(session, contract_id)
    assert events == []
