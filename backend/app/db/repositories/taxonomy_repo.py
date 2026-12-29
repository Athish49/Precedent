"""Repository for the clause taxonomy and context lookup tables (task 1.1):
``agreement_type``, ``clause_family``, ``clause_issue`` and
``context_dimension``.

``agreement_type`` and ``clause_family`` are application reference data
inserted by migration 010, not by the seed loader
(``playbook_implementation.md`` section 3.0 rule 5).
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.taxonomy import AgreementType, ClauseFamily, ClauseIssue, ContextDimension

# ---------------------------------------------------------------------------
# AgreementType
# ---------------------------------------------------------------------------


async def get_agreement_type(session: AsyncSession, key: str) -> AgreementType | None:
    result = await session.execute(select(AgreementType).where(AgreementType.key == key))
    return result.scalar_one_or_none()


async def list_agreement_types(session: AsyncSession) -> list[AgreementType]:
    result = await session.execute(select(AgreementType))
    return list(result.scalars().all())



# ---------------------------------------------------------------------------
# ClauseFamily
# ---------------------------------------------------------------------------


async def get_clause_family(session: AsyncSession, key: str) -> ClauseFamily | None:
    result = await session.execute(select(ClauseFamily).where(ClauseFamily.key == key))
    return result.scalar_one_or_none()


async def list_clause_families(session: AsyncSession) -> list[ClauseFamily]:
    result = await session.execute(select(ClauseFamily).order_by(ClauseFamily.sort_order.asc()))
    return list(result.scalars().all())



# ---------------------------------------------------------------------------
# ClauseIssue
# ---------------------------------------------------------------------------


async def create_clause_issue(
    session: AsyncSession,
    family_key: str,
    key: str,
    name: str,
    description: str,
    **kwargs: object,
) -> ClauseIssue:
    """kwargs: detection_hints."""
    issue = ClauseIssue(
        family_key=family_key, key=key, name=name, description=description, **kwargs
    )
    session.add(issue)
    await session.flush()
    return issue


async def get_clause_issue(session: AsyncSession, issue_id: uuid.UUID) -> ClauseIssue | None:
    result = await session.execute(select(ClauseIssue).where(ClauseIssue.id == issue_id))
    return result.scalar_one_or_none()


async def get_clause_issue_by_key(
    session: AsyncSession, family_key: str, key: str
) -> ClauseIssue | None:
    result = await session.execute(
        select(ClauseIssue).where(
            ClauseIssue.family_key == family_key, ClauseIssue.key == key
        )
    )
    return result.scalar_one_or_none()


async def list_clause_issues(
    session: AsyncSession, family_key: str | None = None
) -> list[ClauseIssue]:
    """Return all clause issues, or only those for *family_key* when given."""
    stmt = select(ClauseIssue)
    if family_key is not None:
        stmt = stmt.where(ClauseIssue.family_key == family_key)
    result = await session.execute(stmt)
    return list(result.scalars().all())



# ---------------------------------------------------------------------------
# ContextDimension
# ---------------------------------------------------------------------------


async def create_context_dimension(
    session: AsyncSession,
    key: str,
    name: str,
    value_type: str,
    source: str,
    **kwargs: object,
) -> ContextDimension:
    """kwargs: values."""
    dimension = ContextDimension(
        key=key, name=name, value_type=value_type, source=source, **kwargs
    )
    session.add(dimension)
    await session.flush()
    return dimension


async def get_context_dimension(session: AsyncSession, key: str) -> ContextDimension | None:
    result = await session.execute(select(ContextDimension).where(ContextDimension.key == key))
    return result.scalar_one_or_none()


async def list_context_dimensions(session: AsyncSession) -> list[ContextDimension]:
    result = await session.execute(select(ContextDimension))
    return list(result.scalars().all())


async def update_context_dimension(
    session: AsyncSession, key: str, **kwargs: object
) -> ContextDimension | None:
    dimension = await get_context_dimension(session, key)
    if dimension is None:
        return None
    for field, value in kwargs.items():
        setattr(dimension, field, value)
    await session.flush()
    return dimension
