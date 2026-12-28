"""Unit tests for ``app.main``'s lifespan (task 7.4).

Only the startup sweep is exercised here -- everything else the lifespan
does (DB init, org_profile seeding) is mocked out so this stays a pure
orchestration check: ``sweep_stale`` (which now also fails stale
``ingest_run`` rows, plan R1 fix item 8) runs once at startup.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.main import lifespan


class _FakeSettings(SimpleNamespace):
    env = "test"
    database_url = "postgresql://dead:dead@127.0.0.1:1/dead"
    own_org_names: list[str] = []


def _fake_session_factory() -> MagicMock:
    session = AsyncMock()

    @asynccontextmanager
    async def _ctx():
        yield session

    factory = MagicMock(side_effect=_ctx)
    return factory


@pytest.mark.asyncio
async def test_lifespan_sweeps_stale_at_startup() -> None:
    fake_sweep = AsyncMock()
    factory = _fake_session_factory()

    with (
        patch("app.main.get_settings", return_value=_FakeSettings()),
        patch("app.main.configure_logging"),
        patch("app.main.init_db"),
        patch("app.main.get_session_factory", return_value=factory),
        patch("app.main.sweep_stale", fake_sweep),
        patch(
            "app.main.org_profile_repo.get_profile",
            AsyncMock(return_value=SimpleNamespace(legal_names=["x"], aliases=[])),
        ),
        patch(
            "app.main.org_profile_repo.effective_own_names",
            AsyncMock(return_value=["x"]),
        ),
    ):
        async with lifespan(MagicMock()):
            pass

    fake_sweep.assert_awaited_once()
