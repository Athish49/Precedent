from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError
from app.core.config import get_settings
from app.db.base import get_session_factory
from app.db.models.review_run import ReviewRun
from app.db.repositories import analysis_repo, exception_repo, redline_repo, review_run_repo
from app.schemas.redline import RedlineDTO
from app.schemas.review import (
    ReviewRunDTO,
    RunReviewAcceptedResponse,
    RunReviewRequest,
    RunReviewResponse,
    WebhookRequest,
)
from app.services.approvals import workflow as approval_workflow
from app.services.contract_analysis import service as contract_analysis_service
from app.workflows import review_runner

router = APIRouter(tags=["review"])


async def _get_session() -> AsyncIterator[AsyncSession]:
    factory = get_session_factory()
    async with factory() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(_get_session)]


async def _compute_approval_state(session: AsyncSession, run: ReviewRun) -> str:
    """Task 8.4 / plan §R3: ``pending`` | ``cleared`` | ``rejected``.

    ``cleared`` needs every non-green flag on *this run's* analysis_run to
    be covered by an approved exception (or already flagged
    ``pre_approved`` by ``contract_analysis/exceptions.py``'s reuse path,
    which never creates a row at all) AND at least one exception row to
    exist -- so a quality-failure run with zero rows (e.g. all-green flags
    but ``interference_detected``) is never vacuously "cleared". Any
    covered-or-not flag whose only exception row reads ``rejected`` (task
    8.3's ``effective_status``) flips the whole run to ``rejected``,
    overriding ``cleared``.

    Scoped to flags from this run's own ``analysis_run_id`` (not whatever
    is "current" on the contract), and to exception rows that either carry
    this run's ``review_run_id`` or point at one of those flags -- a row
    the gate updated in place on a later re-run keeps its original
    ``review_run_id`` (``app/workflows/gate.py``), so matching by flag_id
    too is required to still find it.
    """
    flags = await analysis_repo.get_flags_for_contract(
        session, run.contract_id, run_id=run.analysis_run_id
    )
    non_green = [f for f in flags if f.zone and f.zone != "green"]
    flag_ids = {f.id for f in flags}

    contract_exceptions = await exception_repo.list_exceptions_for_contract(
        session, run.contract_id
    )
    relevant = [
        e for e in contract_exceptions if e.review_run_id == run.id or e.flag_id in flag_ids
    ]
    any_row_seen = bool(relevant)

    all_covered = True
    rejected_seen = False
    for flag in non_green:
        detail = flag.detail if isinstance(flag.detail, dict) else {}
        if detail.get("pre_approved"):
            if detail.get("exception_id"):
                any_row_seen = True
            continue
        rows = [e for e in relevant if e.flag_id == flag.id]
        statuses = {approval_workflow.effective_status(e) for e in rows}
        if "approved" in statuses:
            continue
        all_covered = False
        if "rejected" in statuses:
            rejected_seen = True

    if rejected_seen:
        return "rejected"
    if all_covered and any_row_seen:
        return "cleared"
    return "pending"


async def _attach_exception_status(
    session: AsyncSession, contract_id: uuid.UUID, redlines: list[RedlineDTO]
) -> list[RedlineDTO]:
    """Task 8.4: ``RedlineDTO.exception_status`` -- the linked exception's
    (via ``flag_id``) ``effective_status``, or None. A redline accepted
    before approval keeps its own ``status`` unchanged either way (plan
    §R3: "no automatic revert")."""
    flag_ids = {r.flag_id for r in redlines if r.flag_id is not None}
    if not flag_ids:
        return redlines

    exceptions = await exception_repo.list_exceptions_for_contract(session, contract_id)
    by_flag: dict[uuid.UUID, list] = {}
    for exc in exceptions:
        if exc.flag_id is not None:
            by_flag.setdefault(exc.flag_id, []).append(exc)

    out: list[RedlineDTO] = []
    for r in redlines:
        rows = by_flag.get(r.flag_id) if r.flag_id is not None else None
        if not rows:
            out.append(r)
            continue
        # Most recent decision wins when a flag's dedup_key was reused
        # across more than one row.
        latest = max(rows, key=lambda e: e.created_at)
        status = approval_workflow.effective_status(latest)
        out.append(r.model_copy(update={"exception_status": status}))
    return out


