"""Pure helpers for walking a resolved rule's position ladder.

Task 4.6 (``playbook_implementation.md``); semantics from
``playbook_plan.md`` section 5.4 ("Redlines and negotiation"): the preferred
redline uses rung 0; alternatives are the rule's fallback rungs, in order,
filtered by ``conditions``; the model adapts defined terms but does not
invent positions; the counterparty comment draws on the matching
objection's ``response``.

Kept separate from ``llm_call.py``/``persist.py``/``operations.py`` so each
piece (which rungs are offered, how the model's output is reconciled
against them, which objection is the best match) is unit-testable on its
own, without a mocked LLM gateway or DB session.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.core.llm.schemas.redline import AlternativeProposal
from app.schemas.playbook import ResolvedRule, RuleObjectionResponse, RulePositionResponse
from app.services.playbook.routing import matches

PREFERRED_POSITION = "preferred"
_FALLBACK_PREFIX = "fallback_"

# Task 6.1 / N11, D1: zones offerable under each stance. Red is never in
# either set -- it is excluded unconditionally, regardless of stance (it was
# never actually filtered by zone before this task; this is the fix). An
# unrecognised or missing stance_mode defaults to the "balanced" set (never
# "no restriction at all") -- the fail-safe direction is to never offer red,
# even for a caller that hasn't been updated to pass a real stance_mode yet.
_STANCE_ZONES: dict[str, frozenset[str]] = {
    "firm": frozenset({"green"}),
    "balanced": frozenset({"green", "yellow"}),
    "light": frozenset({"green", "yellow"}),
}


def position_label(rung: int | None) -> str:
    """The ``redline.position`` string for a rung: 0/None -> 'preferred', n -> 'fallback_n'.

    Matches the widened ``ck_redline_position`` check (migration 012):
    ``position = 'preferred' OR position ~ '^fallback_[0-9]+$'``.
    """
    if rung is None or rung == 0:
        return PREFERRED_POSITION
    return f"{_FALLBACK_PREFIX}{rung}"


def rung_from_position(position: str) -> int:
    """Inverse of ``position_label``. Raises ``ValueError`` for anything else,
    including the old bare literal ``"fallback"`` — that string is exactly
    the bug task 4.6 fixes; nothing should write it again."""
    if position == PREFERRED_POSITION:
        return 0
    if position.startswith(_FALLBACK_PREFIX):
        suffix = position[len(_FALLBACK_PREFIX) :]
        if suffix.isdigit():
            return int(suffix)
    raise ValueError(f"Not a recognised redline position: {position!r}")


@dataclass
class LadderSelection:
    """Result of :func:`select_offered_positions`.

    ``hold_reason`` is set, and ``offered`` is always empty, exactly when
    the ladder must be held at the preferred (rung 0) position instead of
    offering any concession (plan §B2 C1):

    - ``"non_negotiable"``: ``rule.negotiable is False`` or the flag itself
      is ``non_negotiable`` — the firm never moves off rung 0 for this
      issue, full stop.
    - ``"no_offerable_rung"``: a rule matched but, after filtering by
      ``conditions`` and by the clause's own matched rung (C3), there is
      nothing left to offer — not the same as "no rule matched at all"
      (``rule is None``), which is the free-form path and carries no
      ``hold_reason``.
    """

    preferred: RulePositionResponse | None
    offered: list[RulePositionResponse] = field(default_factory=list)
    hold_reason: str | None = None
    # Task 6.1 / N11, D1/step 3: fallback rungs that are strictly better
    # than *matched_position_id*, conditions-matched and negotiable (i.e.
    # true candidates), but hidden purely by the active stance's zone
    # policy -- today this is only ever yellow-zone rungs under "firm"
    # (balanced/light already allow yellow, and red is never a candidate
    # regardless of stance). Never includes a red-zone position. Callers
    # (``generate.py``'s ``ladder.withheld_rungs`` call,
    # ``operations.toggle_fallback``) use this to record
    # ``rationale.withheld_rungs`` with ``reason="stance"`` and to let a
    # confirmed manual toggle still reach one of these rungs.
    stance_hidden: list[RulePositionResponse] = field(default_factory=list)
    # Task 6.1 / D4: the rung this redline should actually *open* at.
    # Equal to ``preferred`` (rung 0) for every stance except light, where
    # it is the most-conceding offerable GREEN rung when one exists (D4),
    # else ``preferred`` itself. NOT currently wired into
    # ``generate.py``/``persist.py`` (persist.py is not owned by this task
    # and hard-codes ``position="preferred"``/``position_id=preferred_position.id``
    # for the rung a redline opens at) -- see this task's final report.
    # Exposed here so the ladder-level selection logic is correct and
    # independently testable; `.offered` is deliberately NOT trimmed by
    # this choice (it still lists every offerable rung, including the one
    # `.opening` points at), so nothing downstream silently loses a rung
    # because of a half-wired feature.
    opening: RulePositionResponse | None = None


def select_offered_positions(
    rule: ResolvedRule | None,
    context: dict | None,
    *,
    matched_position_id: uuid.UUID | None = None,
    non_negotiable: bool = False,
    stance_mode: str | None = None,
) -> LadderSelection:
    """Return the ladder selection for *rule*.

    The preferred position is the rung-0 (``kind == "preferred"``) row.
    Candidate fallback positions are every ``kind == "fallback"`` row whose
    ``conditions`` match *context* (``matches()`` — same semantics task 4.2
    uses for a rule's own ``applies_when``: playbook_plan.md section 3.11),
    sorted by ``rung`` ascending ("alternatives ... in rung order", task 4.6
    item 1). ``acceptable_variant`` rows and any fallback with no ``rung``
    are never candidates — they are not part of the concession ladder a
    redline steps through.

    Two further cuts (plan §B2 C1/C3), applied in this order:

    1. If ``rule.negotiable is False`` or *non_negotiable* is true, nothing
       is offered at all: ``LadderSelection(preferred, [], "non_negotiable")``.
    2. Otherwise, *matched_position_id* — the rung this clause's own flag
       was matched at (``flag.position_id``), if any — drops every
       candidate rung at or beyond it. S3 only ever offers something
       strictly better than what the counterparty already has (C3): a
       clause already at rung 2 is offered rung 1 and the preferred
       position, never rung 2 or 3. When *matched_position_id* does not
       resolve to a position on this rule (not found, or no ``rung``), no
       rung-based cut is applied — fail-safe means offering too little is
       the wrong failure mode here just as much as offering too much, but
       an unresolvable id is treated as "unknown, don't cut" rather than
       risked silently emptying the ladder.

    If a rule matched (*rule* is not ``None``) and no candidate survives
    either cut, ``hold_reason`` is ``"no_offerable_rung"`` — including the
    case where *matched_position_id* is rung 0 itself (a green flag already
    at the preferred position has nothing better to offer).

    Task 6.1 / N11, D1-D4: a third cut, by zone, applied after the two
    above (never reinstating anything either of them dropped):

    - Firm stance only offers GREEN-zone rungs; balanced/light offer GREEN
      and YELLOW. RED is never offerable, under any stance, full stop --
      unconditionally excluded by the same allow-list, not by a
      stance-specific branch. *stance_mode* of ``None`` (an old caller
      that hasn't been updated, or a direct unit test) defaults to the
      "balanced" zone set rather than skipping this cut entirely — never
      offering red is the fail-safe default, not something an unspecified
      stance opts out of.
    - Every rung this cut removes that would otherwise have been offered
      (conditions-matched, negotiable, strictly better than
      *matched_position_id*) is recorded in ``.stance_hidden`` — today
      only ever a yellow-zone rung under firm, since balanced/light don't
      hide anything this way and red was never a candidate. ``.offered``
      and ``hold_reason`` reflect this cut exactly as they do the two
      above (a rule matched but everything left was stance-hidden still
      reads as ``hold_reason="no_offerable_rung"``, same single value as
      every other kind of emptiness — ``operations.toggle_fallback`` is
      what actually lets a caller step into a ``.stance_hidden`` rung
      later, with an explicit confirmation).
    - D4: ``.opening`` is ``preferred`` (rung 0) for every stance except
      light, where it is instead the most-conceding (highest ``rung``)
      offerable GREEN rung, when at least one exists; with none, light
      falls back to ``preferred`` exactly like every other stance. This
      does not remove that rung from ``.offered`` (see ``.opening``'s own
      docstring on ``LadderSelection`` for why).
    """
    if rule is None:
        return LadderSelection(None, [])

    preferred = next((p for p in rule.positions if p.kind == "preferred"), None)
    fallbacks = [
        p
        for p in rule.positions
        if p.kind == "fallback" and p.rung is not None and matches(p.conditions, context)
    ]
    fallbacks.sort(key=lambda p: p.rung)  # type: ignore[arg-type,return-value]

    # getattr, not rule.negotiable: some callers (tests, and any future
    # duck-typed rule) construct a rule object without this attribute at
    # all; absent is not the same as explicitly False, so it defaults to
    # negotiable rather than raising.
    if getattr(rule, "negotiable", None) is False or non_negotiable:
        return LadderSelection(preferred, [], "non_negotiable", opening=preferred)

    if matched_position_id is not None:
        matched = next((p for p in rule.positions if p.id == matched_position_id), None)
        matched_rung = matched.rung if matched is not None else None
        if matched_rung is not None:
            fallbacks = [p for p in fallbacks if p.rung < matched_rung]  # type: ignore[operator]

    # D1: zone cut. Allow-list, not a blocklist -- a zone this map doesn't
    # name (red, or anything unexpected) is never offerable under any
    # stance, with no special-casing needed to keep it that way.
    allowed_zones = _STANCE_ZONES.get(stance_mode, _STANCE_ZONES["balanced"])
    stance_hidden = [p for p in fallbacks if p.zone == "yellow" and "yellow" not in allowed_zones]
    fallbacks = [p for p in fallbacks if p.zone in allowed_zones]

    # D4: light opens at the most-conceding offerable green rung, if any.
    opening = preferred
    if stance_mode == "light":
        green_candidates = [p for p in fallbacks if p.zone == "green"]
        if green_candidates:
            opening = max(green_candidates, key=lambda p: p.rung)  # type: ignore[arg-type,return-value]

    hold_reason = "no_offerable_rung" if not fallbacks else None
    return LadderSelection(preferred, fallbacks, hold_reason, stance_hidden, opening)


def preferred_position(rule: ResolvedRule | None) -> RulePositionResponse | None:
    """The rule's own rung-0 position row: ``kind == "preferred"`` if there
    is one, otherwise any position at ``rung == 0``, otherwise ``None``
    (including for a missing *rule*). Shared base for ``rung0_language``
    (which just reads ``.language`` off this) and ``deterministic_explanation``.
    """
    if rule is None:
        return None
    for position in rule.positions:
        if position.kind == PREFERRED_POSITION:
            return position
    for position in rule.positions:
        if position.rung == 0:
            return position
    return None


def rung0_language(rule: ResolvedRule | None) -> str | None:
    """The rule's preferred-position language, from its ``rule_position`` rows.

    Returns the ``kind == "preferred"`` position's language if there is one,
    otherwise the language of any position at ``rung == 0``, otherwise
    ``None``. That includes a missing rule. This is the only source of
    "playbook preferred language" since migration 015 dropped the legacy
    flat column. It is shared by redline generation (review pipeline and
    redlines API) and drafting.
    """
    position = preferred_position(rule)
    return position.language if position is not None else None


def _first_sentence(text: str | None) -> str | None:
    """The first sentence of *text* — up to and including the first
    ``.``/``!``/``?`` followed by whitespace or end-of-string — or *text*
    itself with a trailing period added if it has none. ``None`` in,
    ``None`` out (also for an all-whitespace string).
    """
    if not text:
        return None
    stripped = text.strip()
    if not stripped:
        return None
    match = re.search(r"[.!?](\s|$)", stripped)
    if match:
        return stripped[: match.end(0)].rstrip()
    return stripped if stripped[-1] in ".!?" else stripped + "."


def deterministic_explanation(
    rule: ResolvedRule | None, position: RulePositionResponse | None
) -> str:
    """N7: the redline's ``explanation`` when a playbook rule actually
    matched — built in code from *position*'s own ``summary`` plus the
    first sentence of *rule*'s ``risk_rationale``, never asked of the
    model on this path. Callers only reach this when ``rule is not None``
    (the free-form, no-rule-matched path keeps the model's own
    ``explanation`` instead — there is no position/rule to build a
    deterministic one from).

    Falls back to *rule*'s own ``position_summary`` when *position* has no
    ``summary`` of its own (e.g. ``preferred_position`` came back ``None``),
    and to a generic sentence when neither carries anything — this must
    never be empty or silently reuse model wording, which would
    reintroduce the exact nondeterminism this function exists to remove.

    ``getattr`` throughout, not plain attribute access: several existing
    tests (and any future duck-typed caller) construct *rule*/*position* as
    a bare ``SimpleNamespace`` without ``position_summary``/
    ``risk_rationale``/``summary`` set at all — absent must read as
    "nothing to add", not raise.
    """
    summary = (getattr(position, "summary", None) if position is not None else None) or (
        getattr(rule, "position_summary", None) if rule is not None else None
    )
    rationale_sentence = (
        _first_sentence(getattr(rule, "risk_rationale", None)) if rule is not None else None
    )
    parts = [p for p in (summary, rationale_sentence) if p]
    if parts:
        return " ".join(parts)
    return "This redline applies the firm's playbook position for this clause."


def select_best_objection(
    rule: ResolvedRule | None,
    current_position_id: uuid.UUID | None,
) -> RuleObjectionResponse | None:
    """Pick the objection to draw the counterparty comment from (task 4.6
    item 2; corrected by task 5.5 / plan §8 "C4").

    ``rule_objection.recommended_position_id`` means "where to move if the
    objection holds" (``playbook_plan.md`` section 3.8). The old behaviour
    picked the objection recommending the *lowest offered fallback rung* —
    which could disagree with what the redline itself actually proposes:
    a redline always opens at the preferred (rung 0) position, so the
    counterparty-facing comment could offer, say, eighteen months while the
    redline text itself proposed twelve. The fix: match the objection whose
    ``recommended_position_id`` is exactly *current_position_id* — the rung
    this redline is actually sitting on right now (the preferred position
    at generation time, or whichever rung a toggle/refine has moved it to
    since). This also makes an objection that recommends staying at rung 0
    usable for the first time (the old code only ever compared against
    *fallback* positions).

    Ties (more than one objection recommending the same position) are
    broken by ``id`` for determinism. Returns ``None`` when there is no
    rule, no current position, or no objection recommends this exact
    position — callers fall back to the model's own ``counterparty_comment``
    in that case, rather than forcing a canned objection onto a comment it
    doesn't actually match.

    An objection recommending a position that belongs to a *different*
    rule entirely ("cross-rule recommendations") is never selected here —
    it is not a match for *this* rule's current rung — but callers
    (``persist.related_moves``) surface it separately in
    ``rationale.related_moves`` instead of silently dropping it.
    """
    if rule is None or current_position_id is None:
        return None

    candidates = [o for o in rule.objections if o.recommended_position_id == current_position_id]
    if not candidates:
        return None
    candidates.sort(key=lambda o: str(o.id))
    return candidates[0]


def reconcile_alternatives(
    raw: list[AlternativeProposal],
    fallback_positions: list[RulePositionResponse],
    *,
    hold: bool = False,
) -> list[AlternativeProposal]:
    """Reconcile the model's alternatives against the actual fallback ladder.

    Task 4.6 item 1: "the model may adapt wording but must not invent a new
    position; each alternative carries its position_id."

    - When *hold* is true (plan §B2 C1: ``LadderSelection.hold_reason`` was
      set — non-negotiable, or a rule matched with nothing offerable), the
      result is always ``[]``, regardless of *raw* or *fallback_positions*
      (which should itself be empty in this case). The model was told to
      hold the preferred position and produce no alternatives; whatever it
      returns anyway is discarded rather than reinterpreted as free-form
      alternatives — free-form stays reserved for *rule is None* only.
    - When *fallback_positions* is non-empty, the result has exactly
      ``len(fallback_positions)`` entries, one per offered rung in rung
      order, zipped by index with *raw* for wording. Each entry's
      ``position_id``/``rung`` are overwritten from the canonical
      position — never trusted from the model. If the model returned fewer
      entries than there are fallback positions, the missing ones fall back
      to that position's own canonical ``language``/``label`` instead of
      being silently dropped, so a thin model response never loses a rung.
      Extra model-produced entries beyond the fallback count are dropped:
      with real positions on offer, anything past the ladder would be an
      invented position.
    - N8: each entry also carries ``zone``/``approver_role_id``/
      ``give_get``/``summary``/``internal_note``, read straight off that
      same canonical *fallback_positions* row (deterministic, never asked
      of the model) — the DB-only ``approver_role_key`` string lookup
      happens later, in ``persist.py``, which has a session to resolve it
      with.
    - When *fallback_positions* is empty and *hold* is false (no rule
      matched at all — the free-form path), *raw* is returned with each
      entry stamped with a sequential ``rung`` (1, 2, ...) and
      ``position_id=None``, so the toggle operation (item 3) still has a
      rung number to step through.
    """
    if hold:
        return []
    if not fallback_positions:
        return [
            AlternativeProposal(label=alt.label, text=alt.text, position_id=None, rung=index + 1)
            for index, alt in enumerate(raw)
        ]

    ordered = sorted(fallback_positions, key=lambda p: p.rung)  # type: ignore[arg-type,return-value]
    reconciled: list[AlternativeProposal] = []
    for index, position in enumerate(ordered):
        if index < len(raw):
            text = raw[index].text
            label = raw[index].label
        else:
            text = position.language
            label = position.label
        reconciled.append(
            AlternativeProposal(
                label=label,
                text=text,
                position_id=position.id,
                rung=position.rung,
                zone=position.zone,
                approver_role_id=position.approver_role_id,
                give_get=position.give_get,
                summary=position.summary,
                internal_note=position.internal_note,
            )
        )
    return reconciled


# ---------------------------------------------------------------------------
# Withheld rungs (task 5.7 / N9)
# ---------------------------------------------------------------------------


def withheld_rungs(
    rule: ResolvedRule | None,
    offerable: list[tuple[Any, list[str]]],
    offered: list[RulePositionResponse],
    *,
    matched_position_id: uuid.UUID | None = None,
    non_negotiable: bool = False,
    stance_hidden: list[RulePositionResponse] | None = None,
) -> list[dict]:
    """N9: fallback rungs ``routing.offerable_positions`` kept (not ruled
    out by *rule*'s own conditions) but flagged with missing context keys,
    and that did not make it into *offered* — the actual ladder this
    redline offers (``select_offered_positions``'s own ``.offered``,
    which drops a context-dependent rung via plain ``matches()`` rather
    than reporting why). Recorded as withheld — ``{"rung", "reason":
    "missing_context", "missing_keys"}`` — rather than silently included
    in the offered ladder (never acceptable, we don't actually know this
    position is safe to offer) or silently excluded with no trace (the
    exact fail-unsafe outcome ``offerable_positions`` was built to let
    callers avoid).

    Mirrors ``select_offered_positions``'s own two cuts so a withheld
    entry is never reported for a rung this redline was never going to
    consider in the first place, regardless of context:

    - Nothing is withheld when the rule (or the flag itself) is
      non-negotiable: no concession is on the table at all, so "missing
      context" isn't the reason anything was left off.
    - A rung at or beyond *matched_position_id*'s own rung (C3: never
      offer a rung the counterparty hasn't even asked past) is not
      withheld either — it was never a candidate to begin with, missing
      context or not.

    *offerable* is ``routing.offerable_positions(rule, context)``'s own
    return value — a list of ``(position, missing_keys)`` pairs covering
    every kind of position on the rule, not just fallbacks; only
    ``kind == "fallback"`` rows with a ``rung`` are candidates here, same
    as ``select_offered_positions``. Sorted by rung for a deterministic
    order.

    Task 6.1 / N11, step 3: *stance_hidden* — ``select_offered_positions``'s
    own ``.stance_hidden`` for the same call — is folded into the same
    list, one entry per rung, with ``reason="stance"`` instead of
    ``"missing_context"`` and an empty ``missing_keys`` (same dict shape,
    just not applicable to this reason). These are never also reported as
    ``"missing_context"`` — a stance-hidden rung's conditions, by
    construction, already matched (that's what made it a candidate in the
    first place), so the two reasons never overlap for the same rung.
    """
    if rule is None or getattr(rule, "negotiable", None) is False or non_negotiable:
        return []

    offered_ids = {p.id for p in offered}
    matched_rung = None
    if matched_position_id is not None:
        matched = next((p for p in rule.positions if p.id == matched_position_id), None)
        matched_rung = matched.rung if matched is not None else None

    results: list[dict] = []
    for position, missing_keys in offerable:
        if position.kind != "fallback" or position.rung is None:
            continue
        if not missing_keys:
            continue
        if position.id in offered_ids:
            continue
        if matched_rung is not None and position.rung >= matched_rung:
            continue
        results.append(
            {
                "rung": position.rung,
                "reason": "missing_context",
                "missing_keys": sorted(missing_keys),
            }
        )
    for position in stance_hidden or []:
        results.append({"rung": position.rung, "reason": "stance", "missing_keys": []})
    results.sort(key=lambda r: r["rung"])
    return results
