"""Shared FastAPI dependencies for the API routes.

Every route module imports ``SessionDep`` from here for its own session
parameter. A couple (``documents.py``, ``playbooks.py``) also import
``_get_session`` directly for a ``Depends(_get_session)`` of their own.
Tests override the session by patching ``app.api.deps._get_session`` --
the one function object every ``SessionDep`` resolves to, regardless of
which route module is under test.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import get_session_factory


async def _get_session() -> AsyncIterator[AsyncSession]:
    factory = get_session_factory()
    async with factory() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(_get_session)]
