"""ReviewRun repository — create, query, and complete review run rows."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.review_run import ReviewRun


async def create_review_run(session: AsyncSession, run: ReviewRun) -> ReviewRun:
    """Persist a new ReviewRun row and return it after flush."""
    session.add(run)
    await session.flush()
    return run


async def get_review_run(session: AsyncSession, run_id: uuid.UUID) -> ReviewRun | None:
    """Return a single ReviewRun by primary key, or None if not found."""
    result = await session.execute(
        select(ReviewRun).where(ReviewRun.id == run_id)
    )
    return result.scalar_one_or_none()


async def complete_review_run(
    session: AsyncSession,
    run: ReviewRun,
    gate_decision: str,
    gate_reason: dict,
) -> ReviewRun:
    """Set gate_decision, gate_reason, status='completed', completed_at=now(). Flush."""
    run.gate_decision = gate_decision
    run.gate_reason = gate_reason
    run.status = "completed"
    run.completed_at = datetime.now(tz=UTC)
    await session.flush()
    return run


async def fail_review_run(session: AsyncSession, run: ReviewRun, error: BaseException) -> ReviewRun:
    """Set status='failed', completed_at=now(), and record *error* in
    gate_reason (task 2.4 / P1-E — the only caller is app.workflows.review_runner,
    which catches any exception raised after this run row was created). Flush.
    """
    run.status = "failed"
    run.completed_at = datetime.now(tz=UTC)
    run.gate_reason = {"error_class": type(error).__name__, "error": str(error)[:500]}
    await session.flush()
    return run


async def get_latest_running_run(session: AsyncSession, contract_id: uuid.UUID) -> ReviewRun | None:
    """Return the most recently started still-``running`` run for a contract.

    Task 2.4 / P1-E: when ``run_pipeline`` itself raises before returning a
    ``PipelineResult``, ``review_runner.run_review`` has no run id to re-read
    by primary key, only the contract_id it was called with. The row was
    just committed (review_pipeline now commits right after creating it), so
    it is findable this way.
    """
    result = await session.execute(
        select(ReviewRun)
        .where(ReviewRun.contract_id == contract_id, ReviewRun.status == "running")
        .order_by(ReviewRun.started_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


def effective_status(run: ReviewRun, now: datetime, stale_after_minutes: int) -> str:
    """Task 2.4 / P1-E: a ``running`` run older than *stale_after_minutes* is
    reported as ``failed`` at read time, without writing anything — a worker
    killed on a free host, or a background task that dies when the host
    sleeps, never reaches an ``except`` block to do that itself.
    """
    if run.status == "running" and now - run.started_at > timedelta(minutes=stale_after_minutes):
        return "failed"
    return run.status


def stale_reason() -> dict:
    """The synthetic, non-persisted gate_reason for a run effective_status
    reports as 'failed' only because it is stale (see effective_status)."""
    return {
        "error_class": "stale",
        "error": "review run is still 'running' past the stale threshold",
    }


async def list_review_runs(session: AsyncSession, limit: int = 100) -> list[ReviewRun]:
    """Return all review runs ordered by started_at descending."""
    result = await session.execute(
        select(ReviewRun).order_by(ReviewRun.started_at.desc()).limit(limit)
    )
    return list(result.scalars().all())
