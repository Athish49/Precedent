from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.analysis import AnalysisRun, Flag, RiskScore
from app.db.models.contract import Contract


async def bulk_create_flags(session: AsyncSession, flags: list[Flag]) -> list[Flag]:
    """Persist a list of Flag rows and return them with server-generated ids/timestamps."""
    for f in flags:
        session.add(f)
    await session.flush()
    return flags


async def create_risk_score(session: AsyncSession, row: RiskScore) -> RiskScore:
    """Persist a RiskScore row and return it after flush."""
    session.add(row)
    await session.flush()
    return row


async def get_flags_for_contract(
    session: AsyncSession,
    contract_id: uuid.UUID,
    *,
    flag_type: str | None = None,
    severity: str | None = None,
    zone: str | None = None,
    rule_key: str | None = None,
    run_id: uuid.UUID | None = None,
) -> list[Flag]:
    """Return flags for a contract, optionally filtered by type, severity,
    zone, rule_key (task 1.14 / P2-K) and run (task 4.2). All filters are
    applied in SQL, not in Python, so this scales with flag count rather
    than analysis size.

    Run scoping (task 4.2): an explicit *run_id* always filters to that run.
    With no *run_id*, this defaults to the contract's current analysis_run
    when one exists. ``analyze()`` is run-scoped as of task 4.3, and
    migration 020 backfilled a synthetic run for every contract that had
    flags before the run table existed, so in normal operation a contract
    with any flags at all now always has a current run to scope by. The
    unfiltered-by-run fallback below only still matters for a contract row
    constructed directly in a test without ever calling ``analyze()``.
    Existing callers that never passed ``run_id`` keep working unchanged
    either way.
    """
    effective_run_id = run_id
    if effective_run_id is None:
        current = await get_current_run(session, contract_id)
        if current is not None:
            effective_run_id = current.id

    stmt = select(Flag).where(Flag.contract_id == contract_id).order_by(Flag.created_at)
    if effective_run_id is not None:
        stmt = stmt.where(Flag.analysis_run_id == effective_run_id)
    if flag_type is not None:
        stmt = stmt.where(Flag.flag_type == flag_type)
    if severity is not None:
        stmt = stmt.where(Flag.severity == severity)
    if zone is not None:
        stmt = stmt.where(Flag.zone == zone)
    if rule_key is not None:
        stmt = stmt.where(Flag.rule_key == rule_key)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_risk_score_for_contract(
    session: AsyncSession, contract_id: uuid.UUID
) -> RiskScore | None:
    """Return the most recent risk score for a contract, or None."""
    result = await session.execute(
        select(RiskScore)
        .where(RiskScore.contract_id == contract_id)
        .order_by(RiskScore.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_risk_score_for_run(session: AsyncSession, run_id: uuid.UUID) -> RiskScore | None:
    """Return the risk score recorded for one analysis_run (task 4.2)."""
    result = await session.execute(
        select(RiskScore)
        .where(RiskScore.analysis_run_id == run_id)
        .order_by(RiskScore.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def delete_flags_for_contract(session: AsyncSession, contract_id: uuid.UUID) -> None:
    """Delete all flags for a contract (used before re-analysis)."""
    await session.execute(delete(Flag).where(Flag.contract_id == contract_id))


async def delete_risk_score_for_contract(session: AsyncSession, contract_id: uuid.UUID) -> None:
    """Delete all risk scores for a contract (used before re-analysis)."""
    await session.execute(delete(RiskScore).where(RiskScore.contract_id == contract_id))


# ---------------------------------------------------------------------------
# analysis_run (task 4.1 schema; task 4.2 repo surface)
# ---------------------------------------------------------------------------


async def create_run(
    session: AsyncSession,
    contract_id: uuid.UUID,
    *,
    contract_version_id: uuid.UUID | None = None,
    review_run_id: uuid.UUID | None = None,
    playbook_version_ids: list | None = None,
    prompt_version: str | None = None,
    model: str | None = None,
    weights_version: str | None = None,
    input_hash: str | None = None,
) -> AnalysisRun:
    """Create a new ``running`` analysis_run row and flush it.

    Does not touch ``is_current`` -- that only flips on ``complete_run``, so
    a run that never completes (crash, exception) never displaces the
    previous current run. Callers are responsible for the advisory lock
    (``service.py``'s interim lock, task 1.12) that keeps at most one
    ``running`` row per contract, matching the partial unique index.
    """
    run = AnalysisRun(
        contract_id=contract_id,
        contract_version_id=contract_version_id,
        review_run_id=review_run_id,
        playbook_version_ids=playbook_version_ids,
        prompt_version=prompt_version,
        model=model,
        weights_version=weights_version,
        status="running",
        input_hash=input_hash,
        is_current=False,
    )
    session.add(run)
    await session.flush()
    return run


async def complete_run(session: AsyncSession, run: AnalysisRun) -> AnalysisRun:
    """Mark *run* ``completed`` and ``is_current``, demoting any other
    current run for the same contract first (the partial unique index on
    ``is_current`` allows only one at a time)."""
    await session.execute(
        update(AnalysisRun)
        .where(AnalysisRun.contract_id == run.contract_id, AnalysisRun.id != run.id)
        .values(is_current=False)
    )
    run.status = "completed"
    run.is_current = True
    run.completed_at = datetime.now(UTC)
    await session.flush()
    return run


async def fail_run(session: AsyncSession, run: AnalysisRun) -> AnalysisRun:
    """Mark *run* ``failed``. Does not touch ``is_current`` -- a failed run
    never becomes current, and the previous current run (if any) survives
    unchanged, per the plan's "failure marks failed and keeps the previous
    current run" requirement."""
    run.status = "failed"
    run.completed_at = datetime.now(UTC)
    await session.flush()
    return run


async def get_current_run(session: AsyncSession, contract_id: uuid.UUID) -> AnalysisRun | None:
    """Return the contract's current analysis_run, or None if it has none
    yet (not yet analysed, or analysed only before task 4.3 wires
    ``analyze()`` onto the run table).

    R1 fix item 9 (S2 side): scoped to ``contract.current_version_id`` so a
    run left ``is_current`` on a version that has since been superseded by
    a promotion (a race ``demote_runs_for_other_versions`` hasn't caught
    yet, or simply hasn't run) is never served back as "the" current
    analysis. A run with no ``contract_version_id`` at all (migration 020's
    backfill, predating this column) still matches -- it was never scoped
    to any version to begin with, so it can't be "the wrong version".
    """
    result = await session.execute(
        select(AnalysisRun)
        .join(Contract, Contract.id == AnalysisRun.contract_id)
        .where(
            AnalysisRun.contract_id == contract_id,
            AnalysisRun.is_current.is_(True),
            or_(
                AnalysisRun.contract_version_id.is_(None),
                AnalysisRun.contract_version_id == Contract.current_version_id,
            ),
        )
    )
    return result.scalar_one_or_none()


async def list_runs(session: AsyncSession, contract_id: uuid.UUID) -> list[AnalysisRun]:
    """Return every analysis_run for a contract, most recent first."""
    result = await session.execute(
        select(AnalysisRun)
        .where(AnalysisRun.contract_id == contract_id)
        .order_by(AnalysisRun.started_at.desc())
    )
    return list(result.scalars().all())


async def demote_runs_for_other_versions(
    session: AsyncSession, contract_id: uuid.UUID, version_id: uuid.UUID
) -> None:
    """Demote ``is_current`` for every analysis_run on another version of
    *contract_id* (plan R1 fix item 2, called by ingest's promotion step).

    With the stale version's run demoted, ``get_current_run`` returns None
    for it, so ``POST /redlines`` refuses to redline a version whose
    clauses no longer match what was analysed. Rows with no
    ``contract_version_id`` at all (migration 020's backfill, for runs that
    predate this column) are treated as "another version" too and demoted.
    """
    await session.execute(
        update(AnalysisRun)
        .where(
            AnalysisRun.contract_id == contract_id,
            AnalysisRun.is_current.is_(True),
            or_(
                AnalysisRun.contract_version_id != version_id,
                AnalysisRun.contract_version_id.is_(None),
            ),
        )
        .values(is_current=False)
    )
    await session.flush()
