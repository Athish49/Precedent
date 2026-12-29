from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError
from app.db.models.review_run import ReviewRun
from app.db.repositories import analysis_repo, contract_repo
from app.schemas.analysis import AnalysisResult
from app.schemas.playbook import ContextNotice
from app.schemas.redline import RedlineDTO
from app.services.contract_analysis import service as contract_analysis_service
from app.services.redline import generate


@dataclass
class PipelineResult:
    contract_id: uuid.UUID
    analysis: AnalysisResult
    redlines: list[RedlineDTO]
    stance_mode: str
    # Task 4.4: the review_run created at the start of this pipeline run
    # (before analysis or redline persistence), so app/workflows/gate.py
    # finishes the same row with its decision instead of creating a new one.
    review_run_id: uuid.UUID
    # New (task 4.5; playbook_plan.md section 5.3 item 6): the playbook
    # versions this review ran against, for app/workflows/gate.py to record
    # on the review_run row (ReviewRun.playbook_version_ids, migration 012).
    # Defaulted so existing callers that construct a PipelineResult without
    # it (tests outside this task's scope) keep working.
    pinned_version_ids: list[uuid.UUID] = field(default_factory=list)
    # Task 2.1 / C9: rules kept despite missing deal context, surfaced here
    # until AnalysisResult has its own needs_review/assumptions field (task
    # 2.7, not yet landed) to carry this as a reason for human review.
    context_notices: list[ContextNotice] = field(default_factory=list)
    # generate_for_flags' own bookkeeping, surfaced here unchanged.
    skipped: list[dict] = field(default_factory=list)
    failed: list[dict] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)


async def run_pipeline(
    session: AsyncSession,
    review_run: ReviewRun,
    contract_id: uuid.UUID,
    stance_mode: str = "balanced",
) -> PipelineResult:
    """Run S2 analysis + S3 redline generation against an existing,
    already-committed *review_run* row.

    *review_run* is created and committed by
    ``app.workflows.review_runner.create_running_review_run`` before this
    is ever called (task 2.4 / P1-E: committing the running row up front,
    before analysis or redline persistence, means a crash anywhere in
    this function -- no try/except of its own -- still leaves a row
    ``review_runner.run_review_background`` can find and fail, instead of
    a run that never made it to the database at all).
    """
    contract = await contract_repo.get_contract(session, contract_id)
    if contract is None:
        raise AppError(404, "contract_not_found", f"Contract {contract_id} not found")

    # S2 — analyze commits internally. review_run_id (task 1.6 / U10) so
    # flag.review_run_id is written end-to-end.
    analysis = await contract_analysis_service.analyze(
        session, contract_id, review_run_id=review_run.id
    )

    # Task 4.4: link the analysis_run this call just created or reused back
    # to the review_run created above, so the two are mutually traceable
    # (review_run -> analysis_run via this write; analysis_run -> review_run
    # via the column migration 020 added on `analysis_run`).
    analysis_run = await analysis_repo.get_current_run(session, contract_id)
    analysis_run_id = None
    if analysis_run is not None:
        analysis_run_id = analysis_run.id
        analysis_run.review_run_id = review_run.id
        review_run.analysis_run_id = analysis_run.id

    # S3 — redline each queued flag via the consolidated per-flag body,
    # shared with app/api/routes/redlines.py's generate handler.
    # generate_for_flags resolves the playbook rules (S6) and loads the
    # contract's clauses itself.
    result = await generate.generate_for_flags(
        session,
        contract,
        analysis.flags,
        stance_mode,
        analysis_run_id,
        review_run_id=review_run.id,
        # C6: pin to the exact versions S2 just resolved against, not
        # whatever is currently published, so a publish racing this
        # pipeline can't change which rule/ladder a flag redlines against.
        playbook_version_ids=(
            analysis_run.playbook_version_ids if analysis_run is not None else None
        ),
        # Same default `generate_for_flags` itself uses -- see its own
        # `strict_render` docstring for what turning this on would change.
        strict_render=False,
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
