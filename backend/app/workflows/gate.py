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
    authority_repo,
    contract_repo,
    exception_repo,
    playbook_repo,
    review_run_repo,
)
from app.schemas.analysis import FlagDTO
from app.services.contract_analysis.scoring import max_zone_for_flags
from app.services.playbook.routing import matches
from app.workflows.review_pipeline import PipelineResult

# playbook_plan.md section 2.3 / seed authority.yaml: the top legal approver.
# A `block`-action red line must never route below this role (section 5.3's
# gate table: "block red lines cannot be approved below the top legal
# role"), so this key is forced directly rather than discovered through a
# position or the escalation matrix.
_GENERAL_COUNSEL_KEY = "general_counsel"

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
# Approver resolution (playbook_plan.md sections 3.12 and 5.3)
# ---------------------------------------------------------------------------


async def _flag_rule_context(
    session: AsyncSession, flag: FlagDTO
) -> tuple[uuid.UUID | None, str | None]:
    """The flag's ``playbook_id`` and ``clause_type``, for matrix matching.

    Ungoverned flags (``matched_rule_id`` is ``None``) still carry a
    ``clause_type`` in ``detail`` — ``contract_analysis/service.py`` folds
    it in there because the ``flag`` table has no ``clause_type`` column —
    so they can still match a clause-scoped or global policy even with no
    ``playbook_id`` to match on.
    """
    clause_type = flag.detail.get("clause_type") if isinstance(flag.detail, dict) else None
    if flag.matched_rule_id is None:
        return None, clause_type
    rule = await playbook_repo.get_rule(session, flag.matched_rule_id)
    if rule is None:
        return None, clause_type
    return rule.playbook_id, (rule.clause_type or clause_type)


async def _block_red_line_override(
    session: AsyncSession, flags: list[FlagDTO]
) -> dict | None:
    """A ``block`` red line forces ``general_counsel``, ahead of any position
    or escalation-matrix lookup (sections 3.12 and 5.3)."""
    for flag in flags:
        if flag.red_line_id is None:
            continue
        red_line = await playbook_repo.get_red_line(session, flag.red_line_id)
        if red_line is not None and red_line.action == "block":
            role = await authority_repo.get_approver_role_by_key(session, _GENERAL_COUNSEL_KEY)
            return {
                "approver_role": _GENERAL_COUNSEL_KEY,
                "approver_role_id": role.id if role is not None else None,
                "sla_hours": role.default_sla_hours if role is not None else None,
                "required_info": {},
                "approver_source": "block_red_line",
                "red_line_key": red_line.key,
            }
    return None


async def _non_negotiable_override(session: AsyncSession, flags: list[FlagDTO]) -> dict | None:
    """Task 2.2's evaluator already escalates a ``negotiable=False`` rule's
    deviation to zone ``red`` outright, so a non-negotiable flag already
    reaches here via the normal red-zone path. This override exists for the
    narrower case the plan calls out explicitly: such a deviation must never
    be resolved to anything less than the top legal role, the same way a
    ``block`` red line is -- it cannot be "cleared" by a lower-tier position
    or escalation-matrix approver, even if one would otherwise match."""
    if not any(getattr(f, "non_negotiable", False) for f in flags):
        return None
    role = await authority_repo.get_approver_role_by_key(session, _GENERAL_COUNSEL_KEY)
    return {
        "approver_role": _GENERAL_COUNSEL_KEY,
        "approver_role_id": role.id if role is not None else None,
        "sla_hours": role.default_sla_hours if role is not None else None,
        "required_info": {},
        "approver_source": "non_negotiable",
    }


async def _position_approver(session: AsyncSession, flags: list[FlagDTO]) -> dict | None:
    """A matched position's own ``approver_role_id`` takes precedence over
    the escalation matrix (section 3.12: "A position's own approver_role_id
    takes precedence over the matrix.")."""
    for flag in flags:
        if flag.position_id is None:
            continue
        position = await playbook_repo.get_rule_position(session, flag.position_id)
        if position is None or position.approver_role_id is None:
            continue
        role = await authority_repo.get_approver_role(session, position.approver_role_id)
        if role is not None:
            return {
                "approver_role": role.key,
                "approver_role_id": role.id,
                "sla_hours": role.default_sla_hours,
                "required_info": {},
                "approver_source": "position",
            }
    return None


