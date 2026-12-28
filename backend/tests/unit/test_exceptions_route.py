"""Tests for the exceptions API routes (task 8.4; plan §R3 "Endpoints").

Driven through ``TestClient`` (matching ``test_review_route.py``'s pattern)
rather than calling the route functions directly: FastAPI's ``Query(...)``
defaults are sentinel objects that only resolve to ``None`` through the
real request-parsing layer, not when a route coroutine is awaited by hand.

All DB access is mocked -- these exercise the route's own filtering/DTO
plumbing, not task 8.3's state machine (already covered by
``test_approval_workflow.py``) or the repo layer (``test_exception_migration.py``
/ ``test_exceptions.py``).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.api.routes import exceptions as exceptions_module
from app.db.models.authority import ApproverRole
from app.db.models.exception import PlaybookException
from app.main import app

_NOW = datetime.now(UTC)

GC = ApproverRole(
    id=uuid.uuid4(),
    key="general_counsel",
    name="GC",
    function="legal",
    level=4,
    default_sla_hours=24,
)
COMMERCIAL_COUNSEL = ApproverRole(
    id=uuid.uuid4(),
    key="commercial_counsel",
    name="CC",
    function="legal",
    level=2,
    default_sla_hours=24,
)
_ROLES = {r.key: r for r in (GC, COMMERCIAL_COUNSEL)}
_ROLES_BY_ID = {r.id: r for r in (GC, COMMERCIAL_COUNSEL)}


def _row(**kwargs) -> PlaybookException:
    defaults = dict(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        review_run_id=None,
        rule_id=None,
        rule_key="rule.x",
        position_id=None,
        flag_id=None,
        clause_key=None,
        rung=None,
        dedup_key=f"rule.x|{uuid.uuid4()}",
        zone="yellow",
        agreed_text=None,
        parameter_values={},
        approver_role_id=None,
        approved_by=None,
        approved_at=None,
        decided_by=None,
        decided_at=None,
        decided_role_key=None,
        decision_note=None,
        floor_role_key=None,
        suspended_at=None,
        suspended_reason=None,
        requested_by=None,
        sla_due_at=None,
        required_info=[],
        rationale="deviation requires approval",
        give_get_obtained=None,
        expires_at=None,
        status="requested",
        created_at=_NOW,
        updated_at=_NOW,
    )
    defaults.update(kwargs)
    return PlaybookException(**defaults)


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


def _mock_session(rows: list[PlaybookException]) -> AsyncMock:
    session = AsyncMock()
    session.execute = AsyncMock(return_value=_FakeResult(rows))
    session.commit = AsyncMock()
    return session


def _override_session(session):
    async def _dep():
        yield session

    return _dep


def _patch_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _by_key(session, key):
        return _ROLES.get(key)

    async def _by_id(session, role_id):
        return _ROLES_BY_ID.get(role_id)

    monkeypatch.setattr(exceptions_module.authority_repo, "get_approver_role_by_key", _by_key)
    monkeypatch.setattr(exceptions_module.authority_repo, "get_approver_role", _by_id)


@pytest.fixture(autouse=True)
def _patched(monkeypatch: pytest.MonkeyPatch):
    _patch_roles(monkeypatch)
    monkeypatch.setattr(
        exceptions_module.exception_repo,
        "materialize_expired_exceptions",
        AsyncMock(return_value=0),
    )
    yield
    app.dependency_overrides.pop(exceptions_module._get_session, None)


def _get(params: dict, rows: list[PlaybookException]) -> list[dict]:
    session = _mock_session(rows)
    app.dependency_overrides[exceptions_module._get_session] = _override_session(session)
    client = TestClient(app, raise_server_exceptions=True)
    resp = client.get("/api/exceptions", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# GET /exceptions -- filters (individually and combined)
# ---------------------------------------------------------------------------


def test_list_exceptions_no_filters_returns_all():
    rows = [_row(), _row(), _row()]
    body = _get({}, rows)
    assert len(body) == 3


def test_list_exceptions_filters_by_status():
    requested = _row(status="requested")
    rejected = _row(status="rejected")
    body = _get({"status": "rejected"}, [requested, rejected])
    assert [r["id"] for r in body] == [str(rejected.id)]


def test_list_exceptions_filters_by_zone():
    yellow = _row(zone="yellow")
    red = _row(zone="red")
    body = _get({"zone": "red"}, [yellow, red])
    assert [r["id"] for r in body] == [str(red.id)]


def test_list_exceptions_filters_by_contract_id():
    cid = uuid.uuid4()
    mine = _row(contract_id=cid)
    other = _row(contract_id=uuid.uuid4())
    body = _get({"contract_id": str(cid)}, [mine, other])
    assert [r["id"] for r in body] == [str(mine.id)]


def test_list_exceptions_filters_by_review_run_id():
    rid = uuid.uuid4()
    mine = _row(review_run_id=rid)
    other = _row(review_run_id=uuid.uuid4())
    body = _get({"review_run_id": str(rid)}, [mine, other])
    assert [r["id"] for r in body] == [str(mine.id)]


def test_list_exceptions_filters_by_role_key():
    cc_row = _row(approver_role_id=COMMERCIAL_COUNSEL.id)
    gc_row = _row(approver_role_id=GC.id)
    body = _get({"role_key": "general_counsel"}, [cc_row, gc_row])
    assert [r["id"] for r in body] == [str(gc_row.id)]
    assert body[0]["role_key"] == "general_counsel"


def test_list_exceptions_unknown_role_key_returns_empty():
    body = _get({"role_key": "nobody"}, [_row(approver_role_id=COMMERCIAL_COUNSEL.id)])
    assert body == []


def test_list_exceptions_filters_by_overdue():
    overdue_row = _row(status="requested", sla_due_at=_NOW - timedelta(hours=1))
    not_due_row = _row(status="requested", sla_due_at=_NOW + timedelta(hours=1))
    body = _get({"overdue": "true"}, [overdue_row, not_due_row])
    assert [r["id"] for r in body] == [str(overdue_row.id)]


def test_list_exceptions_combined_filters():
    cid = uuid.uuid4()
    target = _row(
        contract_id=cid,
        zone="red",
        status="requested",
        approver_role_id=GC.id,
        sla_due_at=_NOW - timedelta(hours=2),
    )
    wrong_zone = _row(
        contract_id=cid,
        zone="yellow",
        status="requested",
        approver_role_id=GC.id,
        sla_due_at=_NOW - timedelta(hours=2),
    )
    wrong_contract = _row(
        contract_id=uuid.uuid4(),
        zone="red",
        status="requested",
        approver_role_id=GC.id,
        sla_due_at=_NOW - timedelta(hours=2),
    )
    body = _get(
        {
            "contract_id": str(cid),
            "zone": "red",
            "status": "requested",
            "role_key": "general_counsel",
            "overdue": "true",
        },
        [target, wrong_zone, wrong_contract],
    )
    assert [r["id"] for r in body] == [str(target.id)]


def test_list_exceptions_sorted_by_sla_due_at():
    """The fake session's execute always returns the same list regardless
    of the ORDER BY clause, so this only checks that an ``order_by`` is
    actually issued -- the real ordering is Postgres's job."""
    session = _mock_session([_row(), _row()])
    app.dependency_overrides[exceptions_module._get_session] = _override_session(session)
    client = TestClient(app, raise_server_exceptions=True)
    resp = client.get("/api/exceptions")
    assert resp.status_code == 200
    stmt = session.execute.call_args.args[0]
    assert "ORDER BY" in str(stmt)
    assert "sla_due_at" in str(stmt)


