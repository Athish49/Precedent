"""The shared approver resolver (task 3.13; C7).

Moved, unchanged in behaviour, out of ``app/workflows/gate.py``'s
``_resolve_approver`` and its helpers (``playbook_plan.md`` sections 3.12 and
5.3) so both the gate (a worst-zone set) and a later per-flag caller
(``operations``, task 3.14) can share one resolution chain instead of two
copies of it. ``redlining&suggestion_plan.md`` section R3's layout puts this
module at ``services/approvals/resolver.py``.

``resolve_approver`` is the original worst-zone-set entry point gate.py used
to define locally (now just re-exported here, body untouched). This module
adds a true per-flag entry point, ``resolve_for_flag``, which runs the same
chain over a single flag (or a single accepted position) instead of a
worst-zone list, and ``dedup_key``, the single source of truth for an
approval request's dedup key -- a later migration (task 8.2) reproduces this
exact formula in raw SQL and a future test asserts the two agree on
identical fixtures, so every edge case here must match that SQL exactly.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories import authority_repo, playbook_repo
from app.schemas.analysis import FlagDTO
from app.services.playbook.routing import matches

# playbook_plan.md section 2.3 / seed authority.yaml: the top legal approver.
# A `block`-action red line (and a non-negotiable deviation) must never
# route below this role (section 5.3's gate table), so this key is forced
# directly rather than discovered through a position or the escalation
# matrix.
GENERAL_COUNSEL_KEY = "general_counsel"


@dataclass
class Approver:
    """The per-flag resolution result (§R3's "the per-flag approver and
    floor"). ``floor_role_key`` is set only when the chain resolved through
    a hard override (a `block` red line or a non-negotiable deviation) --
    it names the minimum role this decision can never be routed below, for
    a caller (task 3.14's ``operations``) that may need to combine floors
    across several flags/positions rather than just take this one result
    verbatim."""

    role_key: str | None
    role_id: uuid.UUID | None
    sla_hours: int | None
    required_info: dict = field(default_factory=dict)
    source: str = "none_configured"
    floor_role_key: str | None = None


# ---------------------------------------------------------------------------
# Approver resolution (playbook_plan.md sections 3.12 and 5.3) -- moved
# unchanged from app/workflows/gate.py; see that module's history for the
# original docstrings/comments, preserved verbatim below.
# ---------------------------------------------------------------------------


async def flag_rule_context(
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


async def block_red_line_override(session: AsyncSession, flags: list[FlagDTO]) -> dict | None:
    """A ``block`` red line forces ``general_counsel``, ahead of any position
    or escalation-matrix lookup (sections 3.12 and 5.3)."""
    for flag in flags:
        if flag.red_line_id is None:
            continue
        red_line = await playbook_repo.get_red_line(session, flag.red_line_id)
        if red_line is not None and red_line.action == "block":
            role = await authority_repo.get_approver_role_by_key(session, GENERAL_COUNSEL_KEY)
            return {
                "approver_role": GENERAL_COUNSEL_KEY,
                "approver_role_id": role.id if role is not None else None,
                "sla_hours": role.default_sla_hours if role is not None else None,
                "required_info": {},
                "approver_source": "block_red_line",
                "red_line_key": red_line.key,
            }
    return None


async def non_negotiable_override(session: AsyncSession, flags: list[FlagDTO]) -> dict | None:
    """Task 2.2's evaluator already escalates a ``negotiable=False`` rule's
    deviation to zone ``red`` outright, so a non-negotiable flag already
    reaches here via the normal red-zone path. This override exists for the
    narrower case the plan calls out explicitly: such a deviation must never
    be resolved to anything less than the top legal role, the same way a
    ``block`` red line is -- it cannot be "cleared" by a lower-tier position
    or escalation-matrix approver, even if one would otherwise match."""
    if not any(getattr(f, "non_negotiable", False) for f in flags):
        return None
    role = await authority_repo.get_approver_role_by_key(session, GENERAL_COUNSEL_KEY)
    return {
        "approver_role": GENERAL_COUNSEL_KEY,
        "approver_role_id": role.id if role is not None else None,
        "sla_hours": role.default_sla_hours if role is not None else None,
        "required_info": {},
        "approver_source": "non_negotiable",
    }


async def position_approver(session: AsyncSession, flags: list[FlagDTO]) -> dict | None:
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


async def red_line_approver(session: AsyncSession, flags: list[FlagDTO]) -> dict | None:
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


async def escalation_matrix_approver(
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
        playbook_id, clause_type = await flag_rule_context(session, flag)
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


async def resolve_approver(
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
        block_red_line_override,
        non_negotiable_override,
        position_approver,
        red_line_approver,
    ):
        result = await resolver(session, worst_flags)
        if result is not None:
            return result

    result = await escalation_matrix_approver(session, worst_flags, worst_zone, context)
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


# ---------------------------------------------------------------------------
# Per-flag resolution (new; §R3 — "the per-flag approver and floor")
# ---------------------------------------------------------------------------

# Resolvers that are hard overrides -- they set a floor on top of being the
# resolved approver, since the rule they encode ("never below
# general_counsel") must survive even if a later caller tries to combine
# this result with some other, lower-role resolution.
_FLOOR_RESOLVERS = (block_red_line_override, non_negotiable_override)
_NON_FLOOR_RESOLVERS = (position_approver, red_line_approver)


async def resolve_for_flag(
    session: AsyncSession,
    flag: FlagDTO,
    context: dict[str, Any],
) -> Approver:
    """Resolve the approver for a single flag (or a single accepted
    position) — the same chain as ``resolve_approver``, run over one flag
    instead of a worst-zone set, so a per-flag caller (task 3.14's
    ``operations``) doesn't have to fabricate a one-element worst-zone list
    itself.

    The escalation matrix needs a zone to filter on; a single flag's own
    ``zone`` is used, falling back to ``"red"`` (the most conservative
    choice, per this task's fail-safe-on-ambiguity rule) for a flag with no
    zone of its own -- gate.py never reaches its own chain for a None/green
    flag, so this fallback is for callers resolving outside the gate's own
    None/green-skips-routing rule.
    """
    flags = [flag]
    zone = flag.zone or "red"

    for resolver in _FLOOR_RESOLVERS:
        result = await resolver(session, flags)
        if result is not None:
            return Approver(
                role_key=result["approver_role"],
                role_id=result["approver_role_id"],
                sla_hours=result["sla_hours"],
                required_info=result["required_info"],
                source=result["approver_source"],
                floor_role_key=GENERAL_COUNSEL_KEY,
            )

    for resolver in _NON_FLOOR_RESOLVERS:
        result = await resolver(session, flags)
        if result is not None:
            return Approver(
                role_key=result["approver_role"],
                role_id=result["approver_role_id"],
                sla_hours=result["sla_hours"],
                required_info=result["required_info"],
                source=result["approver_source"],
            )

    result = await escalation_matrix_approver(session, flags, zone, context)
    if result is not None:
        return Approver(
            role_key=result["approver_role"],
            role_id=result["approver_role_id"],
            sla_hours=result["sla_hours"],
            required_info=result["required_info"],
            source=result["approver_source"],
        )

    return Approver(
        role_key=None,
        role_id=None,
        sla_hours=None,
        required_info={},
        source="none_configured",
    )


# ---------------------------------------------------------------------------
# dedup_key (new; §R3 — a later migration, task 8.2, reproduces this exact
# formula in raw SQL; a future test asserts the two agree on identical
# fixtures)
# ---------------------------------------------------------------------------


def dedup_key(
    *,
    exception_id: uuid.UUID | str,
    rule_key: str | None,
    red_line_id: uuid.UUID | str | None,
    flag_id: uuid.UUID | str | None,
    clause_key: Any | None,
) -> str:
    """The dedup key for one approval-request row.

    Written with explicit ``is not None`` checks rather than ``or``-chaining
    -- an f-string of ``None`` is the truthy string ``"rl:None"``, so
    ``or``-chaining here would silently produce a wrong key instead of
    falling through. Must stay byte-for-byte equivalent to the SQL this
    task's spec gives (task 8.2's migration backfill uses it verbatim):

        COALESCE(rule_key, 'rl:'||red_line_id, 'flag:'||flag_id, 'exc:'||id)
        || '|' ||
        COALESCE(clause_key::text, CASE WHEN flag_id IS NULL THEN 'exc:'||id ELSE 'contract' END)
    """
    if rule_key is not None:
        head = rule_key
    elif red_line_id is not None:
        head = f"rl:{red_line_id}"
    elif flag_id is not None:
        head = f"flag:{flag_id}"
    else:
        head = f"exc:{exception_id}"

    if clause_key is not None:
        tail = str(clause_key)
    elif flag_id is None:
        tail = f"exc:{exception_id}"
    else:
        tail = "contract"

    return f"{head}|{tail}"
