"""Tests for the ``org_profile`` model and repository (task 1.2; plan R4
fix item 1 / U8).

Repo tests use a mocked ``AsyncSession`` (``session.get``/``add``/``flush``)
rather than a real database, per the working agreement (no DB in unit
tests).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.config import Settings
from app.db.models.org_profile import OrgProfile
from app.db.repositories import org_profile_repo


def _settings(own_org_names: list[str]) -> Settings:
    return Settings(
        database_url="postgresql://u:p@localhost/db",
        anthropic_api_key="key",
        own_org_names=own_org_names,
    )


def _session_with_profile(profile: OrgProfile | None) -> AsyncMock:
    session = AsyncMock()
    session.get.return_value = profile
    session.add = MagicMock()
    return session


# ── Model ─────────────────────────────────────────────────────────────────


def test_model_table_shape() -> None:
    table = OrgProfile.__table__
    assert table.name == "org_profile"
    assert set(table.columns.keys()) == {"id", "legal_names", "aliases", "updated_at"}
    check_names = {c.name for c in table.constraints if c.__class__.__name__ == "CheckConstraint"}
    assert "ck_org_profile_single_row" in check_names
    assert table.columns["id"].primary_key is True
    assert table.columns["id"].autoincrement is False


# ── get_profile ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_profile_returns_none_when_absent() -> None:
    session = _session_with_profile(None)
    result = await org_profile_repo.get_profile(session)
    assert result is None
    session.get.assert_awaited_once_with(OrgProfile, 1)


@pytest.mark.asyncio
async def test_get_profile_returns_existing_row() -> None:
    existing = OrgProfile(id=1, legal_names=["Acme Inc"], aliases=["Acme"])
    session = _session_with_profile(existing)
    result = await org_profile_repo.get_profile(session)
    assert result is existing


# ── upsert_profile ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_upsert_profile_inserts_when_absent() -> None:
    session = _session_with_profile(None)
    profile = await org_profile_repo.upsert_profile(session, ["Acme Inc"], ["Acme", "Acme Corp"])
    session.add.assert_called_once()
    added = session.add.call_args.args[0]
    assert added.id == 1
    assert added.legal_names == ["Acme Inc"]
    assert added.aliases == ["Acme", "Acme Corp"]
    assert profile.legal_names == ["Acme Inc"]
    assert profile.aliases == ["Acme", "Acme Corp"]
    session.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_upsert_profile_updates_existing_row_in_place() -> None:
    existing = OrgProfile(id=1, legal_names=["Old Name"], aliases=[])
    session = _session_with_profile(existing)
    result = await org_profile_repo.upsert_profile(session, ["New Name"], ["Alias"])
    session.add.assert_not_called()
    assert result is existing
    assert existing.legal_names == ["New Name"]
    assert existing.aliases == ["Alias"]


# ── effective_own_names ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_effective_own_names_uses_db_row_when_present_and_non_empty() -> None:
    existing = OrgProfile(id=1, legal_names=["Acme Inc"], aliases=["Acme"])
    session = _session_with_profile(existing)
    settings = _settings(["Env Name Should Be Ignored"])
    names = await org_profile_repo.effective_own_names(session, settings)
    assert names == ["Acme Inc", "Acme"]


@pytest.mark.asyncio
async def test_effective_own_names_falls_back_to_env_when_row_absent() -> None:
    session = _session_with_profile(None)
    settings = _settings(["Env Name"])
    names = await org_profile_repo.effective_own_names(session, settings)
    assert names == ["Env Name"]


@pytest.mark.asyncio
async def test_effective_own_names_falls_back_to_env_when_row_empty() -> None:
    existing = OrgProfile(id=1, legal_names=[], aliases=[])
    session = _session_with_profile(existing)
    settings = _settings(["Env Name"])
    names = await org_profile_repo.effective_own_names(session, settings)
    assert names == ["Env Name"]


@pytest.mark.asyncio
async def test_effective_own_names_empty_when_both_sources_empty() -> None:
    session = _session_with_profile(None)
    settings = _settings([])
    names = await org_profile_repo.effective_own_names(session, settings)
    assert names == []