# ---------------------------------------------------------------------------
# GET /exceptions/{id}
# ---------------------------------------------------------------------------


def test_get_exception_not_found_returns_404(monkeypatch):
    monkeypatch.setattr(
        exceptions_module.exception_repo, "get_exception", AsyncMock(return_value=None)
    )
    session = AsyncMock()
    app.dependency_overrides[exceptions_module._get_session] = _override_session(session)
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get(f"/api/exceptions/{uuid.uuid4()}")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "not_found"


def test_get_exception_returns_dto_without_materialising(monkeypatch):
    row = _row(status="approved", expires_at=(_NOW - timedelta(days=1)).date())
    monkeypatch.setattr(
        exceptions_module.exception_repo, "get_exception", AsyncMock(return_value=row)
    )
    session = AsyncMock()
    app.dependency_overrides[exceptions_module._get_session] = _override_session(session)
    client = TestClient(app, raise_server_exceptions=True)
    resp = client.get(f"/api/exceptions/{row.id}")
    assert resp.status_code == 200
    body = resp.json()
    # Past expiry, but a plain GET must not materialise it (task 8.3's
    # workflow docstring) -- only the display field changes.
    assert body["status"] == "approved"
    assert body["effective_status"] == "expired"


# ---------------------------------------------------------------------------
# Decision endpoints -- rejection advisory, and gate_decision never touched
# ---------------------------------------------------------------------------


