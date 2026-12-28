"""Repository for ``playbook_exception`` (task 1.3 model; task 4.6 writer;
task 8.3's state-machine support).

Plain CRUD plus the lookups the §R3 state machine
(``app.services.approvals.workflow``) needs: a locked single-row load ahead
of every transition, and the bulk "flip any ``approved`` row whose
``expires_at`` has passed" materialisation that a transition or a list read
triggers. The transitions themselves (role rules, required info, SLA/expiry
derivation) live in ``workflow.py``, not here -- this module stays a thin
data-access layer.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.exception import PlaybookException


async def create_exception(
    session: AsyncSession, exception: PlaybookException
) -> PlaybookException:
    """Persist a new ``PlaybookException`` row and return it after flush."""
    session.add(exception)
    await session.flush()
    return exception


async def get_exception(session: AsyncSession, exception_id: uuid.UUID) -> PlaybookException | None:
    """Return a single exception by primary key, or None if not found."""
    result = await session.execute(
        select(PlaybookException).where(PlaybookException.id == exception_id)
    )
    return result.scalar_one_or_none()


async def get_exception_for_update(
    session: AsyncSession, exception_id: uuid.UUID
) -> PlaybookException | None:
    """Load one row with ``SELECT ... FOR UPDATE``, ahead of a §R3 state
    transition (``app.services.approvals.workflow``). Every transition
    function loads through this, never through the plain ``get_exception``,
    so two concurrent decisions on the same row serialise instead of racing.
    """
    result = await session.execute(
        select(PlaybookException).where(PlaybookException.id == exception_id).with_for_update()
    )
    return result.scalar_one_or_none()


async def get_open_exception_by_dedup_key(
    session: AsyncSession, contract_id: uuid.UUID, dedup_key: str
) -> PlaybookException | None:
    """Find the one row (if any) covering this ``dedup_key`` on this
    contract whose status is ``requested``, ``unassigned`` or ``approved``
    -- the same three statuses ``uq_playbook_exception_contract_dedup_open``
    enforces uniqueness over (migration 029). Used by
    ``app.services.redline.operations._create_exception_for_acceptance``
    (task 3.14; C7 accept side) to update an existing open row (e.g. the
    gate's own) in place, or to detect an already-approved, unexpired row
    that covers the same deviation, instead of racing the unique index with
    a duplicate insert.
    """
    result = await session.execute(
        select(PlaybookException)
        .where(PlaybookException.contract_id == contract_id)
        .where(PlaybookException.dedup_key == dedup_key)
        .where(PlaybookException.status.in_(("requested", "unassigned", "approved")))
    )
    return result.scalar_one_or_none()


async def materialize_expired_exceptions(
    session: AsyncSession, *, now: datetime | None = None
) -> int:
    """Flip every ``approved`` row whose ``expires_at`` has passed to
    ``expired`` (§R3: materialised under lock on the next transition or
    list read -- never on a plain GET). Returns the number of rows flipped.

    A single bulk ``UPDATE`` takes its own row locks in Postgres, so no
    separate ``SELECT ... FOR UPDATE`` is needed ahead of it the way a
    single-row transition needs one.
    """
    now = now or datetime.now(UTC)
    result = await session.execute(
        update(PlaybookException)
        .where(PlaybookException.status == "approved")
        .where(PlaybookException.expires_at.is_not(None))
        .where(PlaybookException.expires_at <= now.date())
        .values(status="expired")
    )
    return result.rowcount or 0


async def list_exceptions_for_contract(
    session: AsyncSession, contract_id: uuid.UUID, *, now: datetime | None = None
) -> list[PlaybookException]:
    """Return all exceptions for a contract, oldest first.

    Materialises any newly-expired ``approved`` row first (§R3), scoped to
    this contract rather than the whole table, so a list read's side effect
    stays proportional to what it is about to return.
    """
    now = now or datetime.now(UTC)
    await session.execute(
        update(PlaybookException)
        .where(PlaybookException.contract_id == contract_id)
        .where(PlaybookException.status == "approved")
        .where(PlaybookException.expires_at.is_not(None))
        .where(PlaybookException.expires_at <= now.date())
        .values(status="expired")
    )
    result = await session.execute(
        select(PlaybookException)
        .where(PlaybookException.contract_id == contract_id)
        .order_by(PlaybookException.created_at)
    )
    return list(result.scalars().all())
