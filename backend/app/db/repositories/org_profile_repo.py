from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.db.models.org_profile import OrgProfile

_ROW_ID = 1


async def get_profile(session: AsyncSession) -> OrgProfile | None:
    """Return the single ``org_profile`` row, or None if never seeded."""
    return await session.get(OrgProfile, _ROW_ID)


async def upsert_profile(
    session: AsyncSession, legal_names: list[str], aliases: list[str]
) -> OrgProfile:
    """Insert or overwrite the single ``org_profile`` row. Caller commits."""
    profile = await session.get(OrgProfile, _ROW_ID)
    if profile is None:
        profile = OrgProfile(id=_ROW_ID, legal_names=list(legal_names), aliases=list(aliases))
        session.add(profile)
    else:
        profile.legal_names = list(legal_names)
        profile.aliases = list(aliases)
    await session.flush()
    return profile


async def effective_own_names(session: AsyncSession, settings: Settings) -> list[str]:
    """Own-org names to match parties against: the DB row's legal names
    plus aliases when the row exists and is non-empty, else the
    ``OWN_ORG_NAMES`` env fallback (``settings.own_org_names``).
    """
    profile = await get_profile(session)
    if profile is not None:
        names = [*profile.legal_names, *profile.aliases]
        if names:
            return names
    return list(settings.own_org_names)
