from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError
from app.db.models.review_run import ReviewRun
from app.db.repositories import analysis_repo, contract_repo, review_run_repo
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
    contract_id: uuid.UUID,
    stance_mode: str = "balanced",
    trigger: str = "manual",
) -> PipelineResult:
    contract = await contract_repo.get_contract(session, contract_id)
    if contract is None:
        raise AppError(404, "contract_not_found", f"Contract {contract_id} not found")

    # Task 4.4: create the review_run FIRST, before analysis or redline
    # persistence, so both can be linked to it by id as they run (rather
    # than app/workflows/gate.py creating the row only after everything else
    # is already done, which is what made review_run_id/analysis_run_id
    # unavailable to analysis and redline persistence before this task).
    review_run = await review_run_repo.create_review_run(
        session,
        ReviewRun(
            contract_id=contract_id,
            trigger=trigger,
            status="running",
            contract_version_id=contract.current_version_id,
        ),
    )
    # Task 2.4 / P1-E: commit the running row immediately so a crash
    # anywhere below (no try/except in this function) still leaves a
    # row app/workflows/review_runner.py can find and fail, instead of
    # a run that never made it to the database at all.
    await session.commit()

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
        # Task 5.10 / P2-A part 2 step 5: this is the full autonomous
        # pipeline, not the standalone manual `POST /api/redlines/{id}`
        # route (`app/api/routes/redlines.py`, which calls
        # `generate_for_flags` with `strict_render`'s default False) -- a
        # change that falls outside its allowed region here is a flag this
        # pipeline should never silently ship, so it raises and is caught
        # per-flag inside `generate_for_flags` (recorded in `result.failed`
        # below) rather than persisted with a mere `interference_detected`
        # flag.
        strict_render=True,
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
