"""Playbook resolution engine (task 4.2; ``playbook_plan.md`` section 5.1).

``resolve(session, contract_type, party_role, paper_origin, context)`` selects
every playbook that applies to a deal's facts — the company baseline, the
matching agreement playbook, and any regulatory overlays whose context
condition matches — pins each one's current (published) version, and merges
their rules into one list keyed by ``rule_key``. The highest-precedence
playbook wins per key; ties are broken deterministically by playbook ``key``.

Layer selection (section 5.1, steps 1-3):
  1. Base: every active playbook with ``layer == "base"``. There is exactly
     one in the seeded data (``halcyon-baseline``), but nothing here assumes
     that; any number of active base playbooks are all selected.
  2. Agreement: active playbooks with ``layer == "agreement"`` whose
     ``practice_area`` equals *contract_type*, whose ``party_role`` matches
     *party_role*, and whose ``paper_scope`` matches *paper_origin*.
  3. Overlay: active playbooks with ``layer == "overlay"`` whose
     ``applies_when`` matches *context*. The plan's section 5.1 text names
     only ``applies_when`` as the overlay filter (unlike step 2's three-part
     test for agreement playbooks), so overlay selection here deliberately
     does not also filter on ``party_role``/``paper_scope`` — see this task's
     report for that judgment call.

"Party role matches" / "paper scope matches" (not spelled out further by the
plan) are read the same way the seed data's own values imply: a playbook's
``party_role == "mutual"`` or ``paper_scope == "both"`` is a wildcard that
matches any input; otherwise the values must be equal. This is this module's
other judgment call — see the task report.

Precedence convention (section 7.1): base 10, agreement 20, overlay 30. A
rule's precedence is its *playbook's* precedence, not any property of the
rule itself. Playbooks are processed highest-precedence-first; equal
precedence is broken by playbook ``key`` ascending, never by DB or dict
iteration order, so repeated resolutions of the same facts always merge the
same way (section 5.1 step 5: "sort ties deterministically by playbook key").

Rule-level ``applies_when`` (step 6) is evaluated after the merge order is
fixed, dropping any winning rule whose own context condition does not match
— it does not make a dropped rule's key available to a lower-precedence
playbook's rule with the same key.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.playbook import Playbook
from app.db.repositories import playbook_repo
from app.schemas.playbook import ContextNotice, ResolvedRule, ResolveResponse

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Pure predicates
# ---------------------------------------------------------------------------


def matches(condition: dict[str, Any] | None, context: dict[str, Any] | None) -> bool:
    """Does *context* satisfy *condition*?

    ``playbook_plan.md`` section 3.11: "A condition (``applies_when``,
    ``conditions``, ``context_overrides``) is a JSON object mapping a
    dimension key to the list of values it matches. All keys must match. An
    empty or null condition always matches." For example ``{"regimes":
    ["hipaa"]}`` matches a context carrying ``"regimes": ["hipaa", "gdpr"]``.

    A context value may be a single scalar (most dimensions, e.g.
    ``deal_value_band``) or a list (the multi-value ``regimes`` dimension);
    either way this matches when at least one of the context's values for
    that key is among the condition's allowed values.
    """
    if not condition:
        return True
    context = context or {}
    for key, allowed in condition.items():
        allowed_values = allowed if isinstance(allowed, (list, tuple, set)) else [allowed]
        if key not in context or context[key] is None:
            return False
        actual = context[key]
        actual_values = actual if isinstance(actual, (list, tuple, set)) else [actual]
        if not any(value in allowed_values for value in actual_values):
            return False
    return True


def _match_with_missing_keys(
    condition: dict[str, Any] | None, context: dict[str, Any] | None
) -> tuple[bool, list[str]]:
    """Like :func:`matches`, but tells a missing context key apart from a
    present-but-non-matching one (task 2.1 / C9).

    A key the deal's *context* never supplies is unknown, not a mismatch —
    treating it as a silent "does not apply" (the old behaviour) can drop a
    rule's whole coverage just because nobody recorded that one fact yet.
    This still fails closed: it does not count a missing key as a match,
    it keeps the rule and reports the key as missing so the caller can
    flag it, while a key that *is* present and genuinely does not satisfy
    the condition still means "does not match" exactly as before.

    Returns ``(matches, missing_keys)``. ``matches`` is ``True`` iff no
    present key failed the comparison (missing keys never fail it alone).
    Only used for rule-level ``applies_when`` in :func:`resolve` today —
    overlay-playbook selection and other callers keep using :func:`matches`
    unchanged, since fail-open there would mean an overlay applies to every
    deal regardless of missing context, which is a different (and much
    larger) behaviour change than this task covers.
    """
    if not condition:
        return True, []
    context = context or {}
    missing_keys: list[str] = []
    ok = True
    for key, allowed in condition.items():
        allowed_values = allowed if isinstance(allowed, (list, tuple, set)) else [allowed]
        if key not in context or context[key] is None:
            missing_keys.append(key)
            continue
        actual = context[key]
        actual_values = actual if isinstance(actual, (list, tuple, set)) else [actual]
        if not any(value in allowed_values for value in actual_values):
            ok = False
    return ok, missing_keys


# ---------------------------------------------------------------------------
# Overlay stricter-or-equal guard (task 2.6 / N14)
# ---------------------------------------------------------------------------

_ZONE_STRICTNESS: dict[str, int] = {"green": 0, "yellow": 1, "red": 2}


def _zone_strictness(zone: str | None) -> int:
    """Higher is stricter. An unset or unrecognised zone is treated as the
    strictest (red) -- the same fail-safe convention the evaluator itself
    uses for a missing ``default_zone`` -- so a candidate rule can never be
    judged "looser" just because it left this blank."""
    return _ZONE_STRICTNESS.get(zone, _ZONE_STRICTNESS["red"])


def _stricter_numeric_limit(direction: str | None, mine: Any, theirs: Any) -> Any:
    """The stricter of two parameter limits along one axis (``green_limit``
    or ``yellow_limit``), or ``None`` when there is nothing stricter to
    adopt: nothing comparable on *theirs*, or *mine* is already at least as
    strict. Only plain numbers are compared -- a non-numeric or missing
    limit on *theirs* is left alone rather than guessed at; a missing limit
    on *mine* while *theirs* has one is always "theirs is stricter" (no
    limit at all is looser than having one)."""
    if not isinstance(theirs, (int, float)) or isinstance(theirs, bool):
        return None
    if not isinstance(mine, (int, float)) or isinstance(mine, bool):
        return theirs
    stricter = max(mine, theirs) if direction == "higher_is_better" else min(mine, theirs)
    return stricter if stricter != mine else None


def merge_rule_strictness(winning: ResolvedRule, candidate: Any) -> tuple[ResolvedRule, list[str]]:
    """When *winning* (already merged, from the higher-precedence playbook)
    shares a ``rule_key`` with *candidate* (a lower-precedence playbook's
    rule for the same key that would otherwise simply be discarded), an
    overlay that is looser on some axis must never silently replace a
    stricter baseline or agreement value -- a reviewer should never get a
    weaker check just because a regulatory overlay happened to also define
    the same rule_key without repeating every constraint. This compares
    strictness per axis (never an all-or-nothing reject) and returns a copy
    of *winning* with every axis where *candidate* was stricter upgraded to
    *candidate*'s value, plus the list of axis names that were tightened
    (empty when *winning* was already at least as strict everywhere, which
    is expected to be the common case).

    Axes compared: red-line count (more red lines catches more deviations),
    ``negotiable`` (``False`` is stricter), ``required`` (``True`` is
    stricter), ``default_zone`` (higher zone rank is stricter), and each
    parameter shared by both rules' ``key`` (the stricter ``green_limit``/
    ``yellow_limit`` per that parameter's own ``direction``).

    A publish-time version of this same check -- rejecting a looser overlay
    outright at authoring time instead of silently tightening it here --
    belongs to the Playbook authoring/publish stream (not implemented in
    this function; this only protects what ``resolve()`` hands to the
    analysis pipeline for one deal's resolution, not the playbook content
    itself).
    """
    updates: dict[str, Any] = {}
    tightened: list[str] = []

    winning_red_lines = winning.red_lines or []
    candidate_red_lines = getattr(candidate, "red_lines", None) or []
    if len(candidate_red_lines) > len(winning_red_lines):
        updates["red_lines"] = list(candidate_red_lines)
        tightened.append("red_lines")

    if getattr(candidate, "negotiable", None) is False and winning.negotiable is not False:
        updates["negotiable"] = False
        tightened.append("negotiable")
        # A non-negotiable rule carries no fallback positions to offer (U7,
        # task 8.6, mirrored at write time in
        # ``playbook/versions.py::_validate_position_write``): downgrading
        # ``negotiable`` here must not leave stale ``fallback`` rows behind
        # for the ladder walk (``redline/ladder.py``) to still offer.
        winning_positions = winning.positions or []
        if any(p.kind == "fallback" for p in winning_positions):
            updates["positions"] = [p for p in winning_positions if p.kind != "fallback"]
            tightened.append("positions")

    if getattr(candidate, "required", None) and not winning.required:
        updates["required"] = True
        tightened.append("required")

    candidate_zone = getattr(candidate, "default_zone", None)
    if _zone_strictness(candidate_zone) > _zone_strictness(winning.default_zone):
        updates["default_zone"] = candidate_zone
        tightened.append("default_zone")

    candidate_params_by_key = {
        p.key: p for p in (getattr(candidate, "parameters", None) or []) if getattr(p, "key", None)
    }
    if candidate_params_by_key and winning.parameters:
        new_parameters = list(winning.parameters)
        params_changed = False
        for i, param in enumerate(new_parameters):
            other = candidate_params_by_key.get(param.key)
            if other is None:
                continue
            param_updates: dict[str, Any] = {}
            for limit_field in ("green_limit", "yellow_limit"):
                stricter = _stricter_numeric_limit(
                    param.direction, getattr(param, limit_field), getattr(other, limit_field)
                )
                if stricter is not None:
                    param_updates[limit_field] = stricter
            if param_updates:
                new_parameters[i] = param.model_copy(update=param_updates)
                params_changed = True
        if params_changed:
            updates["parameters"] = new_parameters
            tightened.append("parameters")

    if not updates:
        return winning, []
    return winning.model_copy(update=updates), tightened


def _party_role_matches(playbook_party_role: str, party_role: str) -> bool:
    """``mutual`` is a wildcard; otherwise the roles must be equal."""
    return playbook_party_role == "mutual" or playbook_party_role == party_role


def _paper_scope_matches(playbook_paper_scope: str, paper_origin: str) -> bool:
    """``both`` is a wildcard; otherwise the scope must equal the origin."""
    return playbook_paper_scope == "both" or playbook_paper_scope == paper_origin


# ---------------------------------------------------------------------------
# Layer selection
# ---------------------------------------------------------------------------


def _select_applicable_playbooks(
    playbooks: list[Playbook],
    contract_type: str,
    party_role: str,
    paper_origin: str,
    context: dict[str, Any],
) -> list[Playbook]:
    """Return every active base, matching agreement, and matching overlay
    playbook, sorted highest-precedence-first with ties broken by ``key``.
    """
    active = [pb for pb in playbooks if pb.status == "active"]

    base = [pb for pb in active if pb.layer == "base"]
    agreement = [
        pb
        for pb in active
        if pb.layer == "agreement"
        and pb.practice_area == contract_type
        and _party_role_matches(pb.party_role, party_role)
        and _paper_scope_matches(pb.paper_scope, paper_origin)
    ]
    overlay = [
        pb for pb in active if pb.layer == "overlay" and matches(pb.applies_when, context)
    ]

    applicable = [*base, *agreement, *overlay]
    applicable.sort(key=lambda pb: (-pb.precedence, pb.key or ""))
    return applicable


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


async def resolve(
    session: AsyncSession,
    contract_type: str,
    party_role: str,
    paper_origin: str,
    context: dict[str, Any] | None = None,
) -> ResolveResponse:
    """Resolve and merge every applicable playbook for one deal's facts.

    ``playbook_plan.md`` section 5.1. Unknown *contract_type* (no agreement
    playbook's ``practice_area`` matches) still returns the baseline
    playbook's rules — never zero rules — because step 1 selects the base
    playbook unconditionally.
    """
    context = context or {}

    all_playbooks = await playbook_repo.list_playbooks(session)
    applicable = _select_applicable_playbooks(
        all_playbooks, contract_type, party_role, paper_origin, context
    )

    merged: dict[str, ResolvedRule] = {}
    # Every rule_key already owned by a higher-precedence (or tie-break-
    # earlier) playbook, whether or not its winning rule survived the
    # applies_when check. Kept separate from ``merged`` so a winner dropped
    # at step 6 still blocks lower-precedence rules with the same key
    # (section 5.1: merge by precedence at step 5, THEN filter at step 6).
    claimed_keys: set[str] = set()
    pinned_version_ids: list[uuid.UUID] = []
    applied_playbook_keys: list[str] = []
    context_notices: list[ContextNotice] = []

    for pb in applicable:
        version_id = pb.current_version_id
        if version_id is None:
            # Selected, but has no published version to pull rules from.
            continue

        pinned_version_ids.append(version_id)
        applied_playbook_keys.append(pb.key or str(pb.id))

        version = await playbook_repo.get_version(session, version_id)
        source_version = version.version if version is not None else ""

        rules = await playbook_repo.get_rules_with_children(session, version_id)
        for rule in rules:
            rule_key = rule.rule_key or str(rule.id)
            if rule_key in claimed_keys:
                # Step 5: a higher-precedence (or tie-break-earlier) playbook
                # already owns this rule_key — regardless of whether its rule
                # was then dropped by applies_when below. Task 2.6 / N14: the
                # winning rule may still be *looser* than this lower-
                # precedence candidate on some axis (e.g. an overlay that
                # repeats a baseline rule_key without repeating its red
                # lines) — never let that silently weaken the check.
                winner = merged.get(rule_key)
                if winner is not None:
                    tightened_rule, tightened_axes = merge_rule_strictness(winner, rule)
                    if tightened_axes:
                        merged[rule_key] = tightened_rule
                        logger.warning(
                            "playbook.routing.overlay_looser_than_candidate rule_key=%s "
                            "winning_playbook=%s candidate_playbook=%s axes=%s",
                            rule_key,
                            winner.source_playbook_name,
                            pb.name,
                            tightened_axes,
                        )
                continue
            claimed_keys.add(rule_key)
            rule_matches, missing_keys = _match_with_missing_keys(rule.applies_when, context)
            if not rule_matches:
                # Step 6: the winning rule does not apply to this deal (a
                # context key it names is present and genuinely does not
                # satisfy the condition). The key stays claimed, so no
                # lower-precedence playbook's rule with the same key can
                # backfill it.
                continue
            if missing_keys:
                # Task 2.1 / C9: a key the rule names is simply unknown for
                # this deal, not a mismatch — keep the rule (fail-closed:
                # never silently lose coverage) and record it instead of
                # dropping the rule with no trace.
                context_notices.append(ContextNotice(rule_key=rule_key, missing_keys=missing_keys))
            # Attach provenance as plain attributes before validating —
            # these are exactly the extra fields ResolvedRule needs beyond
            # what PlaybookRule's own columns and get_rules_with_children's
            # attached child lists already provide. All negotiating language
            # comes from those child lists (positions / red_lines); the rule
            # row itself carries none.
            rule.source_playbook_id = pb.id
            rule.source_playbook_name = pb.name
            rule.source_version = source_version
            merged[rule_key] = ResolvedRule.model_validate(rule)

    resolved_rules = sorted(merged.values(), key=lambda r: r.rule_key or "")

    return ResolveResponse(
        contract_type=contract_type,
        party_role=party_role,
        paper_origin=paper_origin,
        rules=resolved_rules,
        pinned_version_ids=pinned_version_ids,
        applied_playbook_keys=applied_playbook_keys,
        context_notices=context_notices,
    )


# ---------------------------------------------------------------------------
# Pinned resolution (task 8.1 / U5)
# ---------------------------------------------------------------------------


async def resolve_pinned(
    session: AsyncSession,
    version_ids: list[uuid.UUID],
    context: dict[str, Any] | None = None,
) -> ResolveResponse:
    """Resolve and merge rules from exactly the given playbook versions.

    Same merge as :func:`resolve` (precedence order, tie-break by playbook
    ``key``, step-5/6 claim-then-filter, ``merge_rule_strictness`` for a
    looser lower-precedence candidate, ``context_notices`` for a rule kept
    despite missing context) but *version_ids* is the complete input — each
    playbook's ``current_version_id`` is never consulted, so a playbook that
    has since published a newer version does not change the result. This
    reproduces an earlier ``resolve()`` call's resolution byte for byte from
    its own ``ResolveResponse.pinned_version_ids``.

    *contract_type*, *party_role* and *paper_origin* are not given here —
    the caller already knows which versions apply, so there is nothing to
    select — and are reported as empty strings rather than guessed (plan
    §0.10's fail-safe convention: leave unknown rather than invent).
    """
    context = context or {}

    # Pair each version with its owning playbook up front so the merge
    # loop below can sort and tie-break exactly as resolve() does, without
    # trusting pb.current_version_id at all.
    ordered: list[tuple[Playbook, uuid.UUID, str]] = []
    for version_id in version_ids:
        version = await playbook_repo.get_version(session, version_id)
        if version is None:
            continue
        pb = await playbook_repo.get_playbook(session, version.playbook_id)
        if pb is None:
            continue
        ordered.append((pb, version_id, version.version))
    ordered.sort(key=lambda item: (-item[0].precedence, item[0].key or ""))

    merged: dict[str, ResolvedRule] = {}
    claimed_keys: set[str] = set()
    pinned_version_ids: list[uuid.UUID] = []
    applied_playbook_keys: list[str] = []
    context_notices: list[ContextNotice] = []

    for pb, version_id, source_version in ordered:
        pinned_version_ids.append(version_id)
        applied_playbook_keys.append(pb.key or str(pb.id))

        rules = await playbook_repo.get_rules_with_children(session, version_id)
        for rule in rules:
            rule_key = rule.rule_key or str(rule.id)
            if rule_key in claimed_keys:
                winner = merged.get(rule_key)
                if winner is not None:
                    tightened_rule, tightened_axes = merge_rule_strictness(winner, rule)
                    if tightened_axes:
                        merged[rule_key] = tightened_rule
                        logger.warning(
                            "playbook.routing.overlay_looser_than_candidate rule_key=%s "
                            "winning_playbook=%s candidate_playbook=%s axes=%s",
                            rule_key,
                            winner.source_playbook_name,
                            pb.name,
                            tightened_axes,
                        )
                continue
            claimed_keys.add(rule_key)
            rule_matches, missing_keys = _match_with_missing_keys(rule.applies_when, context)
            if not rule_matches:
                continue
            if missing_keys:
                context_notices.append(ContextNotice(rule_key=rule_key, missing_keys=missing_keys))
            rule.source_playbook_id = pb.id
            rule.source_playbook_name = pb.name
            rule.source_version = source_version
            merged[rule_key] = ResolvedRule.model_validate(rule)

    resolved_rules = sorted(merged.values(), key=lambda r: r.rule_key or "")

    return ResolveResponse(
        contract_type="",
        party_role="",
        paper_origin="",
        rules=resolved_rules,
        pinned_version_ids=pinned_version_ids,
        applied_playbook_keys=applied_playbook_keys,
        context_notices=context_notices,
    )


# ---------------------------------------------------------------------------
# Offerable positions (task 8.1 / U5)
# ---------------------------------------------------------------------------


def offerable_positions(
    rule: ResolvedRule | None, context: dict[str, Any] | None
) -> list[tuple[Any, list[str]]]:
    """Every position on *rule* that is not ruled out by *context*, paired
    with the context keys its ``conditions`` named but *context* never
    supplied.

    Wraps :func:`_match_with_missing_keys` the same fail-closed way
    :func:`resolve` treats a rule's ``applies_when``: a position whose
    conditions name a key the deal's context never set is kept (not
    silently dropped the way ``select_offered_positions`` in
    ``redline/ladder.py`` drops it via plain :func:`matches`), with the
    missing keys reported so the caller can decide whether to hold it for
    human review. Returns positions in the rule's own order — preferred,
    fallback and acceptable_variant alike; narrowing to the negotiation
    ladder (``kind``/``rung``) is the caller's job, same as
    ``select_offered_positions``.
    """
    if rule is None:
        return []
    offerable: list[tuple[Any, list[str]]] = []
    for position in rule.positions:
        ok, missing_keys = _match_with_missing_keys(
            getattr(position, "conditions", None), context
        )
        if ok:
            offerable.append((position, missing_keys))
    return offerable


# ---------------------------------------------------------------------------
# Back-compat helper for clause-type-keyed callers that still haven't been
# rewritten to use rule_key/issue-level matching directly (contract_analysis
# Layer 1 already has; the redline-generation call sites use rule_for_flag
# below, falling back to this only for flags with no rule_key at all):
# converts the new per-rule_key list into the old per-clause_type dict shape.
# ---------------------------------------------------------------------------


def rules_by_clause_type(resolved: ResolveResponse) -> dict[str, ResolvedRule]:
    """Collapse ``resolved.rules`` to one rule per ``clause_type``.

    Several distinct ``rule_key``s can share a ``clause_type`` (a clause
    family usually has several negotiated issues), so this necessarily loses
    information the old identity-routed model never had to represent. The
    first rule encountered for a clause_type wins; ``resolved.rules`` is
    already in deterministic (rule_key-sorted) order, so this is stable
    across calls with the same inputs.
    """
    out: dict[str, ResolvedRule] = {}
    for rule in resolved.rules:
        out.setdefault(rule.clause_type, rule)
    return out


def rules_by_rule_key(resolved: ResolveResponse) -> dict[str, ResolvedRule]:
    """Index ``resolved.rules`` by ``rule_key`` (unique after the merge)."""
    return {rule.rule_key: rule for rule in resolved.rules if rule.rule_key}


def rule_for_flag(
    flag_rule_key: str | None,
    clause_type: str,
    by_rule_key: dict[str, ResolvedRule],
    by_clause_type: dict[str, ResolvedRule],
) -> ResolvedRule | None:
    """The resolved rule whose ladder a flag's redline should use.

    A flag that carries a ``rule_key`` was produced by that specific rule, so
    its ladder (positions / fallbacks / objections) and its decision-event
    provenance must come from that rule — never from whichever rule in the
    same clause family happens to sort first in ``rules_by_clause_type``.
    If that rule_key is not in the resolved set (e.g. dropped by its
    ``applies_when``), the result is ``None`` (free-form path) rather than a
    clause-type guess, which would reintroduce the wrong-ladder bug.

    Only flags with no ``rule_key`` at all — free-standing quality flags,
    and global/playbook-scope red-line flags that are not tied to a single
    rule — fall back to the legacy clause-type lookup, since there is no
    more specific rule identity to go on.
    """
    if flag_rule_key:
        return by_rule_key.get(flag_rule_key)
    return by_clause_type.get(clause_type)