async def _red_line_approver(session: AsyncSession, flags: list[FlagDTO]) -> dict | None:
    """A red line's own ``approver_role_id`` — a named approver for a
    non-``block`` (``escalate``) red line — checked after the position and
    before the matrix."""
    for flag in flags:
        if flag.red_line_id is None:
            continue
        red_line = await playbook_repo.get_red_line(session, flag.red_line_id)
        if red_line is None or red_line.approver_role_id is None:
            continue
        role = await authority_repo.get_approver_role(session, red_line.approver_role_id)
        if role is not None:
            return {
                "approver_role": role.key,
                "approver_role_id": role.id,
                "sla_hours": role.default_sla_hours,
                "required_info": {},
                "approver_source": "red_line",
                "red_line_key": red_line.key,
            }
    return None


def _policy_specificity(policy: Any) -> int:
    return (1 if policy.playbook_id is not None else 0) + (
        1 if policy.clause_type is not None else 0
    )


async def _escalation_matrix_approver(
    session: AsyncSession,
    flags: list[FlagDTO],
    zone: str,
    context: dict[str, Any],
) -> dict | None:
    """``authority_repo.list_escalation_policies`` (task 1.4), filtered to
    the policies applicable to this zone and a flag's playbook/clause_type,
    most specific match first and ties broken by priority (section 3.12:
    "Most specific match wins; ties broken by priority").

    ``list_escalation_policies`` itself only filters by exact equality (its
    own docstring: "does not by itself implement the 'null means all'
    fallback"), so the null-means-wildcard matching and specificity ranking
    happen here, in Python, over the zone-filtered set.
    """
    policies = await authority_repo.list_escalation_policies(session, zone=zone)
    if not policies:
        return None

    for flag in flags:
        playbook_id, clause_type = await _flag_rule_context(session, flag)
        candidates = [
            policy
            for policy in policies
            if (policy.playbook_id is None or policy.playbook_id == playbook_id)
            and (policy.clause_type is None or policy.clause_type == clause_type)
            and matches(policy.conditions, context)
        ]
        if not candidates:
            continue
        candidates.sort(key=lambda p: (-_policy_specificity(p), -p.priority))
        policy = candidates[0]
        role = await authority_repo.get_approver_role(session, policy.approver_role_id)
        if role is not None:
            return {
                "approver_role": role.key,
                "approver_role_id": role.id,
                "sla_hours": policy.sla_hours,
                "required_info": policy.required_info,
                "approver_source": "escalation_matrix",
            }
    return None


async def _resolve_approver(
    session: AsyncSession,
    flags: list[FlagDTO],
    worst_zone: str,
    context: dict[str, Any],
) -> dict:
    """Resolve who approves a yellow/red decision.

    Order: a ``block`` red line forces ``general_counsel`` outright; else a
    matched position's own approver; else a red line's own named approver;
    else the escalation matrix, most specific match first; else "no
    approver configured" — the common case today, with no seed data loaded
    (``playbook_implementation.md`` task 4.5's "Done when"). That last case
    still returns a decision rather than crashing or blocking.
    """
    worst_flags = [f for f in flags if f.zone == worst_zone]

    for resolver in (
        _block_red_line_override,
        _non_negotiable_override,
        _position_approver,
        _red_line_approver,
    ):
        result = await resolver(session, worst_flags)
        if result is not None:
            return result

    result = await _escalation_matrix_approver(session, worst_flags, worst_zone, context)
    if result is not None:
        return result

    return {
        "approver_role": None,
        "approver_role_id": None,
        "sla_hours": None,
        "required_info": {},
        "approver_source": "none_configured",
        "note": "no approver is configured for this zone",
    }


