from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import get_session_factory
from app.db.repositories import org_profile_repo

router = APIRouter(tags=["settings"])


async def _get_session() -> AsyncIterator[AsyncSession]:
    factory = get_session_factory()
    async with factory() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(_get_session)]


class OwnOrgSettings(BaseModel):
    """Request/response body for the own-org identity (plan R4 item 1 / U8)."""

    legal_names: list[str] = []
    aliases: list[str] = []

    @field_validator("legal_names", "aliases")
    @classmethod
    def _trim_dedupe(cls, value: list[str]) -> list[str]:
        """Trim whitespace, drop empty strings, dedupe while keeping order."""
        cleaned: list[str] = []
        for raw in value:
            trimmed = raw.strip()
            if trimmed and trimmed not in cleaned:
                cleaned.append(trimmed)
        return cleaned


@router.get("/settings/own-org", response_model=OwnOrgSettings)
async def get_own_org(session: SessionDep) -> OwnOrgSettings:
    profile = await org_profile_repo.get_profile(session)
    if profile is None:
        return OwnOrgSettings(legal_names=[], aliases=[])
    return OwnOrgSettings(legal_names=list(profile.legal_names), aliases=list(profile.aliases))


@router.put("/settings/own-org", response_model=OwnOrgSettings)
async def put_own_org(body: OwnOrgSettings, session: SessionDep) -> OwnOrgSettings:
    profile = await org_profile_repo.upsert_profile(session, body.legal_names, body.aliases)
    await session.commit()
    return OwnOrgSettings(legal_names=list(profile.legal_names), aliases=list(profile.aliases))
