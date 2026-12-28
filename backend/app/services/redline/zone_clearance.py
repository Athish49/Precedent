"""Shared zone/clearance helpers (export module 3 task), extracted verbatim
from ``app.services.redline.operations.record_decision``'s own final
reconciliation sweep -- a pure move, not a reimplementation, so that both
``record_decision`` (closing out a no-longer-needed gate exception) and
``app.services.export.gate`` (deciding whether an exported redline needs an
*approved* exception before it can ship) agree on exactly what "this flag's
deviation currently reads as clear" means.

Three separate computations live here, because ``record_decision`` itself
never collapses them into one:

1. ``compute_primary_zone`` -- the PRIMARY flag's own effective zone, for a
   redline that sits on a ``RulePosition`` (declared zone combined with the
   *stored*, kept-fresh ``rationale["residual"][rule_key]`` entry, plus the
   "modified edit with no residual entry on a declared-green rung" and
   "modified edit that re-verifies a yellow rung clean" fail-safes/
   overrides). This must read the STORED residual, never recompute it fresh
   via ``compute_residual`` -- a stale *unedited* accept's own stored entry
   is the only thing that is current for an unmodified decision, and a
   fresh recompute would wrongly downgrade a plain accepted green rung that
   merely carries a ``basis="partial"`` semantic red line.
2. ``residual_clearance`` -- a SECONDARY rule's own clearance (or a
   secondary/primary flag resolved against its own ``matched_rule_id``/
   ``position_id`` outside the primary rule's own ladder), recomputed
   fresh via ``compute_residual`` with ``flag=None`` (exactly
   ``record_decision``'s own ``sec_clear`` computation -- see
   ``_rescan_secondary_rules_for_modified``'s and the final reconciliation
   sweep's own calls).
3. ``red_line_clearance`` -- the true ungoverned/position-less path: a
   flag whose own ``red_line_id`` is the only thing to rescan.

``_worse_zone`` is duplicated from ``operations.py`` (itself a duplicate of
``residual._worse``) rather than imported -- both of those are private to
modules this task does not own; see either's own docstring for why a tiny,
self-contained zone-ranking helper is copied rather than imported throughout
this codebase.
"""

from __future__ import annotations

from typing import Any

from app.services.redline import residual as residual_module

_ZONE_RANK = {"green": 0, "yellow": 1, "red": 2}


def _worse_zone(a: str | None, b: str | None) -> str | None:
    if a is None:
        return b
    if b is None:
        return a
    return a if _ZONE_RANK.get(a, 0) >= _ZONE_RANK.get(b, 0) else b


def compute_primary_zone(
    declared_zone: str | None,
    residual_zone: str | None,
    *,
    modified: bool,
) -> tuple[str | None, str | None, str | None]:
    """Returns ``(effective_zone, primary_effective_zone,
    residual_zone_after_failsafe)``, exactly as ``record_decision`` computes
    them inline (its own comments, byte for byte): *effective_zone* is what
    an exception row's own ``zone`` column would be overridden to
    (``zone_override`` in ``_create_exception_for_acceptance``);
    *primary_effective_zone* is what the final reconciliation sweep's own
    ``primary_clear = (primary_effective_zone == "green")`` check reads --
    the two differ only for the "a yellow rung's edited text re-verifies
    clean" override, which must never retroactively change what the
    exception row itself would be opened/updated with.
    *residual_zone_after_failsafe* is *residual_zone* with the
    "modified, no residual entry, declared green" fail-safe already applied
    -- callers whose own branch logic (e.g. "is this still a plain yellow
    rung needing an exception at all") depends on that mutated value, not
    the raw stored one, must use this, not *residual_zone* itself.

    *modified* is ``outcome == "modified"`` at decision time, or (for a
    caller reconstructing this later, e.g. the export gate) ``bool(
    redline.rationale.get("edit_history"))`` -- both name the same fact:
    this redline's current text was reached via at least one reviewer edit,
    not merely by accepting/toggling/refining between whole, unedited rungs.
    """
    if modified and residual_zone is None and declared_zone == "green":
        # Found during record_decision's own review: a GREEN declared rung
        # with no residual entry at all must not read as "nothing to do" on
        # an edited decision -- nothing here confirms the edit is safe.
        residual_zone = "yellow"

    effective_zone = _worse_zone(declared_zone, residual_zone)
    primary_effective_zone = effective_zone

    if declared_zone == "yellow" and residual_zone == "green" and modified:
        # An EDIT that re-verifies clean against a yellow rung's own red
        # lines/breaching-value checks is a positive, just-computed
        # confirmation -- unlike the same (declared=yellow, residual=green)
        # combination reached WITHOUT an edit, which can only be a stale or
        # synthetic residual entry (D8's own suspend-never-withdraw stands
        # for that case; see `record_decision`'s own comment).
        primary_effective_zone = "green"

    return effective_zone, primary_effective_zone, residual_zone


def residual_clearance(rule: Any | None, position: Any | None, final_text: str) -> tuple[bool, str]:
    """A rule/position's own fresh clearance against *final_text*, with no
    flag supplied (``flag=None``) -- exactly ``record_decision``'s own
    ``sec_clear``/``_rescan_secondary_rules_for_modified`` computation: a
    ``basis="partial"`` (unassessed semantic red line) residual is never a
    positive clearance, even when its own ``zone`` happens to read
    ``"green"``.

    Returns ``(is_clear, zone)``; *zone* falls back to *position*'s own
    declared zone (or ``"red"``) when `compute_residual` itself returns
    ``None`` (no rule at all).
    """
    result = residual_module.compute_residual(rule, position, None, final_text)
    if result is None:
        return False, (getattr(position, "zone", None) or "red")
    is_clear = result["zone"] == "green" and result.get("basis") != "partial"
    return is_clear, result["zone"]


def red_line_clearance(red_line: Any | None, final_text: str) -> bool:
    """A position-less flag's own single red line, deterministically
    rescanned against *final_text* -- exactly ``record_decision``'s own
    ``elif outcome == "modified" and position is None ...`` branch and its
    final-sweep equivalent (``not residual.red_line_requires_approval(...)``).
    """
    return not residual_module.red_line_requires_approval(red_line, final_text)
