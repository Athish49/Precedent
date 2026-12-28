"""The three-zone gate (task 4.5; ``playbook_plan.md`` section 5.3).

Replaces the old raw-aggregate-score thresholds (``playbook_status.md``
defect #2: "``scoring.py`` returns a raw sum ... ``gate.py:28`` auto-applies
below 0.4 and escalates at 0.7 ... Auto-apply can only happen with zero
flags") with a decision driven by the worst zone among the contract's flags:

    None or green -> auto_applied  (no routing)
    Yellow         -> needs_approval (approver: position, else the matrix)
    Red            -> escalated      (matrix; a `block` red line cannot be
                                       approved below `general_counsel`)

A quality failure in redline generation (``interference_detected`` on any
redline's rationale) still forces ``escalated``, regardless of zone.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError
from app.db.models.analysis import Flag
from app.db.models.exception import PlaybookException
from app.db.repositories import (
    contract_repo,
    exception_repo,
    playbook_repo,
    review_run_repo,
)
from app.schemas.analysis import FlagDTO
from app.services.approvals.resolver import dedup_key, resolve_approver, resolve_for_flag
from app.services.contract_analysis.scoring import max_zone_for_flags
from app.workflows.review_pipeline import PipelineResult

# Section 5.3's gate table: yellow needs an approver but may still auto-run
# once one signs off; red always escalates. (Red is handled as a special
# case in evaluate_gate rather than through this map, since a quality
# failure also forces "escalated" even out of a yellow zone.)
_ZONE_TO_DECISION = {"yellow": "needs_approval", "red": "escalated"}


@dataclass
class GateResult:
    review_run_id: uuid.UUID
    contract_id: uuid.UUID
    gate_decision: str          # "auto_applied" | "needs_approval" | "escalated"
    gate_reason: dict           # worst zone, quality-failure flag, and approver routing
    pipeline: PipelineResult


# ---------------------------------------------------------------------------
# Quality failure (unchanged hard-stop, independent of zone)
# ---------------------------------------------------------------------------


def _quality_failure(pipeline: PipelineResult) -> bool:
    """``playbook_plan.md`` section 5.3: "A quality failure in redline
    generation still forces ``escalated``" — regardless of the worst zone.
    """
    return any(bool(rdto.rationale.get("interference_detected")) for rdto in pipeline.redlines)


# ---------------------------------------------------------------------------
# Approver resolution (playbook_plan.md sections 3.12 and 5.3) — moved to
# app/services/approvals/resolver.py (task 3.13; C7), which both this gate
# and a later per-flag caller (task 3.14's ``operations``) share. Imported
# above as ``resolve_approver``.
# ---------------------------------------------------------------------------


def _required_info_list(info: dict | list | None) -> list[str]:
    """Normalise ``Approver.required_info`` to the JSON-list shape
    ``playbook_exception.required_info`` carries (migration 029) -- the
    same normalisation ``operations._required_info_list``/
    ``workflow._required_info_items`` apply, kept as its own small copy
    here since none of those three modules owns the other two."""
    if isinstance(info, dict):
        return list(info.keys())
    if isinstance(info, list):
        return list(info)
    return []


async def _create_approval_requests(
    session: AsyncSession,
    contract_id: uuid.UUID,
    review_run_id: uuid.UUID,
    flags: list[FlagDTO],
    context: dict[str, Any],
    *,
    resolve_zone_override: dict[uuid.UUID, str] | None = None,
) -> list[PlaybookException]:
    """Persist one ``playbook_exception`` request row (task 4.6; reworked by
    task 8.5/§R3+C7) per **every** non-green flag in ``flags``, each with
    its own approver -- not just one shared approver for a worst-zone set,
    which left yellow flags with no row at all whenever red was the worst
    zone.

    A ``flag.detail["pre_approved"]`` flag (``contract_analysis/exceptions.py``;
    C7) is skipped outright -- no request, no update.

    Mirrors ``app.services.redline.operations._create_exception_for_acceptance``
    (task 3.14) flag-by-flag: resolve through
    ``app.services.approvals.resolver.resolve_for_flag``, compute
    ``resolver.dedup_key`` with a freshly generated ``exception_id`` for the
    lookup, and look up an open row (``requested``/``unassigned``/
    ``approved``) via ``exception_repo.get_open_exception_by_dedup_key``.
    Must stay byte-identical to that function's dedup_key inputs (same
    ``rule_key``/``red_line_id``/``flag_id``/``clause_key``) so the gate's
    own row and a later acceptance of the same flag dedupe against each
    other rather than duplicate.

    ``resolve_zone_override`` lets a caller (the quality-failure-only
    branch) resolve the approver as if a green/None-zone flag were yellow,
    without touching the real ``zone`` persisted on the row -- the same
    "route it through the same per-flag lookup" rule 2.3's quality path
    now follows, instead of its own separate resolution.
    """
    resolve_zone_override = resolve_zone_override or {}
    now = datetime.now(UTC)
    created: list[PlaybookException] = []

    for flag in flags:
        if isinstance(flag.detail, dict) and flag.detail.get("pre_approved"):
            continue

        override_zone = resolve_zone_override.get(flag.id)
        resolve_flag = flag.model_copy(update={"zone": override_zone}) if override_zone else flag
        approver = await resolve_for_flag(session, resolve_flag, context)

        # The matched position's own ``rung`` column (distinct from
        # ``ladder.rung_from_position``'s string-label formula, which needs
        # an accepted redline's ``position`` label this per-flag path never
        # has) -- None when the flag matched no position at all.
        rung = None
        if flag.position_id is not None:
            position = await playbook_repo.get_rule_position(session, flag.position_id)
            rung = position.rung if position is not None else None

        sla_due_at = now + timedelta(hours=approver.sla_hours) if approver.sla_hours else None
        required_info = _required_info_list(approver.required_info)
        status = "requested" if approver.role_id is not None else "unassigned"
        rationale = (
            f"Deviation on rule {flag.rule_key} requires approval"
            if flag.rule_key
            else "Ungoverned deviation requires approval"
        )

        new_exception_id = uuid.uuid4()
        key = dedup_key(
            exception_id=new_exception_id,
            rule_key=flag.rule_key,
            red_line_id=flag.red_line_id,
            flag_id=flag.id,
            clause_key=flag.clause_key,
        )

        existing = await exception_repo.get_open_exception_by_dedup_key(session, contract_id, key)
        if existing is not None and existing.status == "approved":
            if existing.expires_at is not None and existing.expires_at <= now.date():
                await exception_repo.materialize_expired_exceptions(session, now=now)
                existing = None
            else:
                # Already approved and unexpired -- this deviation is
                # covered, nothing new to request.
                continue

        if existing is not None:
            # Deliberately narrow: an open row with this dedup_key may
            # already be the *accept* side's row (``operations
            # ._create_exception_for_acceptance``, which got there first),
            # carrying ``position_id``/``zone``/``rationale`` for the
            # actually-accepted rung -- a gate re-run must refresh only the
            # fields it itself is authoritative for (the flag link,
            # parameter values, the resolved approver/floor/SLA/required
            # info, and status), never clobber that provenance.
            existing.flag_id = flag.id
            existing.parameter_values = flag.parameter_values or {}
            existing.approver_role_id = approver.role_id
            existing.floor_role_key = approver.floor_role_key
            existing.sla_due_at = sla_due_at
            existing.required_info = required_info
            existing.status = status
            if rung is not None:
                existing.rung = rung
            await session.flush()
            created.append(existing)
            continue

        exception = PlaybookException(
            id=new_exception_id,
            contract_id=contract_id,
            review_run_id=review_run_id,
            flag_id=flag.id,
            rule_id=flag.matched_rule_id,
            rule_key=flag.rule_key,
            position_id=flag.position_id,
            clause_key=flag.clause_key,
            rung=rung,
            dedup_key=key,
            zone=flag.zone or "red",
            parameter_values=flag.parameter_values or {},
            approver_role_id=approver.role_id,
            floor_role_key=approver.floor_role_key,
            sla_due_at=sla_due_at,
            required_info=required_info,
            rationale=rationale,
            status=status,
        )
        created.append(await exception_repo.create_exception(session, exception))
    return created


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


async def evaluate_gate(
    session: AsyncSession,
    pipeline: PipelineResult,
    trigger: str = "manual",
) -> GateResult:
    # 1. Task 4.4: the review_run already exists — app/workflows/review_pipeline.py
    #    creates it first (before analysis or redline persistence) so both
    #    can be linked to it by id as they run, rather than this function
    #    creating the row only after everything else is already done (the
    #    pre-4.4 behaviour, which made review_run_id unavailable to analysis
    #    and redline persistence entirely). `trigger` is accepted for
    #    backward compatibility with existing callers but the row's real
    #    trigger was already set at creation time in run_pipeline().
    #    Pin the playbook versions this review ran against (task 4.5 item 6;
    #    ReviewRun.playbook_version_ids, migration 012) now that they're
    #    known. JSONB needs plain strings, not uuid.UUID objects.
    run = await review_run_repo.get_review_run(session, pipeline.review_run_id)
    if run is None:
        raise AppError(
            500,
            "review_run_missing",
            f"review_run {pipeline.review_run_id} was created by run_pipeline but is missing",
        )
    run.playbook_version_ids = [str(v) for v in pipeline.pinned_version_ids] or None

    # 2. The worst zone among all flags decides the outcome (section 5.3),
    #    not a raw aggregate score.
    flags = pipeline.analysis.flags
    worst_zone = max_zone_for_flags(flags)
    quality_failure = _quality_failure(pipeline)

    exception_flags: list[FlagDTO] = []
    context: dict[str, Any] = {}
    resolve_zone_override: dict[uuid.UUID, str] = {}

    if worst_zone in ("yellow", "red"):
        contract = await contract_repo.get_contract(session, pipeline.contract_id)
        context = (contract.context if contract is not None else None) or {}
        approver = await resolve_approver(session, flags, worst_zone, context)
        decision = (
            "escalated"
            if (worst_zone == "red" or quality_failure)
            else _ZONE_TO_DECISION[worst_zone]
        )
        reason = {
            "worst_zone": worst_zone,
            "quality_failure": quality_failure,
            **approver,
        }
        # §R3/C7 (task 8.5): a request row is created for *every*
        # non-green flag, each with its own approver resolved below in
        # ``_create_approval_requests`` -- not just the worst-zone subset,
        # which left e.g. yellow flags with no row at all whenever red was
        # the worst zone.
        worst_zone_flags = [f for f in flags if f.zone == worst_zone]
        exception_flags = [f for f in flags if f.zone in ("yellow", "red")]

        # Task 4.4: persist the resolved approver onto the worst-zone flags
        # themselves (migration 020's nullable `flag.approver_role_id`), so
        # a later reader (the approvals UI, task 4.6's approval requests)
        # doesn't have to re-run this whole resolution — it's already on
        # the flag row that earned it. Scoped to the worst-zone subset only
        # -- the shared ``approver`` above is this decision's one resolved
        # approver, which is not necessarily what a non-worst-zone flag's
        # own ``_create_approval_requests`` lookup will resolve to.
        worst_flag_ids = [f.id for f in worst_zone_flags]
        if worst_flag_ids and approver.get("approver_role_id") is not None:
            await session.execute(
                update(Flag)
                .where(Flag.id.in_(worst_flag_ids))
                .values(approver_role_id=approver["approver_role_id"])
            )
    elif quality_failure:
        # No governed deviation reached yellow/red, but the redline itself
        # failed its own quality check — still escalate. Route only the
        # flags whose own redline actually failed the check (task 2.3),
        # not every flag that happens to share the worst zone (which can
        # be green, or even no zone at all) -- otherwise an approval
        # request row gets created for an unrelated, unflagged clause.
        decision = "escalated"
        quality_flag_ids = {
            rdto.flag_id
            for rdto in pipeline.redlines
            if rdto.flag_id is not None and bool(rdto.rationale.get("interference_detected"))
        }
        exception_flags = [f for f in flags if f.id in quality_flag_ids]

        contract = await contract_repo.get_contract(session, pipeline.contract_id)
        context = (contract.context if contract is not None else None) or {}
        # Decision for the owner (not specified in the plan): a quality
        # failure must still reach a human even when the interfering
        # flag's own zone is green (there is no yellow/red zone to route
        # on otherwise), so such flags are resolved as if they were
        # yellow for this lookup only -- their real `zone` on the
        # persisted exception row (set in _create_approval_requests from
        # `flag.zone`) is untouched.
        resolve_flags = [
            f.model_copy(update={"zone": "yellow"}) if f.zone in (None, "green") else f
            for f in exception_flags
        ]
        resolve_zone_override = {
            f.id: "yellow" for f in exception_flags if f.zone in (None, "green")
        }
        approver = await resolve_approver(session, resolve_flags, "yellow", context)
        reason = {
            "worst_zone": worst_zone,
            "quality_failure": True,
            **approver,
        }
    else:
        # "auto_applied" means only this: no approver is needed, so step 3
        # below skips `_create_approval_requests` entirely. It is a
        # `review_run.gate_decision` value and nothing more -- it does not
        # write or change any redline's own `status`. 'auto_applied' is a
        # value `ck_redline_status` permits, but no code path ever writes
        # it to a redline row (see schemas/redline.py's RedlineDTO.status
        # comment); nothing is "applied" to any redline by this branch.
        decision = "auto_applied"
        reason = {
            "worst_zone": worst_zone,
            "quality_failure": False,
        }

    # 3. Task 4.6/8.5: persist one approval-request row (``playbook_exception``)
    # per non-green flag this decision concerns, whenever the result isn't
    # a clean auto-apply -- each resolved and deduped on its own, per
    # ``_create_approval_requests``'s docstring.
    if decision != "auto_applied":
        await _create_approval_requests(
            session,
            pipeline.contract_id,
            run.id,
            exception_flags,
            context,
            resolve_zone_override=resolve_zone_override,
        )

    # 4. Persist the decision.
    run = await review_run_repo.complete_review_run(session, run, decision, reason)
    await session.commit()

    return GateResult(
        review_run_id=run.id,
        contract_id=pipeline.contract_id,
        gate_decision=decision,
        gate_reason=reason,
        pipeline=pipeline,
    )
