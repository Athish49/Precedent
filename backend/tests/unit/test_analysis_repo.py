"""Tests for the ``analysis_run`` repository surface (task 4.2).

Uses a lightweight fake ``AsyncSession`` (recording ``add``/``execute``
calls) rather than a real database, consistent with this project's policy
of never touching a live DB in unit tests. Statements are inspected via
their compiled SQL text where the assertion needs to know which columns a
query filtered on.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from app.db.models.analysis import AnalysisRun
from app.db.repositories import analysis_repo


class _FakeScalars:
    def __init__(self, items: list) -> None:
        self._items = items

    def all(self) -> list:
        return self._items


class _FakeResult:
    def __init__(self, items: list) -> None:
        self._items = items

    def scalars(self) -> _FakeScalars:
        return _FakeScalars(self._items)

    def scalar_one_or_none(self):
        return self._items[0] if self._items else None


class _FakeSession:
    def __init__(self, results: list | None = None) -> None:
        self.added: list = []
        self.executed: list = []
        self.flush_count = 0
        self._results = list(results or [])

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        self.flush_count += 1

    async def execute(self, stmt):
        self.executed.append(stmt)
        if self._results:
            return self._results.pop(0)
        return _FakeResult([])


def _compiled(stmt) -> str:
    return str(stmt.compile(compile_kwargs={"literal_binds": True}))


def _uuid_literal(value: uuid.UUID) -> str:
    """The psycopg dialect renders a literal UUID as its bare hex form."""
    return value.hex


@pytest.mark.asyncio
async def test_create_run_adds_running_row_and_flushes() -> None:
    contract_id = uuid.uuid4()
    session = _FakeSession()

    run = await analysis_repo.create_run(
        session,
        contract_id,
        prompt_version="v1",
        model="claude-x",
        weights_version="v2",
        input_hash="abc123",
    )

    assert run.contract_id == contract_id
    assert run.status == "running"
    assert run.is_current is False
    assert run.input_hash == "abc123"
    assert session.added == [run]
    assert session.flush_count == 1


@pytest.mark.asyncio
async def test_complete_run_demotes_other_current_runs_then_marks_current() -> None:
    contract_id = uuid.uuid4()
    run = AnalysisRun(
        id=uuid.uuid4(),
        contract_id=contract_id,
        status="running",
        is_current=False,
        started_at=datetime.now(UTC),
    )
    session = _FakeSession()

    result = await analysis_repo.complete_run(session, run)

    assert result.status == "completed"
    assert result.is_current is True
    assert result.completed_at is not None
    assert session.flush_count == 1
    assert len(session.executed) == 1
    sql = _compiled(session.executed[0])
    assert "UPDATE precedent.analysis_run" in sql
    assert "is_current" in sql
    assert _uuid_literal(contract_id) in sql
    assert _uuid_literal(run.id) in sql


@pytest.mark.asyncio
async def test_fail_run_marks_failed_without_touching_is_current() -> None:
    run = AnalysisRun(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        status="running",
        is_current=False,
        started_at=datetime.now(UTC),
    )
    session = _FakeSession()

    result = await analysis_repo.fail_run(session, run)

    assert result.status == "failed"
    assert result.is_current is False
    assert result.completed_at is not None
    assert session.executed == []  # no UPDATE of other rows, unlike complete_run
    assert session.flush_count == 1


@pytest.mark.asyncio
async def test_get_current_run_filters_by_contract_and_is_current() -> None:
    contract_id = uuid.uuid4()
    current = AnalysisRun(
        id=uuid.uuid4(), contract_id=contract_id, status="completed", is_current=True
    )
    session = _FakeSession(results=[_FakeResult([current])])

    result = await analysis_repo.get_current_run(session, contract_id)

    assert result is current
    sql = _compiled(session.executed[0])
    assert "is_current" in sql
    assert _uuid_literal(contract_id) in sql


@pytest.mark.asyncio
async def test_get_current_run_returns_none_when_no_run_exists() -> None:
    session = _FakeSession(results=[_FakeResult([])])
    result = await analysis_repo.get_current_run(session, uuid.uuid4())
    assert result is None


@pytest.mark.asyncio
async def test_get_current_run_scopes_by_contract_current_version_id() -> None:
    """Task 7.5 / R1 fix item 9 (S2 side): the query joins to ``contract``
    and filters on ``contract.current_version_id`` (or a run with no
    ``contract_version_id`` at all), so a run left ``is_current`` on a
    version the contract has since moved on from is never returned."""
    contract_id = uuid.uuid4()
    session = _FakeSession(results=[_FakeResult([])])

    await analysis_repo.get_current_run(session, contract_id)

    sql = _compiled(session.executed[0])
    assert "JOIN precedent.contract" in sql
    assert "current_version_id" in sql
    assert "is_current" in sql
    assert _uuid_literal(contract_id) in sql


@pytest.mark.asyncio
async def test_list_runs_orders_most_recent_first() -> None:
    contract_id = uuid.uuid4()
    older = AnalysisRun(
        id=uuid.uuid4(),
        contract_id=contract_id,
        status="completed",
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    newer = AnalysisRun(
        id=uuid.uuid4(),
        contract_id=contract_id,
        status="completed",
        started_at=datetime(2026, 2, 1, tzinfo=UTC),
    )
    session = _FakeSession(results=[_FakeResult([newer, older])])

    result = await analysis_repo.list_runs(session, contract_id)

    assert result == [newer, older]
    sql = _compiled(session.executed[0])
    assert "ORDER BY precedent.analysis_run.started_at DESC" in sql


@pytest.mark.asyncio
async def test_get_risk_score_for_run_filters_by_analysis_run_id() -> None:
    run_id = uuid.uuid4()
    session = _FakeSession(results=[_FakeResult([])])
    result = await analysis_repo.get_risk_score_for_run(session, run_id)
    assert result is None
    sql = _compiled(session.executed[0])
    assert "analysis_run_id" in sql
    assert _uuid_literal(run_id) in sql


@pytest.mark.asyncio
async def test_get_flags_for_contract_explicit_run_id_always_filters() -> None:
    contract_id = uuid.uuid4()
    run_id = uuid.uuid4()
    session = _FakeSession(results=[_FakeResult([])])

    await analysis_repo.get_flags_for_contract(session, contract_id, run_id=run_id)

    sql = _compiled(session.executed[0])
    assert "WHERE precedent.flag.contract_id" in sql
    assert f"flag.analysis_run_id = '{_uuid_literal(run_id)}'" in sql
    # No lookup of the current run needed when run_id is given explicitly.
    assert len(session.executed) == 1


@pytest.mark.asyncio
async def test_get_flags_for_contract_defaults_to_current_run_when_one_exists() -> None:
    contract_id = uuid.uuid4()
    current = AnalysisRun(
        id=uuid.uuid4(), contract_id=contract_id, status="completed", is_current=True
    )
    session = _FakeSession(results=[_FakeResult([current]), _FakeResult([])])

    await analysis_repo.get_flags_for_contract(session, contract_id)

    assert len(session.executed) == 2
    flags_sql = _compiled(session.executed[1])
    assert f"flag.analysis_run_id = '{_uuid_literal(current.id)}'" in flags_sql


@pytest.mark.asyncio
async def test_get_flags_for_contract_falls_back_unfiltered_when_no_run_exists_yet() -> None:
    """Backward compatibility (task 4.2's own requirement): a contract whose
    flags predate the run table (or were written before task 4.3 wires
    ``analyze()`` onto it) has no ``analysis_run`` row at all. Old callers
    that never passed ``run_id`` must keep seeing every flag, not zero."""
    contract_id = uuid.uuid4()
    session = _FakeSession(results=[_FakeResult([]), _FakeResult([])])

    await analysis_repo.get_flags_for_contract(session, contract_id)

    assert len(session.executed) == 2
    flags_sql = _compiled(session.executed[1])
    where_clause = flags_sql.split("WHERE", 1)[1]
    assert "analysis_run_id" not in where_clause


@pytest.mark.asyncio
async def test_get_flags_for_contract_combines_run_and_other_filters() -> None:
    contract_id = uuid.uuid4()
    run_id = uuid.uuid4()
    session = _FakeSession(results=[_FakeResult([])])

    await analysis_repo.get_flags_for_contract(
        session, contract_id, run_id=run_id, zone="red", rule_key="indemnification.cap"
    )

    sql = _compiled(session.executed[0])
    where_clause = sql.split("WHERE", 1)[1]
    assert "flag.analysis_run_id" in where_clause
    assert "flag.zone" in where_clause
    assert "flag.rule_key" in where_clause