async def _create_approval_requests(
    session: AsyncSession,
    contract_id: uuid.UUID,
    review_run_id: uuid.UUID,
    flags: list[FlagDTO],
    reason: dict,
) -> list[PlaybookException]:
    """Persist one ``playbook_exception`` request row (task 4.6) per distinct
    ``(rule_key, clause_id)`` pair among the worst-zone flags.

    ``reason`` is the gate's own resolved-approver dict from
    ``evaluate_gate`` step 2 (or the quality-failure-only branch): it
    already carries ``approver_role_id``, ``sla_hours`` and
    ``required_info`` for this decision, so every request row created here
    shares that same resolution rather than re-deriving it per flag.
    ``approver_role_id`` absent/``None`` means no approver could be
    resolved -> the row is created ``unassigned`` rather than inventing a
    role, per the task's "no approver configured" case.
    """
    worst_zone = reason.get("worst_zone")
    worst_flags = [f for f in flags if worst_zone is not None and f.zone == worst_zone]
    approver_role_id = reason.get("approver_role_id")
    sla_hours = reason.get("sla_hours")
    sla_due_at = datetime.now(UTC) + timedelta(hours=sla_hours) if sla_hours else None
    required_info = reason.get("required_info") or {}
    status = "requested" if approver_role_id is not None else "unassigned"

    seen: set[tuple[str | None, uuid.UUID | None]] = set()
    created: list[PlaybookException] = []
    for flag in worst_flags:
        key = (flag.rule_key, flag.clause_id)
        if key in seen:
            continue
        seen.add(key)
        exception = PlaybookException(
            contract_id=contract_id,
            review_run_id=review_run_id,
            flag_id=flag.id,
            rule_id=flag.matched_rule_id,
            rule_key=flag.rule_key,
            position_id=flag.position_id,
            zone=flag.zone or worst_zone or "red",
            approver_role_id=approver_role_id,
            sla_due_at=sla_due_at,
            required_info=required_info,
            rationale=(
                f"Deviation on rule {flag.rule_key} requires approval"
                if flag.rule_key
                else "Ungoverned deviation requires approval"
            ),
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

    if worst_zone in ("yellow", "red"):
        contract = await contract_repo.get_contract(session, pipeline.contract_id)
        context = (contract.context if contract is not None else None) or {}
        approver = await _resolve_approver(session, flags, worst_zone, context)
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

        # Task 4.4: persist the resolved approver onto the worst-zone flags
        # themselves (migration 020's nullable `flag.approver_role_id`), so
        # a later reader (the approvals UI, task 4.6's approval requests)
        # doesn't have to re-run this whole resolution — it's already on
        # the flag row that earned it.
        worst_flag_ids = [f.id for f in flags if f.zone == worst_zone]
        if worst_flag_ids and approver.get("approver_role_id") is not None:
            await session.execute(
                update(Flag)
                .where(Flag.id.in_(worst_flag_ids))
                .values(approver_role_id=approver["approver_role_id"])
            )
    elif quality_failure:
        # No governed deviation reached yellow/red, but the redline itself
        # failed its own quality check — still escalate, with no flag to
        # resolve an approver from.
        decision = "escalated"
        reason = {
            "worst_zone": worst_zone,
            "quality_failure": True,
            "approver_role": None,
            "sla_hours": None,
            "required_info": {},
            "approver_source": "none_configured",
            "note": "no approver is configured for this zone",
        }
    else:
        decision = "auto_applied"
        reason = {
            "worst_zone": worst_zone,
            "quality_failure": False,
        }

    # 3. Task 4.6: persist one approval-request row (``playbook_exception``,
    # ``status="requested"``) per (rule_key, clause) among the worst-zone
    # flags, whenever the result isn't a clean auto-apply. The gate already
    # resolved the approver/SLA/required-info above; previously that lived
    # only in ``review_run.gate_reason``, invisible to any per-flag approval
    # UI. One row per distinct (rule_key, clause_id) pair, not per flag, so
    # two rules deviating on the same clause don't collide into one request.
    if decision != "auto_applied":
        await _create_approval_requests(session, pipeline.contract_id, run.id, flags, reason)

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