def test_reject_endpoint_surfaces_advisory_message(monkeypatch):
    row = _row(status="rejected", decision_note="no")
    monkeypatch.setattr(exceptions_module.workflow, "reject_exception", AsyncMock(return_value=row))
    session = AsyncMock()
    app.dependency_overrides[exceptions_module._get_session] = _override_session(session)
    client = TestClient(app, raise_server_exceptions=True)
    resp = client.post(
        f"/api/exceptions/{row.id}/reject",
        json={
            "decided_by": "alice",
            "acting_role_key": "general_counsel",
            "decision_note": "no",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["effective_status"] == "rejected"
    assert body["advisory_message"] == "approval rejected, redline must be revised"
    session.commit.assert_awaited_once()


def test_approve_endpoint_commits_and_returns_dto(monkeypatch):
    row = _row(status="approved", approver_role_id=GC.id)
    monkeypatch.setattr(
        exceptions_module.workflow, "approve_exception", AsyncMock(return_value=row)
    )
    session = AsyncMock()
    app.dependency_overrides[exceptions_module._get_session] = _override_session(session)
    client = TestClient(app, raise_server_exceptions=True)
    resp = client.post(
        f"/api/exceptions/{row.id}/approve",
        json={"decided_by": "alice", "acting_role_key": "general_counsel"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["effective_status"] == "approved"
    assert body["advisory_message"] is None
    session.commit.assert_awaited_once()


def test_decision_endpoints_never_touch_review_run_or_gate_decision():
    """Regression: this module has no import of ``review_run_repo`` and
    never references ``gate_decision`` -- a decision here must leave the
    run's historical record alone (plan §R3: "gate_decision is never
    modified")."""
    import inspect

    source = inspect.getsource(exceptions_module)
    assert "review_run_repo" not in source
    assert "gate_decision" not in source


def test_withdraw_endpoint(monkeypatch):
    row = _row(status="withdrawn")
    monkeypatch.setattr(
        exceptions_module.workflow, "withdraw_exception", AsyncMock(return_value=row)
    )
    session = AsyncMock()
    app.dependency_overrides[exceptions_module._get_session] = _override_session(session)
    client = TestClient(app, raise_server_exceptions=True)
    resp = client.post(f"/api/exceptions/{row.id}/withdraw", json={"decided_by": "alice"})
    assert resp.status_code == 200
    assert resp.json()["effective_status"] == "withdrawn"
    session.commit.assert_awaited_once()


# ---------------------------------------------------------------------------
# GET /contracts/{id}/exceptions
# ---------------------------------------------------------------------------


def test_list_contract_exceptions_exposes_repo_listing(monkeypatch):
    cid = uuid.uuid4()
    rows = [_row(contract_id=cid), _row(contract_id=cid)]
    monkeypatch.setattr(
        exceptions_module.exception_repo,
        "list_exceptions_for_contract",
        AsyncMock(return_value=rows),
    )
    session = AsyncMock()
    app.dependency_overrides[exceptions_module._get_session] = _override_session(session)
    client = TestClient(app, raise_server_exceptions=True)
    resp = client.get(f"/api/contracts/{cid}/exceptions")
    assert resp.status_code == 200
    assert len(resp.json()) == 2
    session.commit.assert_awaited_once()
