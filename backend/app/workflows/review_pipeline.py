from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError
from app.db.models.review_run import ReviewRun
from app.db.repositories import (
    analysis_repo,
    clause_repo,
    contract_repo,
    nms_repo,
    redline_repo,
    review_run_repo,
)
from app.schemas.analysis import AnalysisResult
from app.schemas.playbook import ContextNotice
from app.schemas.redline import RedlineDTO
from app.services.contract_analysis import service as contract_analysis_service
from app.services.contract_analysis.party_role import derive_party_role
from app.services.playbook import routing
from app.services.redline import ladder, llm_call, persist, render, stance

logger = logging.getLogger(__name__)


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


async def run_pipeline(
    session: AsyncSession,
    contract_id: uuid.UUID,
    stance_mode: str = "balanced",
    trigger: str = "manual",
) -> PipelineResult:
    contract = await contract_repo.get_contract(session, contract_id)
    if contract is None:
        raise AppError(404, "contract_not_found", f"Contract {contract_id} not found")

    contract_type = contract.contract_type or ""
    # Task 4.6 item 6: an unknown counterparty is None, not a zero/nil UUID
    # placeholder — decision_event.counterparty_id is nullable (migration 013).
    counterparty_id = contract.counterparty_id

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

    # S6 + clause load run concurrently; S1 already processed the contract
    party_role, _party_role_guessed = await derive_party_role(session, contract)
    resolved, clauses = await asyncio.gather(
        routing.resolve(
            session,
            contract_type,
            party_role,
            contract.paper_origin,
            contract.context,
        ),
        clause_repo.get_clauses_for_contract(session, contract_id),
    )
    # Rules are looked up per flag by the flag's own rule_key; the
    # clause-type index is only the fallback for flags with no rule_key
    # (see routing.rule_for_flag).
    rules_by_key = routing.rules_by_rule_key(resolved)
    rules = routing.rules_by_clause_type(resolved)

    if resolved.context_notices:
        logger.warning(
            "contract %s: %d rule(s) kept despite missing deal context: %s",
            contract_id,
            len(resolved.context_notices),
            [(n.rule_key, n.missing_keys) for n in resolved.context_notices],
        )

    # S2 — analyze commits internally
    analysis = await contract_analysis_service.analyze(session, contract_id)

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

    # S3 — redline each queued flag
    queued_flags = stance.queue_clauses(analysis.flags, stance_mode)

    clause_map = {c.id: c for c in clauses}

    redlines = []
    for flag in queued_flags:
        if flag.clause_id is None:
            continue
        clause = clause_map.get(flag.clause_id)
        if clause is None:
            continue

        rule = routing.rule_for_flag(flag.rule_key, clause.clause_type, rules_by_key, rules)
        preferred_position, fallback_positions = ladder.select_offered_positions(
            rule, contract.context
        )
        # Rung-0 language comes from the rule's positions only (the legacy
        # flat column is gone, migration 015). None when the rule has no
        # preferred/rung-0 position, or there is no rule.
        preferred_language = (
            preferred_position.language
            if preferred_position is not None
            else ladder.rung0_language(rule)
        )
        matched_objection = ladder.select_best_objection(rule, fallback_positions)

        pattern = await nms_repo.get_counterparty_pattern(
            session, counterparty_id, clause.clause_type
        )
        nms_context = stance.build_nms_context(pattern, stance_mode)

        redline_out = llm_call.generate_redline(
            clause.text, flag, preferred_language, nms_context, stance_mode, fallback_positions
        )
        render_result = render.render(clause.text, redline_out.replacement_text, flag)

        # Task 4.7: clear any prior redline for this flag within this same
        # analysis_run before inserting the new one, so calling the pipeline
        # twice for an unchanged analysis (4.3's cached-run reuse) or a
        # changed one yields one redline per flag, not a growing pile.
        # Scoped to analysis_run_id so a historical run's redlines are never
        # touched. decision_event has no FK to redline, so this never drops
        # decision history.
        if analysis_run_id is not None:
            await redline_repo.delete_redline_for_flag_in_run(session, analysis_run_id, flag.id)

        redline_row, _ = await persist.persist_redline(
            session, contract_id, counterparty_id,
            clause.clause_type, flag, redline_out, render_result,
            stance_mode, preferred_language,
            review_run_id=review_run.id,
            analysis_run_id=analysis_run_id,
            rule=rule, preferred_position=preferred_position,
            matched_objection=matched_objection,
        )
        redlines.append(redline_row)

    await session.commit()

    return PipelineResult(
        contract_id=contract_id,
        analysis=analysis,
        redlines=[RedlineDTO.model_validate(r) for r in redlines],
        stance_mode=stance_mode,
        review_run_id=review_run.id,
        pinned_version_ids=resolved.pinned_version_ids,
        context_notices=resolved.context_notices,
    )
