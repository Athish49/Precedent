"""Review-run failure handling (task 2.4; plan §8 "Failed runs", P1-E).

``review_pipeline.run_pipeline`` runs S2/S3 against an already-committed
``review_run`` row with no try/except of its own; ``gate.evaluate_gate``
has none either. Without this module, any exception raised anywhere in
either (an ``LLMError`` mid-S3, a worker killed on a free host, a background
task that dies when the host sleeps) leaves the row stuck at ``running``
forever, since ``review_run_repo.fail_review_run`` had zero other callers.

``create_running_review_run`` creates and commits that row synchronously
(task 3.11 / P2-E part 2), so the route can return its id in a 202 response
before the actual review runs; ``run_review_background`` then resumes it:
on any exception, roll back, re-read the run by id, fail it with the error
recorded, commit, and swallow the exception (there is no request left to
surface it to -- ``GET /review/runs/{id}`` is the only channel left).
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError
from app.db.models.review_run import ReviewRun
from app.db.repositories import contract_repo, review_run_repo
from app.workflows.gate import evaluate_gate
from app.workflows.review_pipeline import run_pipeline

logger = logging.getLogger(__name__)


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

    ``run_pipeline`` itself now takes this row rather than creating its
    own, so this is the only place a ``review_run`` is ever created.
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


async def run_review_background(
    session_factory,
    review_run_id: uuid.UUID,
    contract_id: uuid.UUID,
    stance_mode: str = "balanced",
    trigger: str = "manual",
) -> None:
    """Run the pipeline then the gate against the pre-created *review_run_id*
    row, failing it instead of leaving it stuck at 'running' (task 2.4 /
    P1-E; task 3.11 / P2-E part 2).

    Opens its own session from *session_factory* -- never the caller's --
    same rule ``app/services/document_processing/ingest.run_ingest``
    follows. *review_run_id* is the row ``create_running_review_run``
    already created and committed in the request; this resumes that same
    row so that ``GET /review/runs/{id}`` on the id the client was given in
    its 202 response eventually reflects the real outcome.

    On any exception: roll back, re-read the run by id, mark it 'failed'
    with the error recorded, and commit. There is no request left to
    surface the error to here, so it is logged and swallowed --
    ``GET /review/runs/{id}`` is the only channel left, and 2.4's stale-run
    rule already covers a worker that dies before even reaching this
    function (e.g. the process is killed before the task runs at all).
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
            pipeline = await run_pipeline(session, run, contract_id, stance_mode)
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
