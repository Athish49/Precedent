"""S3 API — redline generation and management endpoints (T-051)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError
from app.db.base import get_session_factory
from app.db.models.analysis import Flag
from app.db.repositories import (
    analysis_repo,
    clause_repo,
    contract_repo,
    redline_repo,
)
from app.schemas.analysis import FlagDTO
from app.schemas.redline import (
    DecisionRequest,
    GenerateRedlinesRequest,
    GenerateRedlinesResponse,
    JumpToRungRequest,
    RedlineDTO,
    RefineRequest,
    ToggleFallbackRequest,
)
from app.services.redline import generate, operations

router = APIRouter(tags=["redlines"])


async def _get_session() -> AsyncIterator[AsyncSession]:
    factory = get_session_factory()
    async with factory() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(_get_session)]


@router.post("/redlines/{contract_id}", response_model=GenerateRedlinesResponse, status_code=200)
async def generate_redlines(
    contract_id: uuid.UUID,
    body: GenerateRedlinesRequest,
    session: SessionDep,
) -> GenerateRedlinesResponse:
    """Generate redlines for all flagged clauses in a contract."""
    contract = await contract_repo.get_contract(session, contract_id)
    if contract is None:
        raise AppError(404, "not_found", f"Contract {contract_id} not found")

    raw_flags = await analysis_repo.get_flags_for_contract(session, contract_id)
    flags = [FlagDTO.model_validate(f) for f in raw_flags]

    # Task 4.7: this route has no review_run/pipeline wrapper of its own, but
    # it still regenerates against the contract's current analysis_run (if
    # one exists yet — task 4.3) so idempotent clearing below is scoped to
    # it, and so new redlines carry provenance consistent with the pipeline's
    # own path (task 4.4) instead of a NULL analysis_run_id.
    current_run = await analysis_repo.get_current_run(session, contract_id)
    analysis_run_id = current_run.id if current_run is not None else None

    # The per-flag body (rule lookup, ladder, objection, NMS, generate,
    # render, delete, persist) is consolidated in generate_for_flags, so
    # this route and the review pipeline's S3 step share one implementation.
    # C6: pin to the current run's own playbook versions rather than
    # whatever is currently published.
    result = await generate.generate_for_flags(
        session,
        contract,
        flags,
        body.stance_mode,
        analysis_run_id,
        force=body.force,
        playbook_version_ids=current_run.playbook_version_ids if current_run is not None else None,
    )

    # C6: this route has no caller of its own to surface a partial skip to
    # (unlike the pipeline, which carries `skipped` through PipelineResult),
    # so a batch where every flag was skipped for the same stale-playbook
    # reason is reported as a 409 rather than a 200 with an empty redlines
    # list. One stale flag among others is NOT a 409 — it stays in
    # `skipped` on the normal 200 response (plan §0 item 10: fail-safe
    # means record-and-continue, not block-everything over one flag).
    if (
        not result.redlines
        and result.skipped
        and all(item.get("reason") == "rule_not_in_pinned_versions" for item in result.skipped)
    ):
        raise AppError(
            409,
            "rule_not_in_pinned_versions",
            "Every queued flag's matched rule is outside the pinned playbook versions",
        )

    # Task 3.8 / plan §B4: same all-fail-only 409 semantics as above, for a
    # run whose contract_version_id has been superseded by a promotion that
    # raced ahead of this call.
    if (
        not result.redlines
        and result.skipped
        and all(item.get("reason") == "stale_version" for item in result.skipped)
    ):
        raise AppError(
            409,
            "stale_version",
            "The analysis run backing these flags is no longer the contract's current version",
        )

    await session.commit()
    return GenerateRedlinesResponse(
        redlines=[RedlineDTO.model_validate(r) for r in result.redlines],
        skipped=result.skipped,
        failed=result.failed,
        assumptions=result.assumptions,
    )


@router.get("/redlines/{contract_id}", response_model=GenerateRedlinesResponse, status_code=200)
async def get_redlines(
    contract_id: uuid.UUID,
    session: SessionDep,
    run_id: uuid.UUID | None = Query(None),
) -> GenerateRedlinesResponse:
    """Fetch redlines for a contract, scoped to one run (task 3.8 / plan
    §B4 -- this used to return every run's redlines ever generated for
    the contract). Defaults to the contract's current analysis_run;
    ``?run_id=`` picks a different (e.g. historical) one explicitly.
    """
    target_run_id = run_id
    if target_run_id is None:
        current_run = await analysis_repo.get_current_run(session, contract_id)
        target_run_id = current_run.id if current_run is not None else None
    rows = await redline_repo.get_redlines_for_run(session, contract_id, target_run_id)
    return GenerateRedlinesResponse(redlines=[RedlineDTO.model_validate(r) for r in rows])


@router.post("/redlines/{redline_id}/toggle-fallback", response_model=RedlineDTO, status_code=200)
async def toggle_fallback(
    redline_id: uuid.UUID,
    session: SessionDep,
    body: ToggleFallbackRequest = ToggleFallbackRequest(),
) -> RedlineDTO:
    """Step the redline one rung down the ladder and re-diff.

    Not a simple preferred<->fallback swap: with several queued
    alternatives it walks the whole ladder (preferred -> fallback_1 ->
    fallback_2 -> ... -> back to preferred, task 6.1 / N11), and can toggle
    into a stance-hidden yellow rung the model was never shown, subject to
    the ``confirm`` gate (``operations.NeedsConfirmError`` -> 409). See
    ``operations.toggle_fallback`` for the full behaviour.
    """
    redline = await redline_repo.get_redline_for_update(session, redline_id)
    if redline is None:
        raise AppError(404, "not_found", f"Redline {redline_id} not found")

    clause = (
        await clause_repo.get_clause(session, redline.clause_id)
        if redline.clause_id is not None
        else None
    )
    if clause is None:
        raise AppError(
            409, "clause_gone", f"Redline {redline_id} has no linked clause to re-diff against"
        )
    try:
        redline = await operations.toggle_fallback(
            session, redline, clause.text, confirm=body.confirm, heading_text=clause.heading_text
        )
    except operations.RedlineNotProposedError as exc:
        raise AppError(409, "not_proposed", str(exc)) from exc
    except operations.LadderHoldError as exc:
        raise AppError(409, "ladder_hold", str(exc)) from exc
    except operations.NeedsConfirmError as exc:
        raise AppError(409, "needs_confirm", str(exc)) from exc
    await session.commit()
    return RedlineDTO.model_validate(redline)


@router.post("/redlines/{redline_id}/jump-to-rung", response_model=RedlineDTO, status_code=200)
async def jump_to_rung(
    redline_id: uuid.UUID,
    body: JumpToRungRequest,
    session: SessionDep,
) -> RedlineDTO:
    """Move the redline directly to a specific ladder rung.

    Unlike ``toggle-fallback``, which only ever steps to the next queued
    rung (or the single lowest stance-hidden one), this jumps straight to
    ``body.rung``. See ``operations.jump_to_rung`` for the full behaviour
    and its rejections (unknown rung, wrong zone, conditions mismatch,
    non-negotiable rule, no ladder at all).
    """
    redline = await redline_repo.get_redline_for_update(session, redline_id)
    if redline is None:
        raise AppError(404, "not_found", f"Redline {redline_id} not found")

    clause = (
        await clause_repo.get_clause(session, redline.clause_id)
        if redline.clause_id is not None
        else None
    )
    if clause is None:
        raise AppError(
            409, "clause_gone", f"Redline {redline_id} has no linked clause to re-diff against"
        )
    try:
        redline = await operations.jump_to_rung(
            session,
            redline,
            clause.text,
            body.rung,
            confirm=body.confirm,
            heading_text=clause.heading_text,
        )
    except operations.RedlineNotProposedError as exc:
        raise AppError(409, "not_proposed", str(exc)) from exc
    except operations.InvalidRungError as exc:
        raise AppError(409, "invalid_rung", str(exc)) from exc
    except operations.NeedsConfirmError as exc:
        raise AppError(409, "needs_confirm", str(exc)) from exc
    await session.commit()
    return RedlineDTO.model_validate(redline)


@router.post("/redlines/{redline_id}/refine", response_model=RedlineDTO, status_code=200)
async def refine_redline(
    redline_id: uuid.UUID,
    body: RefineRequest,
    session: SessionDep,
) -> RedlineDTO:
    """Refine a redline via LLM with a user instruction."""
    redline = await redline_repo.get_redline_for_update(session, redline_id)
    if redline is None:
        raise AppError(404, "not_found", f"Redline {redline_id} not found")

    clause = (
        await clause_repo.get_clause(session, redline.clause_id)
        if redline.clause_id is not None
        else None
    )
    if clause is None:
        raise AppError(
            409, "clause_gone", f"Redline {redline_id} has no linked clause to re-diff against"
        )
    try:
        redline = await operations.refine(session, redline, clause.text, body.instruction)
    except operations.RedlineNotProposedError as exc:
        raise AppError(409, "not_proposed", str(exc)) from exc
    await session.commit()
    return RedlineDTO.model_validate(redline)


@router.post("/redlines/{redline_id}/decision", response_model=RedlineDTO, status_code=200)
async def record_decision(
    redline_id: uuid.UUID,
    body: DecisionRequest,
    session: SessionDep,
) -> RedlineDTO:
    """Record an accept/reject decision on a redline and update NMS."""
    redline = await redline_repo.get_redline_for_update(session, redline_id)
    if redline is None:
        raise AppError(404, "not_found", f"Redline {redline_id} not found")

    contract = await contract_repo.get_contract(session, redline.contract_id)
    # Task 4.6 item 6: unknown counterparty is None, not a zero/nil UUID
    # placeholder — decision_event.counterparty_id is nullable (migration 013).
    counterparty_id = contract.counterparty_id if contract is not None else None

    clause = (
        await clause_repo.get_clause(session, redline.clause_id)
        if redline.clause_id is not None
        else None
    )
    # P2-K: unlike toggle/refine (C9, 409 clause_gone), a missing clause is
    # NOT a 409 here — the decision still goes through. Fall back to the
    # flag's own clause_type (task 1.6's FlagDTO field, else detail's) so
    # the DecisionEvent never records the empty-string placeholder.
    #
    # "modified" (P3) is the exception: it needs the clause's own text to
    # re-diff and re-validate the reviewer's edit against, so a missing
    # clause IS a 409 here, same as toggle/refine -- and so is a plain
    # "accepted" whose final_text differs from the redline's own
    # replacement_text, since `operations.record_decision` promotes that
    # to the same "modified" handling server-side (found during this
    # outcome's own review: the client must never get the "modified"
    # checks waived just by calling a text change "accepted").
    is_edit = body.outcome == "modified" or (
        body.outcome == "accepted"
        and body.final_text
        and body.final_text != redline.replacement_text
    )
    if is_edit and clause is None:
        raise AppError(
            409, "clause_gone", f"Redline {redline_id} has no linked clause to re-diff against"
        )
    flag: Flag | None = None
    if redline.flag_id is not None:
        flag = await session.get(Flag, redline.flag_id)
    if clause is not None:
        clause_type = clause.clause_type
    else:
        clause_type = ""
        if flag is not None:
            clause_type = flag.clause_type or (flag.detail or {}).get("clause_type") or ""

    try:
        redline, _ = await operations.record_decision(
            session,
            redline,
            counterparty_id,
            clause_type,
            body.outcome,
            body.final_text,
            acknowledge_warnings=body.acknowledge_warnings,
            original_clause_text=clause.text if clause is not None else None,
            clause_heading_text=clause.heading_text if clause is not None else None,
        )
    except operations.RedlineNotProposedError as exc:
        raise AppError(409, "not_proposed", str(exc)) from exc
    except operations.LadderHoldError as exc:
        raise AppError(409, "ladder_hold", str(exc)) from exc
    except operations.AcknowledgeRequiredError as exc:
        raise AppError(409, "acknowledge_required", str(exc)) from exc
    await session.commit()

    dto = RedlineDTO.model_validate(redline)
    # Task 5.11 / P2-J: field_mismatches/page_start/page_end need the Flag/
    # Clause rows this route already has in hand (see docstring on
    # RedlineDTO) -- not derivable from the bare redline row.
    if flag is not None and isinstance(flag.detail, dict):
        dto.field_mismatches = flag.detail.get("field_mismatches")
    if clause is not None and isinstance(clause.page_start, (int, type(None))):
        dto.page_start = clause.page_start
        dto.page_end = clause.page_end
    return dto
