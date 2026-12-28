"""Review-run failure handling (task 2.4; plan §8 "Failed runs", P1-E).

``review_pipeline.run_pipeline`` creates and commits the ``review_run`` row
up front, then runs S2/S3 with no try/except of its own; ``gate.evaluate_gate``
has none either. Without this wrapper, any exception raised anywhere in
either (an ``LLMError`` mid-S3, a worker killed on a free host, a background
task that dies when the host sleeps) leaves the row stuck at ``running``
forever, since ``review_run_repo.fail_review_run`` had zero callers. This is
the one caller: on any exception, roll back, re-read the run, fail it with
the error recorded, commit, and re-raise so the route still surfaces it.
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError
from app.db.models.review_run import ReviewRun
from app.db.repositories import analysis_repo, contract_repo, review_run_repo
from app.schemas.redline import RedlineDTO
from app.services.contract_analysis import service as contract_analysis_service
from app.services.redline import generate
from app.workflows.gate import GateResult, evaluate_gate
from app.workflows.review_pipeline import PipelineResult, run_pipeline

logger = logging.getLogger(__name__)


async def run_review(
    session: AsyncSession,
    contract_id: uuid.UUID,
    stance_mode: str = "balanced",
    trigger: str = "manual",
) -> GateResult:
    """Run the pipeline then the gate; fail the review_run row on any
    exception instead of leaving it stuck at 'running' (P1-E)."""
    review_run_id: uuid.UUID | None = None
    try:
        pipeline = await run_pipeline(session, contract_id, stance_mode, trigger)
        review_run_id = pipeline.review_run_id
        return await evaluate_gate(session, pipeline, trigger=trigger)
    except Exception as exc:
        # Capture the id (if evaluate_gate's own read of the run succeeded
        # before it raised) before rollback expires every ORM object.
        try:
            await session.rollback()
            run = None
            if review_run_id is not None:
                run = await review_run_repo.get_review_run(session, review_run_id)
            else:
                # run_pipeline raised before returning a PipelineResult (e.g.
                # before the contract was even found), so the only handle we
                # have left is contract_id. The row — if one was committed —
                # is findable this way since review_pipeline now commits it
                # immediately after creation.
                run = await review_run_repo.get_latest_running_run(session, contract_id)
            if run is not None and run.status == "running":
                # Never downgrade a run the gate already finished (e.g. an
                # exception raised after evaluate_gate's own internal commit).
                await review_run_repo.fail_review_run(session, run, error=exc)
                await session.commit()
            elif run is None:
                logger.warning(
                    "contract %s: review failed before any review_run row existed: %s",
                    contract_id,
                    exc,
                )
        except Exception:
            # Failure-handling itself must never mask the original exception
            # (e.g. the connection died, so rollback/commit raise too).
            logger.exception(
                "contract %s: failed to record review_run failure for %r", contract_id, exc
            )
        raise


# ---------------------------------------------------------------------------
# Task 3.11 / P2-E (part 2): POST /review/run and POST /review/webhook return
# 202 immediately and run the actual review in the background.
# ---------------------------------------------------------------------------


async def create_running_review_run(
    session: AsyncSession, contract_id: uuid.UUID, trigger: str
) -> ReviewRun:
    """Create and commit a ``running`` review_run row synchronously, inside
    the request's own session, so ``app/api/routes/review.py`` can return
    its id in a 202 response before the actual review runs.

    Mirrors the row-creation half of ``review_pipeline.run_pipeline``
    (``contract_repo.get_contract`` + ``create_review_run`` + commit) --
    duplicated here rather than extracted into a shared helper because
    ``run_pipeline`` is owned by an earlier task and is outside this task's
    file list, so it is not touched by 3.11.
    """
    contract = await contract_repo.get_contract(session, contract_id)
    if contract is None:
        raise AppError(404, "contract_not_found", f"Contract {contract_id} not found")

    review_run = await review_run_repo.create_review_run(
        session,
        ReviewRun(
            contract_id=contract_id,
            trigger=trigger,
            status="running",
            contract_version_id=contract.current_version_id,
        ),
    )
    await session.commit()
    return review_run


async def _run_pipeline_for_existing_run(
    session: AsyncSession,
    review_run: ReviewRun,
    contract_id: uuid.UUID,
    stance_mode: str,
) -> PipelineResult:
    """The rest of ``review_pipeline.run_pipeline``'s body (everything after
    its own row creation), run against a *review_run* row that
    ``create_running_review_run`` already created and committed, instead of
    creating a second row of its own.

    Duplicated from ``run_pipeline`` for the same file-ownership reason as
    ``create_running_review_run`` above -- keep this in sync with
    ``run_pipeline`` if that function's body changes (flagged in task 3.11's
    report as a follow-up: a shared ``review_run_id`` parameter on
    ``run_pipeline`` itself, mirroring ``run_ingest(..., run_id=None)``,
    would remove this duplication, but that function is out of this task's
    Owns list).
    """
    contract = await contract_repo.get_contract(session, contract_id)
    if contract is None:
        raise AppError(404, "contract_not_found", f"Contract {contract_id} not found")

    analysis = await contract_analysis_service.analyze(
        session, contract_id, review_run_id=review_run.id
    )

    analysis_run = await analysis_repo.get_current_run(session, contract_id)
    analysis_run_id = None
    if analysis_run is not None:
        analysis_run_id = analysis_run.id
        analysis_run.review_run_id = review_run.id
        review_run.analysis_run_id = analysis_run.id

    result = await generate.generate_for_flags(
        session,
        contract,
        analysis.flags,
        stance_mode,
        analysis_run_id,
        review_run_id=review_run.id,
        playbook_version_ids=(
            analysis_run.playbook_version_ids if analysis_run is not None else None
        ),
    )

    await session.commit()

    return PipelineResult(
        contract_id=contract_id,
        analysis=analysis,
        redlines=[RedlineDTO.model_validate(r) for r in result.redlines],
        stance_mode=stance_mode,
        review_run_id=review_run.id,
        pinned_version_ids=result.pinned_version_ids,
        context_notices=result.context_notices,
        skipped=result.skipped,
        failed=result.failed,
        assumptions=result.assumptions,
    )


async def run_review_background(
    session_factory,
    review_run_id: uuid.UUID,
    contract_id: uuid.UUID,
    stance_mode: str = "balanced",
    trigger: str = "manual",
) -> None:
    """Background counterpart to ``run_review`` (task 3.11 / P2-E part 2).

    Opens its own session from *session_factory* -- never the caller's --
    same rule ``app/services/document_processing/ingest.run_ingest``
    follows. *review_run_id* is the row ``create_running_review_run``
    already created and committed in the request; this resumes that same
    row (rather than starting a new one, the way ``run_review`` does) so
    that ``GET /review/runs/{id}`` on the id the client was given in its
    202 response eventually reflects the real outcome.

    Reuses 2.4's failure-wrapper behaviour: on any exception, roll back,
    re-read the run by id, mark it 'failed' with the error recorded, and
    commit. Unlike ``run_review`` (called synchronously from a request,
    where re-raising lets FastAPI surface the error to the caller), there
    is no request left to surface it to here, so the exception is logged
    and swallowed -- ``GET /review/runs/{id}`` is the only channel left,
    and 2.4's stale-run rule already covers a worker that dies before even
    reaching this function (e.g. the process is killed before the task
    runs at all).
    """
    async with session_factory() as session:
        try:
            run = await review_run_repo.get_review_run(session, review_run_id)
            if run is None:
                logger.error(
                    "review run %s (contract %s): row not found for background run",
                    review_run_id,
                    contract_id,
                )
                return
            pipeline = await _run_pipeline_for_existing_run(session, run, contract_id, stance_mode)
            await evaluate_gate(session, pipeline, trigger=trigger)
        except Exception as exc:
            logger.exception(
                "review run %s (contract %s): background review failed",
                review_run_id,
                contract_id,
            )
            try:
                await session.rollback()
                run = await review_run_repo.get_review_run(session, review_run_id)
                if run is not None and run.status == "running":
                    await review_run_repo.fail_review_run(session, run, error=exc)
                    await session.commit()
            except Exception:
                # Failure-handling itself must never raise out of a
                # background task (nothing would catch it) -- log and
                # move on.
                logger.exception(
                    "review run %s (contract %s): failed to record background failure for %r",
                    review_run_id,
                    contract_id,
                    exc,
                )
