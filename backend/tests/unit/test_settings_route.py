"""Unit tests for GET/PUT /api/settings/own-org (task 1.2; plan R4 fix item
1 / U8), plus the two /health fields task 1.2 adds (``own_org_configured``,
``own_org_not_found_ingests``).

All DB calls are mocked via dependency override or ``unittest.mock.patch``
on the repository functions — no real database.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.api.routes.settings import _get_session
from app.db.models.org_profile import OrgProfile
from app.main import app

client = TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _override_get_session():
    mock_session = AsyncMock()
    mock_session.commit = AsyncMock()

    async def _mock_get_session():
        yield mock_session

    app.dependency_overrides[_get_session] = _mock_get_session
    try:
        yield mock_session
    finally:
        app.dependency_overrides.pop(_get_session, None)


# ── GET /api/settings/own-org ──────────────────────────────────────────────


def test_get_own_org_returns_empty_when_no_row() -> None:
    with patch(
        "app.db.repositories.org_profile_repo.get_profile",
        new=AsyncMock(return_value=None),
    ):
        response = client.get("/api/settings/own-org")
    assert response.status_code == 200
    assert response.json() == {"legal_names": [], "aliases": []}


def test_get_own_org_returns_existing_row() -> None:
    profile = OrgProfile(id=1, legal_names=["Acme Inc"], aliases=["Acme"])
    with patch(
        "app.db.repositories.org_profile_repo.get_profile",
        new=AsyncMock(return_value=profile),
    ):
        response = client.get("/api/settings/own-org")
    assert response.status_code == 200
    assert response.json() == {"legal_names": ["Acme Inc"], "aliases": ["Acme"]}


# ── PUT /api/settings/own-org ──────────────────────────────────────────────


def test_put_own_org_round_trips_through_upsert() -> None:
    saved = OrgProfile(id=1, legal_names=["Acme Inc"], aliases=["Acme"])
    upsert_mock = AsyncMock(return_value=saved)
    with patch("app.db.repositories.org_profile_repo.upsert_profile", new=upsert_mock):
        response = client.put(
            "/api/settings/own-org",
            json={"legal_names": ["Acme Inc"], "aliases": ["Acme"]},
        )
    assert response.status_code == 200
    assert response.json() == {"legal_names": ["Acme Inc"], "aliases": ["Acme"]}
    upsert_mock.assert_awaited_once()
    args = upsert_mock.call_args.args
    assert args[1] == ["Acme Inc"]
    assert args[2] == ["Acme"]


def test_put_own_org_trims_dedupes_and_drops_empty_strings() -> None:
    saved = OrgProfile(id=1, legal_names=["Acme Inc"], aliases=["Acme"])
    upsert_mock = AsyncMock(return_value=saved)
    with patch("app.db.repositories.org_profile_repo.upsert_profile", new=upsert_mock):
        response = client.put(
            "/api/settings/own-org",
            json={
                "legal_names": ["  Acme Inc  ", "Acme Inc", "  ", ""],
                "aliases": ["Acme", "Acme"],
            },
        )
    assert response.status_code == 200
    args = upsert_mock.call_args.args
    assert args[1] == ["Acme Inc"]
    assert args[2] == ["Acme"]


# ── /health: own_org_configured / own_org_not_found_ingests ───────────────
#
# These fields live in app/api/routes/health.py (task 1.2's scope); they are
# exercised here rather than in tests/unit/test_health.py, which this task
# does not own (not listed in its Owns and not a new file).


def _db_session_cm(session: AsyncMock) -> MagicMock:
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=session)
    context.__aexit__ = AsyncMock(return_value=None)
    return context


def test_health_own_org_configured_true_when_names_present() -> None:
    session = AsyncMock()
    with (
        patch(
            "app.db.base.get_session_factory",
            return_value=lambda: _db_session_cm(session),
        ),
        patch(
            "app.db.repositories.org_profile_repo.effective_own_names",
            new=AsyncMock(return_value=["Acme Inc"]),
        ),
    ):
        count_result = MagicMock()
        count_result.scalar_one.return_value = 0
        session.execute.return_value = count_result
        body = client.get("/api/health").json()
    assert body["own_org_configured"] is True
    assert body["own_org_not_found_ingests"] == 0


def test_health_own_org_configured_false_when_no_names() -> None:
    session = AsyncMock()
    with (
        patch(
            "app.db.base.get_session_factory",
            return_value=lambda: _db_session_cm(session),
        ),
        patch(
            "app.db.repositories.org_profile_repo.effective_own_names",
            new=AsyncMock(return_value=[]),
        ),
    ):
        count_result = MagicMock()
        count_result.scalar_one.return_value = 0
        session.execute.return_value = count_result
        body = client.get("/api/health").json()
    assert body["own_org_configured"] is False


def test_health_reports_own_org_not_found_ingest_count() -> None:
    session = AsyncMock()
    with (
        patch(
            "app.db.base.get_session_factory",
            return_value=lambda: _db_session_cm(session),
        ),
        patch(
            "app.db.repositories.org_profile_repo.effective_own_names",
            new=AsyncMock(return_value=["Acme Inc"]),
        ),
    ):
        count_result = MagicMock()
        count_result.scalar_one.return_value = 3
        session.execute.return_value = count_result
        body = client.get("/api/health").json()
    assert body["own_org_not_found_ingests"] == 3