async def _review_run_dto(session: AsyncSession, run: ReviewRun) -> ReviewRunDTO:
    """Task 2.4 / P1-E: report ``effective_status`` (a run stuck 'running'
    past the stale threshold reads as 'failed'), not the raw column.
    Task 8.4: also attaches the derived ``approval_state``."""
    stale_minutes = get_settings().review_run_stale_minutes
    status = review_run_repo.effective_status(run, datetime.now(UTC), stale_minutes)
    approval_state = await _compute_approval_state(session, run)
    dto = ReviewRunDTO.model_validate(run)
    update: dict = {"approval_state": approval_state}
    if status != dto.status:
        update["status"] = status
    return dto.model_copy(update=update)


@router.get("/review/runs", response_model=list[ReviewRunDTO])
async def list_review_runs(session: SessionDep) -> list[ReviewRunDTO]:
    runs = await review_run_repo.list_review_runs(session)
    return [await _review_run_dto(session, r) for r in runs]


@router.post("/review/run", response_model=RunReviewAcceptedResponse, status_code=202)
async def run_review(
    body: RunReviewRequest, background_tasks: BackgroundTasks, session: SessionDep
) -> RunReviewAcceptedResponse:
    """Task 3.11 / P2-E (part 2): create the review_run row synchronously
    (committed) and return 202 immediately; the actual review (S2 + S3 +
    gate) runs in the background, same pattern as ``POST /documents``'s
    ``run_ingest`` (``documents.py``: ``background_tasks.add_task(run_ingest,
    get_session_factory(), …)``). Clients poll ``GET /review/runs/{run_id}``
    for the outcome -- 2.4's stale-run rule already covers a dead worker.
    """
    run = await review_runner.create_running_review_run(session, body.contract_id, "manual")
    background_tasks.add_task(
        review_runner.run_review_background,
        get_session_factory(),
        run.id,
        body.contract_id,
        body.stance_mode,
        "manual",
    )
    return RunReviewAcceptedResponse(run_id=run.id, status=run.status)


@router.get("/review/runs/{run_id}", response_model=RunReviewResponse, status_code=200)
async def get_review_run(run_id: uuid.UUID, session: SessionDep) -> RunReviewResponse:
    run = await review_run_repo.get_review_run(session, run_id)
    if run is None:
        raise AppError(404, "run_not_found", f"Review run {run_id} not found")

    # Task 3.8 / plan §B4: scoped to this review_run (falling back to its
    # analysis_run_id for a redline with no review_run_id of its own --
    # the standalone POST /redlines route has no review_run to stamp).
    # This used to return every run's redlines for the contract.
    db_redlines = await redline_repo.get_redlines_for_review_run(
        session, run.contract_id, run.id, run.analysis_run_id
    )
    analysis = await contract_analysis_service.get_analysis(session, run.contract_id)

    redlines = [RedlineDTO.model_validate(r) for r in db_redlines]
    redlines = await _attach_exception_status(session, run.contract_id, redlines)
    run_dto = await _review_run_dto(session, run)
    gate_reason = run.gate_reason or {}
    if run_dto.status == "failed" and run.status == "running":
        # Stale-only failure (no error was ever recorded, since nothing
        # raised) — report a synthetic reason rather than an empty dict
        # (§0.10 fail-safe: record a reason, don't silently drop it).
        gate_reason = review_run_repo.stale_reason()
    return RunReviewResponse(
        run=run_dto,
        gate_decision=run.gate_decision or "",
        gate_reason=gate_reason,
        redlines=redlines,
        flags_count=len(analysis.flags),
        risk_score=analysis.risk.score if analysis.risk else None,
    )


@router.post("/review/webhook", response_model=RunReviewAcceptedResponse, status_code=202)
async def webhook(
    body: WebhookRequest, background_tasks: BackgroundTasks, session: SessionDep
) -> RunReviewAcceptedResponse:
    """Task 3.11: same 202 + background treatment as ``POST /review/run``,
    with ``trigger='upload_event'``."""
    run = await review_runner.create_running_review_run(session, body.contract_id, "upload_event")
    background_tasks.add_task(
        review_runner.run_review_background,
        get_session_factory(),
        run.id,
        body.contract_id,
        body.stance_mode,
        "upload_event",
    )
    return RunReviewAcceptedResponse(run_id=run.id, status=run.status)
