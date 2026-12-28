"""S3 fallback/refine/decision operations on existing Redline rows (T-050).

Task 4.6 fixed two bugs here against the widened ``ck_redline_position``
check (migration 012, ``position = 'preferred' OR position ~
'^fallback_[0-9]+$'``):

1. ``toggle_fallback`` previously flipped between the bare literals
   ``"preferred"``/``"fallback"`` — the latter no longer satisfies the
   check constraint at all. It now steps one rung at a time through
   ``redline.alternatives`` (each tagged with its own ``rung`` by
   ``app.services.redline.ladder.reconcile_alternatives`` at generation
   time) and writes ``fallback_1``, ``fallback_2``, etc.
2. ``record_decision`` never populated the new ``decision_event`` or
   ``playbook_exception`` provenance columns added by migration 012 /
   task 1.3. It now looks up the rule and position behind
   ``redline.position_id`` and records them, and creates a
   ``playbook_exception`` in ``requested`` status when an accepted
   decision's rung is in the yellow zone (``playbook_plan.md`` section 5.4).
"""

from __future__ import annotations

import dataclasses
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.diff.differ import diff
from app.core.llm import gateway
from app.core.llm.schemas.redline import AlternativeProposal, RedlineOut
from app.db.models.analysis import Flag
from app.db.models.exception import PlaybookException
from app.db.models.nms import DecisionEvent
from app.db.models.playbook import PlaybookRule, RulePosition
from app.db.models.redline import Redline
from app.db.repositories import clause_repo, contract_repo, exception_repo, nms_repo, playbook_repo
from app.schemas.analysis import FlagDTO
from app.schemas.playbook import RulePositionResponse
from app.services.approvals import resolver, workflow
from app.services.approvals.resolver import Approver
from app.services.playbook import routing
from app.services.redline import (
    anchors,
    glossary,
    ladder,
    llm_call,
    persist,
    render,
    residual,
    targeting,
    validators,
    zone_clearance,
)

_PROMPTS_DIR = Path(__file__).parent.parent.parent / "core" / "llm" / "prompts"
_REFINE_SYSTEM = (_PROMPTS_DIR / "redline_refine.md").read_text()

_REFINE_TASK = "redline_refine"


class LadderHoldError(ValueError):
    """Plan §B2 C1: raised when an operation would move a held ladder off
    its preferred (rung 0) position.

    Two call sites raise this:

    - ``toggle_fallback``, when ``redline.alternatives`` is empty — there is
      nothing to step to (a non-negotiable rule, or a rule with no
      offerable rung at generation time never gets alternatives at all).
    - ``record_decision``, on an "accepted" decision at a rung other than 0
      while ``redline.rationale["ladder_notices"]["hold_reason"]`` is set.

    Subclasses ``ValueError`` so existing callers catching ``ValueError``
    (e.g. the pre-existing "no fallback alternative" check) keep working;
    ``app.api.routes.redlines`` catches this specific type and maps it to
    HTTP 409 ``ladder_hold``.
    """


class AcknowledgeRequiredError(ValueError):
    """Plan P2-K: raised by ``record_decision`` when an "accepted" outcome
    would otherwise silently swallow a quality signal already sitting in
    ``redline.rationale`` -- `interference_detected`, a non-empty
    `validation_warnings`, or `unanchored`.

    Rejecting a flawed redline never needs this (there is nothing to
    override: the redline is being discarded, not adopted), so the check
    only runs for ``outcome == "accepted"``. It is a surface-the-signal
    gate, not a hard block: the caller's ``acknowledge_warnings=True``
    always lets the accept through.
    ``app.api.routes.redlines`` catches this and maps it to HTTP 409
    ``acknowledge_required``.
    """


class NeedsConfirmError(ValueError):
    """Task 6.1 / N11, step 3: raised by ``toggle_fallback`` when the rung
    it would step to is hidden from the redline's own stance by the zone
    policy (plan D1) — today, only ever a yellow-zone rung while
    ``redline.stance_mode == "firm"`` (balanced/light never hide yellow;
    red is never reachable here at all, confirm or not). The rung is still
    reachable: resend with ``confirm=True``. Deliberately a sibling of
    ``AcknowledgeRequiredError`` (not a subclass of ``LadderHoldError`` —
    that error means "there is nothing to step to at all", which is a
    different condition from "there is something, but it needs sign-off").
    ``app.api.routes.redlines`` catches this and maps it to HTTP 409
    ``needs_confirm``.
    """


class InvalidRungError(ValueError):
    """Raised by ``jump_to_rung`` when the requested rung cannot be jumped
    to: it does not exist on this redline's own rule (never another rule
    or playbook version -- the lookup is always scoped to the rule behind
    ``redline.position_id``), it is zone ``red`` (never offerable, same
    rule as the rest of the ladder), its ``conditions`` do not match the
    contract's context, the rule is not negotiable, or the redline has no
    ladder at all (``position_id is None`` -- an insertion or red-line-only
    redline never had one).
    ``app.api.routes.redlines`` catches this and maps it to HTTP 409
    ``invalid_rung``.
    """


class RedlineNotProposedError(ValueError):
    """Plan P1-D: toggle, refine and decision only operate on a redline
    still in ``status == 'proposed'``. Raised by all three operations when
    the row has already moved on (``accepted``/``rejected``/etc) — this is
    what stops a second decision on the same redline from creating a second
    ``playbook_exception``/``decision_event`` pair, and what stops toggle or
    refine from silently changing already-decided text.
    ``app.api.routes.redlines`` catches this and maps it to HTTP 409
    ``not_proposed``.
    """


_ZONE_RANK = {"green": 0, "yellow": 1, "red": 2}


def _worse_zone(a: str | None, b: str | None) -> str | None:
    """The more severe of two zones, ``None`` meaning "no opinion" (the
    other side wins outright). Same ordering as ``residual._worse``,
    duplicated rather than imported -- that module's helper is private."""
    if a is None:
        return b
    if b is None:
        return a
    return a if _ZONE_RANK.get(a, 0) >= _ZONE_RANK.get(b, 0) else b


def _require_proposed(redline: Redline) -> None:
    if redline.status != "proposed":
        raise RedlineNotProposedError(
            f"Redline {redline.id} is not in 'proposed' status (status={redline.status!r})"
        )


def _changes_to_json(original: str, revised: str) -> list[dict]:
    """Diff two strings and return a list of serialisable Change dicts."""
    return [dataclasses.asdict(c) for c in diff(original, revised, mode="word")]


async def _resolve_rule_with_children(
    session: AsyncSession, position_id: uuid.UUID | None
) -> PlaybookRule | None:
    """The full rule behind *position_id*, with its ``positions``/
    ``objections``/``parameters`` attached (task 5.5).

    ``_lookup_rule_and_position`` (used by ``record_decision``) returns a
    bare ``PlaybookRule`` row with none of its child collections loaded --
    fine for reading ``rule_key``/``playbook_version_id``, but
    ``ladder.select_best_objection``, ``persist.related_moves`` and the
    deciding-parameter/alternative-zone lookups below all need
    ``rule.objections``/``rule.positions``/``rule.parameters`` populated.
    ``playbook_repo.get_rule_with_children`` does that in a fixed number of
    queries (never N+1). Returns ``None`` for the same reasons
    ``_lookup_rule_and_position`` would: no position id, or the position
    (or its rule) no longer exists.
    """
    if position_id is None:
        return None
    position = await playbook_repo.get_rule_position(session, position_id)
    if position is None:
        return None
    return await playbook_repo.get_rule_with_children(session, position.rule_id)


async def _reselect_objection_and_revalidate(
    session: AsyncSession,
    redline: Redline,
    original_clause_text: str,
    *,
    extra_warnings: list[dict] | None = None,
    downgrade_partial_residual: bool = False,
) -> None:
    """Shared post-mutation step for ``toggle_fallback`` and ``refine``
    (task 5.5 / P2-G + C4).

    Three things that must never go stale once a toggle or a refine has
    changed which rung is active or what its text says:

    1. The objection behind the counterparty comment. Re-runs
       ``ladder.select_best_objection`` against *redline*'s current
       ``position_id`` (the rung it sits on right this moment). A match
       sets ``objection_id`` and replaces ``counterparty_comment`` with
       that objection's own curated ``response`` -- a deliberately-written
       playbook response always wins over whatever the caller set
       ``counterparty_comment`` to beforehand (the model's fresh wording,
       for refine; the untouched prior comment, for toggle, which makes no
       LLM call at all). With no match, ``objection_id`` is cleared and
       *whatever the caller already put in* ``counterparty_comment`` is
       left alone -- that is "use the model's own comment" for refine, and
       "keep today's comment" for toggle, since toggle has no fresh model
       comment to fall back to at all.
    2. The render (interference/unanchored) re-check, against whatever
       flag this redline is linked to (if any) and its current
       ``replacement_text`` -- a stale ``interference_detected``/
       ``unanchored`` from a previous rung's text must never survive a
       toggle or refine that moved onto different wording.
    3. The deterministic validators (``validators.check``), re-run with as
       much context as is available (the rule, the flag's verified quote,
       the single deciding parameter, the contract's context, and each
       alternative's own rung zone) -- not just the thinner check `refine`
       already ran before mutating anything (task 5.2), which only had the
       model's raw, unreconciled alternatives to validate against.

    Always ends by writing a fresh ``rationale`` (merging onto whatever is
    already there) and flushing exactly once.

    *extra_warnings* (task 5.10 / P2-A part 2): warnings computed by the
    caller *before* this function ran (``refine``'s own anchor-edit
    resolution warnings) that must survive this function's own blanket
    rewrite of ``rationale["validation_warnings"]`` -- prepended onto
    whatever this function's own fresh ``validators.check`` call finds.
    ``toggle_fallback`` never has any (no LLM call at all), so its own call
    site leaves this ``None``.
    """
    rule = await _resolve_rule_with_children(session, redline.position_id)
    objection = ladder.select_best_objection(rule, redline.position_id)
    if objection is not None:
        redline.objection_id = objection.id
        redline.counterparty_comment = objection.response
    else:
        redline.objection_id = None
        # No match: leave counterparty_comment exactly as the caller set it
        # (the model's fresh comment for refine, the untouched prior
        # comment for toggle).

    flag_row = await session.get(Flag, redline.flag_id) if redline.flag_id is not None else None
    flag_dto = FlagDTO.model_validate(flag_row) if flag_row is not None else None

    clause = (
        await clause_repo.get_clause(session, redline.clause_id)
        if redline.clause_id is not None
        else None
    )
    clause_char_start = clause.char_start if clause is not None else None

    prior_rationale = redline.rationale if isinstance(redline.rationale, dict) else {}
    rationale_updates: dict = {}

    if flag_dto is not None and clause_char_start is not None:
        # Task 5.10 / P2-A part 2 step 4: widen the allowed region to the
        # bounds of the sentence containing the flag's quote, exactly
        # mirroring generate.py's `_generate_and_render` -- without this, a
        # refine/toggle edit that lands next to the quote but inside its
        # own sentence would set a stale `interference_detected` here that
        # never applied to the original generation.
        allowed_span: tuple[int, int] | None = None
        if flag_dto.char_start is not None and flag_dto.char_end is not None:
            rel_start = flag_dto.char_start - clause_char_start
            rel_end = flag_dto.char_end - clause_char_start
            if 0 <= rel_start <= rel_end <= len(original_clause_text):
                allowed_span = anchors.sentence_bounds(original_clause_text, rel_start, rel_end)
        render_result = render.render(
            original_clause_text,
            redline.replacement_text,
            flag_dto,
            clause_char_start=clause_char_start,
            allowed_span=allowed_span,
        )
        redline.tracked_changes = [dataclasses.asdict(c) for c in render_result.tracked_changes]
        rationale_updates["interference_detected"] = render_result.interference_detected
        rationale_updates["unanchored"] = render_result.unanchored

    terms = glossary.defined_terms(original_clause_text)
    position_language = prior_rationale.get("playbook_position")

    deciding_parameter = None
    context: dict = {}
    if rule is not None:
        contract = await contract_repo.get_contract(session, redline.contract_id)
        context = (contract.context if contract is not None else None) or {}
        if (
            flag_dto is not None
            and flag_dto.parameter_values
            and len(flag_dto.parameter_values) == 1
        ):
            (only_key,) = flag_dto.parameter_values.keys()
            deciding_parameter = next(
                (p for p in (getattr(rule, "parameters", None) or []) if p.key == only_key),
                None,
            )

    flagged_quote = (
        llm_call.verified_quote(original_clause_text, flag_dto, clause_char_start)
        if flag_dto is not None
        else None
    )

    alternative_entries = redline.alternatives or []
    alternative_texts = [entry.get("text") for entry in alternative_entries]
    zone_by_position_id = {p.id: p.zone for p in (rule.positions if rule is not None else [])}
    alternative_zones = [
        zone_by_position_id.get(uuid.UUID(str(entry["position_id"])))
        if entry.get("position_id")
        else None
        for entry in alternative_entries
    ]

    hard_fail, warnings = validators.check(
        original_clause_text,
        redline.replacement_text,
        alternatives=alternative_texts,
        position_language=position_language,
        terms=terms,
        flagged_quote=flagged_quote,
        rule=rule,
        parameter=deciding_parameter,
        context=context,
        alternative_zones=alternative_zones,
    )
    validation_warnings = list(warnings)
    if hard_fail is not None:
        validation_warnings = [{"code": hard_fail}, *validation_warnings]
    # Task 5.10 / P2-A part 2: `refine`'s own anchor-resolution warnings
    # (computed before this function runs, against the model's edits) would
    # otherwise be lost -- this function always overwrites
    # `rationale["validation_warnings"]` wholesale with what it re-computes
    # here, which knows nothing about an anchor failure from the step
    # before it.
    if extra_warnings:
        validation_warnings = [*extra_warnings, *validation_warnings]

    moves = persist.related_moves(rule, redline.position_id)

    # Residual risk (task 6.3 / N15), recomputed fresh against whatever
    # rung and text are active *now* -- this was previously only ever
    # computed once, at generation time, and never invalidated by a
    # later toggle/jump/refine. `rationale["residual"]` is keyed by
    # `rule_key`, not by rung, so leaving a toggle/jump's target rung's
    # entry untouched would let a GREEN entry computed back when this
    # same rule sat at a different (green) rung silently keep describing
    # the rule after it moved to a YELLOW rung -- `record_decision`'s own
    # accept-time check reads exactly that entry to decide whether to
    # auto-suspend a yellow rung's approval exception, so a stale green
    # entry there is a real approval bypass, not a cosmetic staleness.
    # `compute_residual` itself can never legitimately produce "green"
    # for a non-green declared zone (it only ever worsens from the
    # declared zone), so recomputing here is purely corrective, never a
    # new restriction on an honest green rung.
    position = (
        next((p for p in rule.positions if str(p.id) == str(redline.position_id)), None)
        if rule is not None
        else None
    )
    new_residual = (
        residual.compute_residual(
            rule, position, flag_dto, redline.replacement_text, flagged_quote=flagged_quote
        )
        if rule is not None
        else None
    )
    if (
        downgrade_partial_residual
        and new_residual is not None
        and new_residual.get("basis") == "partial"
    ):
        # A semantic red line this module cannot rescan is a lower bound,
        # never a clean, trustable green (residual.py's own docstring) --
        # critical here because this value can go straight into an
        # accept-time auto-suspend decision with no further human look.
        # Only applied by `record_decision`'s own "modified" handling
        # (never by toggle/jump/refine, which pass this as False and
        # store the raw zone) -- found during this review: applying it
        # unconditionally here meant a *plain accept* of a rung reached
        # by toggling or refining (never editing any text) could still
        # show up stored as "yellow" and wrongly demand an exception, for
        # a decision nobody has actually edited the text of.
        new_residual["zone"] = "yellow" if new_residual["zone"] == "green" else new_residual["zone"]

    if (
        downgrade_partial_residual
        and new_residual is not None
        and position is not None
        and position.zone == "green"
    ):
        # Found during this review: `compute_residual`'s own presence/
        # absence checks (the breaching value must be gone, the rung's own
        # value must have made it in) can only ever report a problem they
        # actually found -- they need a single deciding parameter
        # (`residual.deciding_parameter`) and a parseable rung value
        # (`residual.rung_value`) to run at all. With neither (an
        # ambiguous/absent `flag.parameter_values`, or a rung whose own
        # value can't be pinned down as text), those checks never ran, and
        # a "green" result here is indistinguishable from "nothing was
        # checked" -- not evidence the *edited* text is actually safe
        # (plan §0 item 10: never claim a clean result nothing verified).
        # Scoped to a GREEN declared zone only -- a YELLOW rung's own
        # green residual already has its own verified path (the suspend
        # branch in `record_decision`), which this must not disturb.
        #
        # `validators.worst_candidate_zone` re-parses every candidate
        # token actually present in the edited text and zones each
        # directly against the parameter's own thresholds -- independent
        # of, and strictly stronger than, the presence-of-a-specific-
        # substring check above, since it looks at what value is now in
        # the text rather than whether an old token survived. A changed
        # number that drifted out of the green zone is caught here even
        # though nothing it changed happened to match a red line or
        # retain the old breaching quote. `None` (no single deciding
        # parameter to even check, or nothing in the text parses as one)
        # is *unverified*, not a pass -- folded in as "yellow" below.
        #
        # Deliberately NOT gated on `new_residual["basis"] == "full"`/
        # `"zone" == "green"`: run unconditionally (whenever the declared
        # zone is green) and let `_worse_zone` combine it with whatever
        # the partial-residual downgrade just above already set -- gating
        # on "basis == full" would skip this entirely for a rule with an
        # unassessed semantic red line, silently leaving an edit that
        # re-parses red stored as merely "yellow" (the partial downgrade's
        # own ceiling) instead of the red it actually re-parsed to.
        # `_worse_zone` only ever escalates, so an already-red/yellow zone
        # from an earlier check in this function is never lowered back
        # down by a merely-unverified (not positively bad) re-parse.
        checked_zone = (
            validators.worst_candidate_zone(redline.replacement_text, deciding_parameter, context)
            if deciding_parameter is not None
            else None
        )
        new_residual["zone"] = _worse_zone(new_residual["zone"], checked_zone or "yellow")

    residuals = dict(prior_rationale.get("residual") or {})
    if rule is not None and rule.rule_key is not None:
        if new_residual is not None:
            residuals[rule.rule_key] = new_residual
        else:
            residuals.pop(rule.rule_key, None)
        rationale_updates["residual"] = residuals

    redline.rationale = {
        **prior_rationale,
        **rationale_updates,
        "validation_warnings": validation_warnings,
        **({"related_moves": moves} if moves else {}),
    }

    await session.flush()


async def toggle_fallback(
    session: AsyncSession,
    redline: Redline,
    original_clause_text: str,
    *,
    confirm: bool = False,
    heading_text: str | None = None,
) -> Redline:
    """Step the redline one rung down the ladder. Re-diffs. No LLM.

    ``redline.alternatives`` is treated as a queue of not-currently-active
    rungs, in rung order. Toggling promotes the front of the queue into
    ``replacement_text``/``position``/``position_id``, and appends the
    rung just vacated to the back of the queue — so with a single
    alternative this degenerates to the old reversible two-state swap, and
    with several it walks the whole ladder (preferred -> fallback_1 ->
    fallback_2 -> ... -> back to preferred) rather than ever writing the
    bare literal ``"fallback"``.

    Task 5.5 / P2-G + C4: after stepping the rung, re-selects the
    counterparty-facing objection for the new rung, re-runs the render
    (interference/unanchored) check and the deterministic validators
    against the new rung's text, and refreshes ``rationale`` accordingly
    (``_reselect_objection_and_revalidate``) — a toggle used to leave all
    three pointing at the rung it just vacated.

    Task 6.1 / N11, step 3: two more things, both scoped to the active
    stance's zone policy (plan D1) on the *target* rung, resolved fresh
    against the rule every call — never trusted from the queued dict entry
    itself, which carries no zone at all and can't be made to (it is just
    as valid after cycling back through it as it was when it was first
    generated):

    1. **Soft-empty fallback.** When ``redline.alternatives`` is empty but
       the rule has a stance-hidden rung beyond the current one (a yellow
       rung withheld from a firm-stance redline — ``N9``'s
       ``rationale.withheld_rungs`` with ``reason="stance"``), the LOWEST
       such rung is used as the toggle target instead of raising
       ``LadderHoldError`` — its text is always the rung's own canonical
       playbook ``language`` (there is no model wording for a rung the
       model was never shown). Only the lowest is reachable this way; a
       second stance-hidden rung beyond it is not — this mirrors the
       plan's own scope ("toggle into *one* of these stance-hidden
       rungs"), not a full ladder walk through all of them.
    2. **Confirm gate.** Whichever rung is about to become active (queued,
       or the soft-empty fallback above), if its own zone is ``"yellow"``
       and ``redline.stance_mode == "firm"``, the move is refused with
       ``NeedsConfirmError`` unless *confirm* is ``True``. A confirmed
       move into a stance-hidden rung also clears a stance-only
       ``rationale.ladder_notices.hold_reason`` (never the
       ``"non_negotiable"`` one) — left behind, it would make a later
       ``record_decision`` wrongly refuse accepting this exact rung with
       its own (out-of-scope-for-this-task) ``LadderHoldError`` check,
       even though this confirm is precisely what cleared it to move.
    """
    _require_proposed(redline)

    current_rung = ladder.rung_from_position(redline.position)
    rule = await _resolve_rule_with_children(session, redline.position_id)

    using_hidden_rung = False
    if redline.alternatives:
        next_entry = dict(redline.alternatives[0])
        next_position_id = next_entry.get("position_id")
        next_text = next_entry["text"]
        next_rung = next_entry.get("rung")
    elif (
        rule is not None
        and redline.stance_mode == "firm"
        and getattr(rule, "negotiable", None) is not False
    ):
        contract = await contract_repo.get_contract(session, redline.contract_id)
        context = (contract.context if contract is not None else None) or {}
        hidden_candidates = sorted(
            (
                p
                for p in rule.positions
                if p.kind == "fallback"
                and p.rung is not None
                and p.rung > current_rung
                and p.zone == "yellow"
                and routing.matches(p.conditions, context)
            ),
            key=lambda p: p.rung,
        )
        if not hidden_candidates:
            raise LadderHoldError("No fallback alternative available")
        hidden_position = hidden_candidates[0]
        next_position_id = str(hidden_position.id)
        next_text = hidden_position.language
        next_rung = hidden_position.rung
        using_hidden_rung = True
    else:
        raise LadderHoldError("No fallback alternative available")

    current_entry = {
        "label": "Preferred position" if current_rung == 0 else f"Fallback {current_rung}",
        "text": redline.replacement_text,
        "position_id": str(redline.position_id) if redline.position_id is not None else None,
        "rung": current_rung,
    }
    remaining_queue = (
        [current_entry] if using_hidden_rung else [*redline.alternatives[1:], current_entry]
    )

    return await _apply_rung_change(
        session,
        redline,
        rule,
        original_clause_text,
        next_position_id=next_position_id,
        next_text=next_text,
        next_rung=next_rung,
        remaining_queue=remaining_queue,
        confirm=confirm,
        not_offerable_label="toggle into it anyway",
        heading_text=heading_text,
    )


async def _apply_rung_change(
    session: AsyncSession,
    redline: Redline,
    rule: PlaybookRule | None,
    original_clause_text: str,
    *,
    next_position_id: str | None,
    next_text: str,
    next_rung: int | None,
    remaining_queue: list[dict],
    confirm: bool,
    not_offerable_label: str,
    heading_text: str | None = None,
) -> Redline:
    """Shared tail of ``toggle_fallback`` and ``jump_to_rung``: the zone
    policy confirm gate (plan D1 / task 6.1, N11), writing the new rung's
    fields, clearing a stale stance-only ``hold_reason``, and re-running
    ``_reselect_objection_and_revalidate``. *remaining_queue* is the
    caller's own fully-computed ``alternatives`` replacement -- this
    function never re-derives it, so each caller's own queue bookkeeping
    (toggle's one-step walk vs. jump's arbitrary pick) is used as-is.

    Resolves the target zone fresh against *rule*, never from a queue
    entry's own dict (it carries no zone key -- see ``toggle_fallback``'s
    docstring item 2), so this is correct whether *next_position_id* came
    from the alternatives queue or from a rung never offered at all.
    """
    target_zone = None
    if rule is not None and next_position_id:
        target_zone = next(
            (p.zone for p in rule.positions if str(p.id) == str(next_position_id)), None
        )
    needs_confirm = target_zone == "yellow" and redline.stance_mode == "firm"
    if needs_confirm and not confirm:
        raise NeedsConfirmError(
            f"Redline {redline.id}'s next rung is in the yellow zone, hidden by the firm "
            f"stance's zone policy -- resend with confirm=True to {not_offerable_label}"
        )

    # Heading-repair fix: *next_text* is either a playbook position's raw
    # `language` or a queued alternative's own `.text` -- "complete
    # contract language" with the same no-heading-instruction gap as a
    # fresh generation. Repaired before it is ever assigned to
    # `redline.replacement_text` and before `tracked_changes` is computed
    # from it, so the diff shows no change on the heading itself when
    # only the body actually changed.
    heading_code: str | None = None
    if isinstance(heading_text, str) and heading_text.strip():
        next_text, heading_code = targeting.repair_heading(
            heading_text, original_clause_text, next_text
        )

    # Sub-clause marker check (read-only, non-blocking): the rung this
    # call is about to activate (`next_text`) may be an alternative that
    # was never checked for a missing sub-item marker at generation time
    # (generate.py's own version of this check only ever runs against the
    # PRIMARY text) -- checked here, against the clause's own full text,
    # the moment this rung actually becomes the active proposal.
    subclause_code: str | None = None
    if isinstance(heading_text, str) and heading_text.strip():
        if targeting.subclause_markers_missing(heading_text, original_clause_text, next_text):
            subclause_code = "subclause_marker_missing"

    redline.replacement_text = next_text
    redline.alternatives = remaining_queue
    redline.position_id = uuid.UUID(next_position_id) if next_position_id else None
    redline.position = ladder.position_label(next_rung)
    redline.tracked_changes = _changes_to_json(original_clause_text, next_text)

    if needs_confirm:
        prior_rationale = redline.rationale if isinstance(redline.rationale, dict) else {}
        ladder_notices = dict(prior_rationale.get("ladder_notices") or {})
        if ladder_notices.get("hold_reason") == "no_offerable_rung":
            ladder_notices.pop("hold_reason", None)
            redline.rationale = {**prior_rationale, "ladder_notices": ladder_notices}

    # `_reselect_objection_and_revalidate` always overwrites
    # `rationale["validation_warnings"]` wholesale -- `heading_code` (only
    # ever `"heading_changed"`; a successful silent restoration never
    # produces one, see `targeting.repair_heading`'s own docstring) must
    # go through its `extra_warnings` or it would be lost immediately.
    extra_warnings = [
        {"code": code} for code in (heading_code, subclause_code) if code is not None
    ] or None
    await _reselect_objection_and_revalidate(
        session, redline, original_clause_text, extra_warnings=extra_warnings
    )
    return redline


async def jump_to_rung(
    session: AsyncSession,
    redline: Redline,
    original_clause_text: str,
    target_rung: int,
    *,
    confirm: bool = False,
    heading_text: str | None = None,
) -> Redline:
    """Move the redline directly to *target_rung*, instead of stepping one
    rung at a time (``toggle_fallback``). P3 "Jump-to-rung endpoint",
    owner-approved: not the same feature as task 6.1/N11's
    stance-hidden-rung confirmation, which only ever reaches the single
    lowest hidden rung via a toggle.

    *target_rung* must name a ``preferred``/``fallback`` position on the
    rule behind this redline's *own* ``position_id`` (never a client-
    supplied ``position_id``, which could otherwise point at another
    rule's or another playbook version's position), must be zone
    ``green`` or ``yellow`` (red is never offerable, matching the rest of
    the ladder), and its ``conditions`` must match the contract's
    context -- otherwise ``InvalidRungError``. Jumping to a non-zero rung
    on a rule with ``negotiable=False`` is also refused: such a rule's
    ladder was never meant to be entered at all, not even directly.

    If *target_rung* is already queued in ``redline.alternatives``, that
    entry's own (model-adapted) text is used and the entry is removed from
    the queue, preserving the order of what remains. Otherwise the rung's
    canonical playbook ``language`` is used (there is no model wording for
    a rung never offered), and the existing queue is kept untouched aside
    from appending the vacated rung -- mirroring ``toggle_fallback``'s
    stance-hidden-rung path.

    A yellow-zone target under a ``firm`` stance needs ``confirm=True``,
    exactly like ``toggle_fallback``'s own hidden-rung gate.
    """
    _require_proposed(redline)
    if redline.position_id is None:
        raise InvalidRungError(f"Redline {redline.id} has no ladder to jump within")

    current_rung = ladder.rung_from_position(redline.position)
    if target_rung == current_rung:
        raise InvalidRungError(f"Redline {redline.id} is already at rung {target_rung}")

    rule = await _resolve_rule_with_children(session, redline.position_id)
    if rule is None:
        raise InvalidRungError(f"Redline {redline.id}'s rule or position no longer exists")
    if target_rung != 0 and getattr(rule, "negotiable", None) is False:
        raise InvalidRungError(f"Rule {rule.rule_key!r} has no negotiable fallback positions")

    position = next(
        (
            p
            for p in rule.positions
            if p.rung == target_rung and p.kind in ("preferred", "fallback")
        ),
        None,
    )
    if position is None:
        raise InvalidRungError(f"Rung {target_rung} does not exist on this redline's rule")
    if position.zone not in ("green", "yellow"):
        raise InvalidRungError(
            f"Rung {target_rung} is zone {position.zone!r}; only green/yellow rungs are offerable"
        )

    contract = await contract_repo.get_contract(session, redline.contract_id)
    context = (contract.context if contract is not None else None) or {}
    if not routing.matches(position.conditions, context):
        raise InvalidRungError(
            f"Rung {target_rung}'s conditions do not match this contract's context"
        )

    current_entry = {
        "label": "Preferred position" if current_rung == 0 else f"Fallback {current_rung}",
        "text": redline.replacement_text,
        "position_id": str(redline.position_id) if redline.position_id is not None else None,
        "rung": current_rung,
    }
    queued_index = next(
        (i for i, entry in enumerate(redline.alternatives) if entry.get("rung") == target_rung),
        None,
    )
    if queued_index is not None:
        # The model's own adapted text for this rung, preserved exactly
        # as toggle would have used it had it walked this far.
        next_text = redline.alternatives[queued_index]["text"]
        other_alternatives = [e for i, e in enumerate(redline.alternatives) if i != queued_index]
    else:
        # Never offered -- there is no model wording for it, so use the
        # rung's own canonical playbook language (mirrors toggle's
        # stance-hidden-rung path).
        next_text = position.language
        other_alternatives = list(redline.alternatives)

    return await _apply_rung_change(
        session,
        redline,
        rule,
        original_clause_text,
        next_position_id=str(position.id),
        next_text=next_text,
        next_rung=target_rung,
        remaining_queue=[*other_alternatives, current_entry],
        confirm=confirm,
        not_offerable_label="jump into it anyway",
        heading_text=heading_text,
    )


async def _reconcile_refined_alternatives(
    session: AsyncSession,
    redline: Redline,
    raw: list[AlternativeProposal],
) -> list[AlternativeProposal]:
    """Re-attach the model's refined alternative wording to this redline's
    existing ladder slots, so each keeps its canonical ``position_id``/``rung``.

    Two cases, because ``redline.alternatives`` is a rotating queue (see
    ``toggle_fallback``), not always "fallback rungs in rung order":

    - At ``preferred`` the queue has exactly its generation-time shape (the
      offered fallback rungs, rung-ascending). The canonical
      ``RulePosition`` rows behind it are re-fetched and the model output is
      routed through ``ladder.reconcile_alternatives`` — the same function
      ``llm_call.generate_redline`` uses at generation time. With no
      position-backed entries (the free-form path) that call's empty-ladder
      branch stamps sequential rungs, exactly as at generation.
    - Anywhere else (after one or more toggles) the queue may hold the
      rung-0 entry and be rotated, e.g. ``[fallback_2, preferred]`` while on
      ``fallback_1``. ``reconcile_alternatives`` would re-sort that by rung
      (changing the toggle cycle) or, on the free-form path, restamp rungs
      1..n (colliding with the active rung and losing rung 0). So instead
      the model's wording is zipped by index onto the existing entries, each
      keeping its own ``position_id``/``rung``; a short model response keeps
      the stored text for the remaining slots, and extras are dropped (they
      would be invented positions) — the same rules ``reconcile_alternatives``
      applies.
    """
    prior: list[dict] = list(redline.alternatives or [])

    if redline.position == ladder.PREFERRED_POSITION:
        prior_ids = [e.get("position_id") for e in prior if e.get("position_id")]
        positions: list[RulePositionResponse] = []
        for pid in prior_ids:
            row = await playbook_repo.get_rule_position(session, uuid.UUID(str(pid)))
            if row is not None:
                positions.append(RulePositionResponse.model_validate(row))
        # Use the canonical-ladder path when every position-backed slot was
        # found (or there were none: free-form). If some position rows have
        # since disappeared, fall through to slot-preserving zip below rather
        # than silently shrinking the ladder.
        if len(positions) == len(prior_ids):
            return ladder.reconcile_alternatives(raw, positions)

    reconciled: list[AlternativeProposal] = []
    for index, entry in enumerate(prior):
        if index < len(raw):
            label, text = raw[index].label, raw[index].text
        else:
            label, text = entry.get("label", ""), entry["text"]
        position_id = entry.get("position_id")
        reconciled.append(
            AlternativeProposal(
                label=label,
                text=text,
                position_id=uuid.UUID(str(position_id)) if position_id else None,
                rung=entry.get("rung"),
            )
        )
    return reconciled


async def refine(
    session: AsyncSession,
    redline: Redline,
    original_clause_text: str,
    instruction: str,
) -> Redline:
    """One LLM call (redline_refine task). Re-diffs. Updates and flushes the row.

    Task 5.2 / P2-D + N2: the same deterministic validators
    ``generate_for_flags`` runs after generation also run here, against
    *original_clause_text* and the model's own ``result.replacement_text``.
    A hard fail (empty, or identical to the original clause after
    normalisation) earns exactly one retry of the LLM call. A still-empty
    replacement after that retry raises ``validators.
    RedlineValidationError`` *before* anything on *redline* is mutated, so
    a refine that comes back empty never wipes the redline's current
    text (plan §0 item 10: a failed operation must never leave the
    contract worse off than before the attempt). A still-identical
    replacement is not fatal -- a refine instruction can legitimately ask
    to keep the text as-is -- it persists with its hard-fail code recorded
    in ``rationale.validation_warnings``, alongside the other checks
    (dropped values/terms, unfilled placeholders, a duplicate
    alternative). ``validation_warnings`` is always replaced (even with
    ``[]``) rather than merged, so a stale warning from an earlier
    generate/refine never lingers once this refine comes back clean.

    Task 5.5 / P2-G + C4: the prompt now tells the model exactly how many
    alternatives to return (``len(redline.alternatives)``, matching what
    the stored ladder actually has, so nothing is silently dropped or
    padded by index any more) and sends the flagged quote and the current
    rung's own playbook language -- refine previously sent neither. After
    the model call, the objection is re-selected for the (unchanged) rung,
    the render and validators are re-run against the final text, and
    ``rationale`` is refreshed (``_reselect_objection_and_revalidate``).
    """
    _require_proposed(redline)

    rule = await _resolve_rule_with_children(session, redline.position_id)
    position = (
        await playbook_repo.get_rule_position(session, redline.position_id)
        if redline.position_id is not None
        else None
    )
    flag_row = await session.get(Flag, redline.flag_id) if redline.flag_id is not None else None
    flag_dto = FlagDTO.model_validate(flag_row) if flag_row is not None else None
    clause = (
        await clause_repo.get_clause(session, redline.clause_id)
        if redline.clause_id is not None
        else None
    )
    clause_char_start = clause.char_start if clause is not None else None
    clause_heading_text = getattr(clause, "heading_text", None) if clause is not None else None
    flagged_quote = (
        llm_call.verified_quote(original_clause_text, flag_dto, clause_char_start)
        if flag_dto is not None
        else None
    )
    rung_language = position.language if position is not None else ladder.rung0_language(rule)
    alternative_count = len(redline.alternatives or [])

    user_content = "\n".join(
        [
            "## Original clause",
            original_clause_text,
            "",
            "## Current replacement",
            redline.replacement_text,
            "",
            "## Refinement instruction",
            instruction,
            "",
            "## Prior explanation",
            redline.explanation,
            "",
            "## Alternative count",
            f"Return exactly {alternative_count} alternative(s) — no more, no fewer.",
            "",
            "## Flagged phrase",
            flagged_quote or "(none anchored)",
            "",
            "## Current rung language",
            rung_language or "(no playbook language for this rung)",
        ]
    )
    messages = [
        {"role": "system", "content": _REFINE_SYSTEM},
        {"role": "user", "content": user_content},
    ]

    def _call() -> RedlineOut:
        return gateway.call_structured(
            _REFINE_TASK, messages, RedlineOut, cache_prefix=_REFINE_SYSTEM
        )

    # Task 5.10 / P2-A part 2 step 6: refine can also return anchored
    # `{find, replace}` edits (`RedlineOut.edits`, task 5.10's schema
    # addition) instead of a flat `replacement_text` -- resolved against
    # `redline.replacement_text` (the *current* proposal this refine is
    # revising), never `original_clause_text`, since the instruction is
    # phrased against "Current replacement" in the prompt above and an
    # edit anchored there would silently revert any earlier refine/toggle
    # if applied to the original clause instead. Reuses
    # `llm_call.resolve_edits` -- the exact same anchor-application +
    # legacy-fallback logic the generate path uses (task 5.10 step 6:
    # "reusing whatever helper you factor out of llm_call.py").
    def _repair_heading_in_place(call_result: RedlineOut, text: str) -> tuple[str, list[dict]]:
        """Heading-repair fix: *text* and every one of *call_result*'s
        alternatives are "complete contract language" with the same
        no-heading-instruction gap a fresh generation has. Repaired
        against *original_clause_text* (never the current
        ``redline.replacement_text`` -- the refine instruction is phrased
        against "Current replacement", but the clause's own heading is
        still only ever known from the real clause), before
        ``validators.check`` runs below. The resulting warning code is
        kept separate from `edit_warnings` on purpose -- it must never
        trigger `_call_and_resolve`'s own paid LLM retry, which exists
        only for an unresolved anchored edit, not a heading repair this
        function already fixed deterministically. Only the PRIMARY
        *text*'s own code is returned -- each alternative's own text is
        still repaired here (so a later toggle into one never carries a
        dropped/changed heading), but its own warning is deliberately not
        raised now, mirroring `generate.py`'s own reasoning: that rung
        isn't the active text this refine is actually proposing, and
        `_apply_rung_change` raises the same code again, correctly, the
        moment a toggle/jump actually activates it.
        """
        if not isinstance(clause_heading_text, str) or not clause_heading_text.strip():
            return text, []
        repaired_text, code = targeting.repair_heading(
            clause_heading_text, original_clause_text, text
        )
        codes = [{"code": code}] if code is not None else []
        for alternative in call_result.alternatives:
            alternative.text, _ = targeting.repair_heading(
                clause_heading_text, original_clause_text, alternative.text
            )
        return repaired_text, codes

    def _call_and_resolve() -> tuple[RedlineOut, str, list[dict], list[dict]]:
        call_result = _call()
        text, edit_warnings = llm_call.resolve_edits(redline.replacement_text, call_result)
        if edit_warnings:
            call_result = _call()
            text, edit_warnings = llm_call.resolve_edits(redline.replacement_text, call_result)
        text, heading_warnings = _repair_heading_in_place(call_result, text)
        return call_result, text, edit_warnings, heading_warnings

    prior_rationale = redline.rationale if isinstance(redline.rationale, dict) else {}
    # The stored playbook position (persist.py's rationale["playbook_position"])
    # is what a dropped value may be legitimately "explained" by -- e.g. a
    # rung that itself specifies the shorter term the refine moved to.
    position_language = prior_rationale.get("playbook_position")
    terms = glossary.defined_terms(original_clause_text)

    result, replacement_text, anchor_warnings, heading_warnings = _call_and_resolve()
    hard_fail, warnings = validators.check(
        original_clause_text,
        replacement_text,
        alternatives=[a.text for a in result.alternatives],
        position_language=position_language,
        terms=terms,
    )
    if hard_fail is not None:
        result, replacement_text, anchor_warnings, heading_warnings = _call_and_resolve()
        hard_fail, warnings = validators.check(
            original_clause_text,
            replacement_text,
            alternatives=[a.text for a in result.alternatives],
            position_language=position_language,
            terms=terms,
        )

    if hard_fail == validators.HARD_FAIL_EMPTY:
        raise validators.RedlineValidationError(
            f"refine for redline {redline.id} produced an empty replacement after one retry"
        )

    # Sub-clause marker check (read-only, non-blocking): computed exactly
    # once, after the hard-fail retry above has already settled on the
    # final `replacement_text` -- never folded into `anchor_warnings`
    # (which can trigger `_call_and_resolve`'s own paid LLM retry above);
    # this is a plain, deterministic comparison with nothing to retry.
    subclause_warnings: list[dict] = []
    if isinstance(clause_heading_text, str) and clause_heading_text.strip():
        if targeting.subclause_markers_missing(
            clause_heading_text, original_clause_text, replacement_text
        ):
            subclause_warnings = [{"code": "subclause_marker_missing"}]

    validation_warnings = [*anchor_warnings, *heading_warnings, *subclause_warnings, *warnings]
    if hard_fail is not None:
        validation_warnings = [{"code": hard_fail}, *validation_warnings]

    # The refined replacement stays on the redline's current rung:
    # ``position``/``position_id`` are deliberately left untouched.
    redline.replacement_text = replacement_text
    redline.tracked_changes = _changes_to_json(original_clause_text, replacement_text)
    # Never store the model's raw alternatives: their position_id/rung are
    # untrusted (and None), which would make a later toggle_fallback write a
    # mislabeled "preferred" rung. Reconcile them against the ladder this
    # redline already carries, then serialise exactly as persist.py does
    # (mode="json", so position_id is a str that toggle_fallback can parse).
    reconciled = await _reconcile_refined_alternatives(session, redline, result.alternatives)
    # Heading-repair fix: `_reconcile_refined_alternatives` can pad a
    # short model response with a *prior* slot's own stored text (the
    # "zip by index" branch's own fallback) -- repaired again here too,
    # defensively, so every alternative this redline ends up carrying is
    # covered regardless of which branch it actually came from. A
    # warning is never raised for these (same reasoning as above): none
    # of them is the active text.
    if isinstance(clause_heading_text, str) and clause_heading_text.strip():
        for alternative in reconciled:
            alternative.text, _ = targeting.repair_heading(
                clause_heading_text, original_clause_text, alternative.text
            )
    redline.alternatives = [a.model_dump(mode="json") for a in reconciled]
    redline.explanation = result.explanation
    # The model's own fresh comment -- kept as-is when no objection matches
    # the current rung; overwritten with the objection's curated response
    # when one does (``_reselect_objection_and_revalidate`` below).
    redline.counterparty_comment = result.counterparty_comment
    redline.rationale = {**prior_rationale, "validation_warnings": validation_warnings}

    await _reselect_objection_and_revalidate(
        session,
        redline,
        original_clause_text,
        extra_warnings=[*anchor_warnings, *heading_warnings, *subclause_warnings],
    )
    return redline


async def _lookup_rule_and_position(
    session: AsyncSession, position_id: uuid.UUID | None
) -> tuple[PlaybookRule | None, RulePosition | None]:
    """Resolve the rule and position behind a redline's current rung.

    ``Redline`` only carries ``position_id`` (migration 012); the rule's own
    identity (``rule_key``, ``playbook_version_id``) lives on
    ``PlaybookRule``, reached via ``RulePosition.rule_id``. Returns
    ``(None, None)`` when there is no position (no playbook rule matched
    when this redline was generated).
    """
    if position_id is None:
        return None, None
    position = await playbook_repo.get_rule_position(session, position_id)
    if position is None:
        return None, None
    rule = await playbook_repo.get_rule(session, position.rule_id)
    return rule, position


def _required_info_list(info: dict | list | None) -> list[str]:
    """Normalise ``Approver.required_info`` to the JSON-list shape
    ``playbook_exception.required_info`` carries (migration 029). The
    resolver's hard-override/position/red-line paths return ``{}``; the
    escalation matrix returns the escalation policy's own dict —
    ``app.services.approvals.workflow._required_info_items`` reads either
    shape back the same way, so a dict's keys are treated as the item list.
    """
    if isinstance(info, dict):
        return list(info.keys())
    if isinstance(info, list):
        return list(info)
    return []


async def _create_exception_for_acceptance(
    session: AsyncSession,
    redline: Redline,
    rule: PlaybookRule | None,
    position: RulePosition | None,
    final_text: str | None,
    *,
    zone_override: str | None = None,
    require_fresh_approval: bool = False,
    secondary: bool = False,
    secondary_flag: Flag | None = None,
    secondary_rule_key: str | None = None,
) -> None:
    """Create or reuse the ``playbook_exception`` row for accepting a
    yellow-zone rung (plan P1-D / C7).

    *secondary*/*secondary_flag*/*secondary_rule_key* (task 5.6/5.11 gap,
    advisor-reviewed): when a "modified" decision's edit degrades a
    *secondary* rule's residual (``_rescan_secondary_rules_for_modified``),
    this same function is reused rather than duplicated -- but a secondary
    rule has no flag of its own recorded on ``redline.flag_id`` at all
    (that always names the PRIMARY flag), no ladder of its own (so
    ``redline.position`` -- the primary's current rung label -- names
    nothing for it), and its own rule_key is a frozen snapshot
    (``rationale["addressed_rules"]``), never re-derived from *flag*/
    *rule*. With *secondary* True: *flag* is *secondary_flag* verbatim
    (recovered by the caller from ``rationale["addressed_flag_ids"]``, or
    ``None`` when no such flag could be recovered -- a documented,
    deliberate fallback to an unrouted/unassigned row, never a borrow of
    the primary's own flag); *rule_key* is *secondary_rule_key* verbatim;
    ``clause_key`` prefers the secondary flag's own (matching
    ``app.workflows.gate``'s convention), falling back to
    ``redline.clause_key`` only when no flag was recovered; and ``rung``
    reads *position*'s own ``rung`` column directly (matching
    ``app.workflows.gate``'s ``rung = position.rung if position is not
    None else None``) instead of parsing ``redline.position``, which
    belongs to a different rule's ladder entirely. *position* and *rule*
    are always the secondary rule's own (never ``None`` for *position* in
    practice -- the caller only reaches here once it has already resolved
    one). The caller always passes ``require_fresh_approval=True`` (this
    is only ever reached from a "modified" decision) and a ``zone_override``
    of the just-recomputed residual zone.

    Resolves the approver through the shared chain
    (``app.services.approvals.resolver.resolve_for_flag``) instead of
    taking ``position.approver_role_id`` verbatim, so a block/non-negotiable
    flag is routed to ``general_counsel`` here exactly as the gate does.
    Copies ``flag_id``, ``parameter_values``, ``clause_key``, ``rung`` and
    ``sla_due_at`` onto the row, and dedups against §R3's ``dedup_key``:
    an existing **open** row (``requested``/``unassigned``, including one
    the gate already created for this same deviation) is updated in place
    rather than duplicated; an existing **approved, unexpired** row means
    the concession is already covered (unless *require_fresh_approval* --
    see below), so nothing is created and the redline's own
    ``rationale.covered_by_exception`` records which row covers it; an
    approved row whose ``expires_at`` has passed is materialised to
    ``expired`` first (``exception_repo.materialize_expired_exceptions``,
    same rule as task 8.3's workflow) and then treated as absent -- this
    expiry check runs before the ``require_fresh_approval`` branch below,
    not only in the "already covered" branch, so an edit on an
    already-expired approval still gets a brand new row rather than this
    function trying to withdraw a row ``materialize_expired_exceptions``
    is about to flip to ``expired`` out from under it.

    *position* is ``None`` for the true ungoverned/red-line-only path (no
    ``RulePosition`` ever existed for this redline) -- found during this
    review. Every dereference of *position* below is guarded accordingly:
    ``rung``/``position_id`` on the created/updated row both become
    ``None`` (matching ``app.workflows.gate``'s own convention for an
    ungoverned flag's exception row), ``effective_zone`` falls back to
    *zone_override* (the caller always supplies one for this path, from the
    flag's own ``zone``) rather than ``position.zone``, and the human-
    readable ``rationale`` names the flag's own red line (when known)
    instead of a position's ``label``. ``rule_id`` on the row uses
    ``position.rule_id`` whenever *position* exists (byte-for-byte as
    before this change) and otherwise the loaded flag's own
    ``matched_rule_id`` -- never *rule* (which this function's one
    position-less caller always passes as ``None``, same as
    ``_lookup_rule_and_position`` always returns when there is no
    position) -- matching ``app.workflows.gate``'s own
    ``rule_id=flag.matched_rule_id`` for an ungoverned/position-less row.
    This is reachable for a *rule-scoped* red line too, not only a
    genuinely ruleless one: any redline whose own ``position_id`` is
    ``None`` -- a position that no longer resolves, not only a flag with
    no ``rule_key`` at all -- reaches here with *position* ``None``, and
    its rule link must not be dropped.

    *zone_override* (found during jump-to-rung's review): the stored row's
    ``zone`` is this, when given, instead of ``position.zone`` verbatim --
    needed because a *green*-zone rung can be edited (``outcome=
    "modified"``) into text whose recomputed residual is yellow/red, and
    the exception this creates must describe the real risk the edited
    text carries, not the rung's now-superseded declared zone.

    *require_fresh_approval* (same review, gap 2; staleness fix found in a
    later review -- see below): a prior ``approved`` row for this exact
    dedup_key normally means "already covered" (the short-circuit just
    below) -- but that was approved against whatever text was on the
    redline *then*. When the outcome is "modified" the text has just
    changed, and an old approval of different text must never silently
    stand in for approving the new one.

    This used to skip the short-circuit and fall through to the ordinary
    update-in-place branch below, mutating the approved row's ``status``/
    ``agreed_text``/approver fields back to a fresh ``requested``/
    ``unassigned`` request for the edited text. That destroyed the
    approval record in place (``agreed_text``, and a now-misleading
    ``expires_at``/``decided_*``/``approved_*`` left over from the old
    approval) and, worse, left a stale ``suspended_at`` behind whenever
    the row had separately been suspended by ``_suspend_exception_for_
    acceptance`` (task 6.3's green-residual auto-suspend, which only ever
    writes ``suspended_at``/``suspended_reason`` and never touches
    ``status``) while it was still approved: the reopened row then read as
    ``status="requested"`` *and* ``suspended_at`` set, a combination
    ``app.services.redline.response_runner._suspended_exception_for_
    redline`` treats as "the suspended row for this deviation" purely from
    ``suspended_at is not None`` -- which would let a later counterparty
    acceptance silently call ``workflow.withdraw_exception`` on a live,
    never-decided approval request that nobody had actually approved yet
    (that call only refuses an ``approved`` row; once reopened to
    ``requested`` it succeeds). Found and fixed here: instead of mutating
    the approved row in place, it is explicitly closed out --
    ``status`` set to ``withdrawn`` (one of ``ck_playbook_exception_
    status``'s own allowed values, and outside ``uq_playbook_exception_
    contract_dedup_open``'s ``WHERE status IN (...)`` scope, so it no
    longer blocks a fresh open row for the same ``dedup_key``), its
    suspension cleared, and a note recording why -- preserving its
    ``agreed_text``/``expires_at``/``decided_*``/``approved_*`` exactly as
    they were for that approval's own history. A brand new row is then
    inserted below for the edited text (the same construction the "no
    existing row at all" branch already uses), so every column the new,
    still-undecided request carries is right by construction rather than
    this function having to hand-clear each column a closed/approved row
    carries that a freshly requested one should not.
    """
    if secondary:
        # The caller has already recovered whatever flag persist.py
        # originally raised this secondary rule against (or `None`) --
        # never `redline.flag_id`, which only ever names the PRIMARY flag.
        flag = secondary_flag
        flag_id_for_row = secondary_flag.id if secondary_flag is not None else None
    else:
        flag = await session.get(Flag, redline.flag_id) if redline.flag_id is not None else None
        flag_id_for_row = redline.flag_id

    # Plan P1-D: the flag's own `rule_key` is the one that must match the
    # gate's key — never the old `str(position.rule_id)` fallback, which
    # could never match anything the gate produces. `rule.rule_key` (the
    # rule behind the redline's own matched rung) is a secondary fallback
    # for a redline with no linked flag at all. A secondary rule's own
    # rule_key is always `secondary_rule_key` -- the frozen snapshot from
    # `rationale["addressed_rules"]`, never re-derived from `flag`/`rule`
    # (both of which may legitimately be `None` here).
    if secondary:
        rule_key = secondary_rule_key
    else:
        rule_key = None
        if flag is not None and flag.rule_key:
            rule_key = flag.rule_key
        elif rule is not None and rule.rule_key:
            rule_key = rule.rule_key

    red_line_id = flag.red_line_id if flag is not None else None
    # A secondary rule's own `clause_key` prefers its recovered flag's own
    # value -- matching `app.workflows.gate`'s own `clause_key=flag.
    # clause_key` convention -- falling back to `redline.clause_key` only
    # when no secondary flag could be recovered at all (the two name the
    # same clause in every real case; this only matters when
    # `secondary_flag` is `None`).
    clause_key = flag.clause_key if (secondary and flag is not None) else redline.clause_key
    parameter_values = (flag.parameter_values if flag is not None else None) or {}
    # `redline.position` is a string label ("preferred"/"fallback_N") that
    # always resolves to a rung via `ladder.rung_from_position` -- even for
    # a redline with no `position` at all, which `persist.py` still stores
    # as the literal "preferred" (its own docstring: "None ... treated as
    # no change"). Reading `rung` off that label would therefore wrongly
    # claim rung 0 for the true ungoverned path; guarded on `position`
    # (the real `RulePosition`, or lack of one) instead, matching
    # `app.workflows.gate`'s own `rung = position.rung if position is not
    # None else None` for an ungoverned flag's exception row. A secondary
    # rule reads `position.rung` the exact same way `gate.py` does --
    # never `ladder.rung_from_position(redline.position)`, which is the
    # PRIMARY rule's own current rung label and names nothing for a
    # secondary rule's own (never engaged) ladder.
    rung = (
        (position.rung if position is not None else None)
        if secondary
        else (ladder.rung_from_position(redline.position) if position is not None else None)
    )

    # Bug fix (this task): computed here, ahead of approver resolution
    # (moved up from below, where it was previously only used for the
    # exception row's own `zone` column) -- *effective_zone* is the REAL
    # final zone this acceptance carries (zone_override, when the caller
    # passed one, else *position*'s own declared zone), never the flag's
    # own GENERATION-time zone. The approver lookup immediately below now
    # routes on this too, not just the persisted `zone` column: an
    # outcome="modified" edit that escalates a yellow (or green) rung's
    # residual all the way to red must be able to route to a stricter
    # approver (e.g. general_counsel) than the flag's original, lower
    # zone would have resolved to.
    #
    # No position at all (the ungoverned path): the caller is always
    # expected to supply *zone_override* itself (from the flag's own
    # `zone`) -- the trailing "red" last-resort fail-safe default (matching
    # `app.workflows.gate`'s own `flag.zone or "red"`) is never reached by
    # either call site today, rather than an AttributeError on
    # `position.zone`.
    effective_zone = zone_override or (position.zone if position is not None else None) or "red"

    if flag is not None:
        flag_dto = FlagDTO.model_validate(flag)
        # Bug fix (this task): route the approver against *effective_zone*
        # rather than the flag's own stored (generation-time) zone when
        # the two differ -- mirrors `app.workflows.gate`'s own
        # `_create_approval_requests`/`resolve_zone_override` idiom
        # (`flag.model_copy(update={"zone": override_zone})`) exactly.
        # `workflow._resolve_floor`'s own re-resolution at APPROVAL time
        # applies the matching override (from the row's own persisted
        # `zone`, set from this same `effective_zone` a few lines below),
        # so both sides of a decision agree on which zone -- and therefore
        # which approver/floor -- actually governs this exception.
        routing_flag_dto = (
            flag_dto.model_copy(update={"zone": effective_zone})
            if effective_zone != flag_dto.zone
            else flag_dto
        )
        contract = await contract_repo.get_contract(session, redline.contract_id)
        context = (contract.context if contract is not None else None) or {}
        approver: Approver = await resolver.resolve_for_flag(session, routing_flag_dto, context)
    else:
        approver = Approver(role_key=None, role_id=None, sla_hours=None)

    sla_due_at = (
        datetime.now(UTC) + timedelta(hours=approver.sla_hours) if approver.sla_hours else None
    )
    status = "requested" if approver.role_id is not None else "unassigned"
    required_info = _required_info_list(approver.required_info)
    agreed_text = final_text or redline.replacement_text
    if secondary:
        # Never "Accepted '{position.label}'" -- that phrasing describes a
        # ladder rung this redline itself offered and the reviewer chose.
        # A secondary rule's own position was only ever what its flag
        # matched at generation time; nothing about it was offered or
        # chosen here. Never "reintroduced risk" either (found during this
        # review, advisor round 2) -- `effective_zone` can be yellow/red
        # purely from the position's own declared zone or the `partial`-
        # basis downgrade, neither of which is "the edit broke something";
        # neutral wording that just states the residual, same spirit as
        # the primary path's own "{zone} zone" phrasing.
        rationale = (
            f"Edited text leaves co-addressed rule {rule_key or 'ungoverned'} "
            f"at {effective_zone} residual risk."
        )
    elif position is not None:
        rationale = (
            f"Accepted '{position.label}' ({effective_zone} zone) "
            f"for rule {rule_key or 'ungoverned'}."
        )
    else:
        # No position was ever matched for this redline -- never claim a
        # position's own label, and never word this as a confirmed "match"
        # for a red line this call may only have fail-safed on (deleted,
        # or a type this module can't deterministically rescan). Names the
        # red line by its own key when the flag still carries one
        # (`layer1_structural._red_line_flag`'s own `detail["red_line_key"]`),
        # falling back to the same neutral "ungoverned" wording the gate
        # itself uses when even that isn't available.
        red_line_key = (
            (flag.detail or {}).get("red_line_key") if flag is not None and flag.detail else None
        )
        red_line_label = f"red line {red_line_key!r}" if red_line_key else "an ungoverned red line"
        rationale = f"Accepted edited text against {red_line_label} ({effective_zone} zone)."

    new_exception_id = uuid.uuid4()
    key = resolver.dedup_key(
        exception_id=new_exception_id,
        rule_key=rule_key,
        red_line_id=red_line_id,
        flag_id=flag_id_for_row,
        clause_key=clause_key,
    )

    existing = await exception_repo.get_open_exception_by_dedup_key(
        session, redline.contract_id, key
    )
    if existing is not None and existing.status == "approved":
        # Expiry is checked before *require_fresh_approval* gets a say --
        # an already-expired approval is never "covered" and never worth
        # withdrawing-and-reopening either; either way it is materialised
        # to ``expired`` and treated as absent, same as the plain-accept
        # path always did.
        if existing.expires_at is not None and existing.expires_at <= datetime.now(UTC).date():
            await exception_repo.materialize_expired_exceptions(session, now=datetime.now(UTC))
            existing = None
        elif not require_fresh_approval:
            redline.rationale = {
                **(redline.rationale or {}),
                "covered_by_exception": str(existing.id),
            }
            await session.flush()
            return
        else:
            # require_fresh_approval, unexpired, still approved: this
            # approval was granted for whatever text the redline carried
            # *before* the edit. Never mutate it in place into looking
            # like a fresh request for the new text -- that would both
            # destroy the old approval's own record (``agreed_text``,
            # ``expires_at``, ``decided_*``/``approved_*``) and, if this
            # row had separately been auto-suspended by
            # ``_suspend_exception_for_acceptance`` while still approved,
            # leave a stale ``suspended_at`` behind on what would become a
            # freshly-``requested`` row -- a combination
            # ``response_runner._suspended_exception_for_redline`` reads
            # as "the suspended row for this deviation" from
            # ``suspended_at is not None`` alone, which could let a later,
            # unrelated counterparty acceptance silently withdraw a live
            # approval request nobody has actually approved yet.
            #
            # Instead, explicitly close this exact row out as
            # ``withdrawn`` -- one of ``ck_playbook_exception_status``'s
            # own allowed values, and outside
            # ``uq_playbook_exception_contract_dedup_open``'s
            # ``WHERE status IN (...)`` scope, so it no longer blocks a
            # new open row for the same ``dedup_key`` -- and fall through
            # to insert a brand new row below for the edited text, via the
            # exact same construction the "no existing row at all" branch
            # already uses. The old row's ``agreed_text``/``expires_at``/
            # ``decided_*``/``approved_*`` are left untouched: they
            # describe the approval that was actually granted, which this
            # edit does not retroactively unmake.
            existing.status = "withdrawn"
            supersede_note = (
                "Superseded by an edited acceptance of the same deviation; "
                f"see exception {new_exception_id} for the edited text."
            )
            existing.decision_note = (
                f"{existing.decision_note}\n{supersede_note}"
                if existing.decision_note
                else supersede_note
            )
            existing.suspended_at = None
            existing.suspended_reason = None
            await session.flush()
            existing = None

    # `position.rule_id` stays the primary source whenever *position*
    # exists, byte-for-byte as before this change. With no position, the
    # loaded flag's own `matched_rule_id` is used instead -- never *rule*
    # (the caller's own position-less call site always passes that as
    # `None`, same as `_lookup_rule_and_position` always returns when
    # there is no position to resolve one from) -- matching
    # `app.workflows.gate`'s own `rule_id=flag.matched_rule_id` for a
    # position-less row. This keeps a *rule-scoped* red line's rule link
    # intact even when its redline has no position (a deleted/unresolved
    # position row, not only a flag with no `rule_key` at all); it is
    # `None` only when the flag itself has none, matching the genuinely
    # ruleless case.
    exception_rule_id = (
        position.rule_id
        if position is not None
        else (flag.matched_rule_id if flag is not None else None)
    )
    exception_position_id = position.id if position is not None else None

    if existing is not None:
        # An open (requested/unassigned) row for the same dedup_key already
        # exists -- e.g. the gate's own producer got there first, or an
        # earlier accept-time call already opened one. Update it in place
        # rather than inserting a second row for the same deviation. (An
        # ``approved`` row never reaches this branch any more: the block
        # above either treats it as already-covered, materialises it as
        # expired, or withdraws it and inserts a fresh row instead.)
        existing.flag_id = flag_id_for_row
        existing.rule_id = exception_rule_id
        existing.rule_key = rule_key
        existing.position_id = exception_position_id
        existing.clause_key = clause_key
        existing.rung = rung
        existing.zone = effective_zone
        existing.agreed_text = agreed_text
        existing.parameter_values = parameter_values
        existing.approver_role_id = approver.role_id
        existing.floor_role_key = approver.floor_role_key
        existing.sla_due_at = sla_due_at
        existing.required_info = required_info
        existing.rationale = rationale
        existing.status = status
        # Clear a stale green-residual suspension (task 6.3) left over from
        # an earlier accept/gate cycle on this exact row -- this call is
        # about to overwrite its zone/agreed_text/status for the *current*
        # decision, so a suspension computed against a previous cycle's
        # text/zone no longer describes it. A no-op for a row that was
        # never suspended (both fields are already ``None``).
        existing.suspended_at = None
        existing.suspended_reason = None
        await session.flush()
        return

    exception = PlaybookException(
        id=new_exception_id,
        contract_id=redline.contract_id,
        review_run_id=redline.review_run_id,
        rule_id=exception_rule_id,
        rule_key=rule_key,
        position_id=exception_position_id,
        flag_id=flag_id_for_row,
        clause_key=clause_key,
        rung=rung,
        dedup_key=key,
        zone=effective_zone,
        agreed_text=agreed_text,
        parameter_values=parameter_values,
        approver_role_id=approver.role_id,
        floor_role_key=approver.floor_role_key,
        sla_due_at=sla_due_at,
        required_info=required_info,
        rationale=rationale,
        status=status,
    )
    await exception_repo.create_exception(session, exception)


async def _suspend_exception_for_acceptance(
    session: AsyncSession,
    redline: Redline,
    rule: PlaybookRule | None,
) -> None:
    """Task 6.3 / N15, R7, D8: a GREEN residual at accept time **suspends**
    the open ``playbook_exception`` for this deviation instead of creating
    or updating it the ordinary way (``_create_exception_for_acceptance``)
    -- and never withdraws it, per D8's own decision. Only ``suspended_at``/
    ``suspended_reason`` are written; ``status`` is left exactly as it was
    (``requested``/``unassigned``/``approved``), matching
    ``app.services.approvals.workflow``'s own suspension contract (its
    module docstring, "Suspension (D8, task 6.3)"). The close-on-
    confirmation half -- actually resolving a suspended exception once
    something later confirms the counterparty took the text -- is
    explicitly out of scope here; it lands in task 9.3.

    Computes the same ``dedup_key`` ``_create_exception_for_acceptance``
    would for this exact redline/flag/rule, so this reaches the gate's own
    row (the common case: the gate already opened one in ``requested``/
    ``unassigned`` status when the flag was first raised, well before any
    accept decision) or an earlier accept-time row for the same deviation.
    When no open row exists at all, there is nothing to suspend -- a
    silent no-op, never a fabricated new row created just to immediately
    suspend it (plan §0 item 10: suspension only ever applies to a real,
    already-open request).
    """
    flag: Flag | None = None
    if redline.flag_id is not None:
        flag = await session.get(Flag, redline.flag_id)

    rule_key = None
    if flag is not None and flag.rule_key:
        rule_key = flag.rule_key
    elif rule is not None and rule.rule_key:
        rule_key = rule.rule_key

    red_line_id = flag.red_line_id if flag is not None else None
    clause_key = redline.clause_key
    key = resolver.dedup_key(
        exception_id=uuid.uuid4(),
        rule_key=rule_key,
        red_line_id=red_line_id,
        flag_id=redline.flag_id,
        clause_key=clause_key,
    )
    existing = await exception_repo.get_open_exception_by_dedup_key(
        session, redline.contract_id, key
    )
    if existing is None:
        return
    existing.suspended_at = datetime.now(UTC)
    existing.suspended_reason = "green_residual"
    await session.flush()


async def _withdraw_gate_exception(
    session: AsyncSession,
    redline: Redline,
    *,
    rule_key: str | None,
    red_line_id: uuid.UUID | None,
    flag_id: uuid.UUID | None,
    clause_key: Any | None,
    reason: str,
) -> None:
    """Close out an open (``requested``/``unassigned``) ``playbook_exception``
    for this exact dedup_key when ``record_decision``'s own final
    reconciliation (this task's bug fix) determines the decision's real
    outcome doesn't need it after all.

    Most commonly this is the row ``app.workflows.gate.
    _create_approval_requests`` opened speculatively the moment a non-green
    flag was first raised during review -- well before any human decision
    landed on the redline it belongs to. Without this, a flag raised
    yellow/red whose redline is later accepted onto a different, safe rung,
    edited clean, or rejected outright leaves that provisional row open
    forever: a contract where every clause was ultimately resolved safely
    could still be covered in old, orphaned, permanently-open exception
    rows from the gate's initial pass.

    The dedup_key is built the exact same way the gate itself builds it
    (``flag.rule_key``/``flag.red_line_id``/``flag.id``/``flag.clause_key``
    -- never the rule-id fallback ``_create_exception_for_acceptance``
    applies for its own *created* row) so this reliably finds that row, and
    only that row, every caller passes a real ``Flag`` row's own fields.

    Deliberately narrow about what it will touch:

    - Only a row still **open** (``requested``/``unassigned``) is a
      candidate at all -- an ``approved`` row (a human already acted on the
      provisional request before this decision landed) is left exactly as
      it is, and a terminal row (``rejected``/``expired``/``withdrawn``)
      has nothing left to close.
    - A row with its own ``agreed_text`` already set is skipped outright --
      the gate itself never writes that column (``_create_approval_
      requests``' own ``PlaybookException`` construction has no such field
      at all); only the accept path
      (``_create_exception_for_acceptance``) does. An open row carrying one
      therefore belongs to a *different*, already-accepted decision that
      happens to share this exact dedup_key (e.g. two redlines both
      addressing the same rule_key on the same clause_key), never this
      decision's own still-speculative gate row -- it must never be
      withdrawn out from under that other decision.
    - A row already suspended (task 6.3's green-residual accept-time
      suspension, D8) is left alone too -- D8's own decision is "suspend,
      never withdraw", and this reconciliation has no business overriding
      a different task's deliberate choice.

    Goes through ``workflow.withdraw_exception`` -- its own
    ``requested``/``unassigned`` -> ``withdrawn`` transition is already
    exactly the move needed here, under the same row lock/flush/
    suspension-clearing the rest of the approvals state machine uses, with
    a free-text, self-asserted ``decided_by`` and no role check at all
    (``workflow``'s own module docstring: "Identity is self-asserted") --
    a system-driven close needs nothing more than naming itself as the
    actor. ``decision_note`` isn't a parameter of that function, so it's
    set directly on the row it returns, right after.
    """
    key = resolver.dedup_key(
        exception_id=uuid.uuid4(),
        rule_key=rule_key,
        red_line_id=red_line_id,
        flag_id=flag_id,
        clause_key=clause_key,
    )
    existing = await exception_repo.get_open_exception_by_dedup_key(
        session, redline.contract_id, key
    )
    if existing is None or existing.status not in ("requested", "unassigned"):
        return
    if existing.agreed_text is not None or existing.suspended_at is not None:
        return
    withdrawn = await workflow.withdraw_exception(
        session,
        existing.id,
        decided_by="system:redline_decision_reconciliation",
    )
    withdrawn.decision_note = reason
    await session.flush()


async def _resolve_secondary_flag(
    session: AsyncSession,
    redline: Redline,
    sec_rule_key: str,
    sec_position_id: str | None,
) -> Flag | None:
    """Recover the secondary rule's own originating ``Flag`` row (task
    5.6/5.11 gap, advisor-reviewed), from ``rationale["addressed_flag_ids"]``
    -- generate.py's docstring around line 1737 names this exact machinery.
    Never a fallback to ``redline.flag_id``, which only ever names the
    PRIMARY flag.

    More than one flag on this clause can share the secondary rule's own
    rule_key (e.g. a deviation flag and a separate red-line flag both
    matched against the same rule) -- found during this review (advisor
    round 2): matching purely on ``position_id`` (``persist._rule_
    provenance_entries`` freezes the *first* such flag's own ``position_id``
    into the ``addressed_rules`` entry) would silently route through
    whichever flag happened to be first, even when a *different* candidate
    is the one that actually must never be routed below
    ``general_counsel`` (a ``block`` red line or a non-negotiable
    deviation) -- exactly the case this feature exists to catch. Instead,
    among every candidate whose own ``rule_key`` matches, the single
    strictest one is picked: worst zone first, then whether it carries its
    own ``red_line_id``/``non_negotiable`` (the hard-override triggers
    ``resolve_for_flag`` itself checks first), and only as a final
    tie-break the one matching *sec_position_id* (the frozen provenance's
    own hint, for an exact repeat of what persist.py selected when nothing
    else disambiguates). Returns ``None`` when nothing matches at all --
    the caller's own documented fallback (an unrouted/unassigned
    exception) applies from there.
    """
    addressed_flag_ids = (redline.rationale or {}).get("addressed_flag_ids") or []
    if len(addressed_flag_ids) <= 1:
        return None

    candidates: list[Flag] = []
    for raw_id in addressed_flag_ids[1:]:
        try:
            flag_id = uuid.UUID(str(raw_id))
        except (ValueError, TypeError):
            continue
        candidate = await session.get(Flag, flag_id)
        if candidate is not None and candidate.rule_key == sec_rule_key:
            candidates.append(candidate)

    if not candidates:
        return None
    return max(
        candidates,
        key=lambda c: (
            _ZONE_RANK.get(c.zone, -1),
            c.red_line_id is not None or bool(getattr(c, "non_negotiable", False)),
            str(c.position_id) == sec_position_id if sec_position_id else False,
        ),
    )


async def _rescan_secondary_rules_for_modified(
    session: AsyncSession, redline: Redline
) -> list[dict]:
    """Re-check every *secondary* rule this redline addresses (task 5.6's
    ``rationale["addressed_rules"]``, entries after index 0) against the
    just-edited ``redline.replacement_text`` -- found during jump-to-
    rung's own review: the primary rule's residual is kept fresh by
    ``_reselect_objection_and_revalidate``, but an edit changes the text
    for every rule it addresses, not only the primary one, and a
    secondary rule's residual was never recomputed at all.

    Each secondary entry carries only ``rule_id``/``position_id`` (no
    ``flag_id`` -- ``persist._rule_provenance_entries`` never stored one
    for a secondary rule), so ``residual.compute_residual`` is called
    with ``flag=None``: the declared-zone-vs-red-line-rescan check still
    runs in full (the one this function exists to catch -- an edit that
    reintroduces a secondary rule's own red line), while the
    flag-dependent breaching-value/rung-value checks are skipped, same as
    they would be with no flag to supply them.

    Writes each result into ``rationale["residual"][rule_key]`` (merging,
    never discarding the primary's own entry) and, for any that comes
    back yellow/red, appends a ``validation_warnings`` entry -- picked up
    by ``record_decision``'s own quality-signal gate immediately after
    this runs, so an edit that degrades a secondary rule needs the same
    ``acknowledge_warnings=True`` a primary-rule degradation would.

    Gap found in review (task 5.6/5.11, advisor-reviewed): that warning
    alone is dismissable by ``acknowledge_warnings=True`` in the very same
    call that introduced the breach -- unlike the PRIMARY rule's own
    equivalent degradation, which opens a real ``PlaybookException`` a
    human approver has to act on. Fixing that for real requires resolving
    the secondary rule's own approver (``resolver.resolve_for_flag``) and
    ``dedup_key``, both of which depend on the flag/rule context this
    function has already loaded -- but it must never create or reopen an
    exception itself: it runs *before* ``record_decision``'s own
    quality-signal and ladder-hold gates, and an exception opened here
    would survive even a decision the caller goes on to refuse. Instead,
    this returns one dict per degraded secondary rule --
    ``{"rule_key", "rule", "position", "zone", "flag"}`` -- for
    ``record_decision`` to act on once its own gates have had their say.
    The warning itself is kept unchanged (still appended, still what the
    acknowledge gate reacts to) -- it remains a useful same-response
    signal, but no longer the only thing standing between the reviewer and
    the breach: the exception this function's return value now lets
    ``record_decision`` open is the real gate.

    Bug fix (this task): secondary-rule gate-row reconciliation (closing
    out a secondary rule's own provisional exception when it turns out
    clean) is handled separately, directly off each recovered flag's own
    fields -- see ``record_decision``'s own final reconciliation sweep --
    rather than through this function's own rescan of the frozen
    ``addressed_rules`` snapshot, which only ever runs for a "modified"
    decision (this function's own name and docstring above) and, even
    then, skips any secondary entry whose own rule never resolved in the
    first place (``persist._rule_provenance_entries`` itself writes the
    snapshot at generation time regardless of outcome, so it is not the
    snapshot itself that is "modified"-only, only this rescan of it).
    This function's own return shape is therefore unchanged.
    """
    stored_entries = (redline.rationale or {}).get("addressed_rules") or []
    if len(stored_entries) <= 1:
        return []

    prior_rationale = redline.rationale if isinstance(redline.rationale, dict) else {}
    residuals = dict(prior_rationale.get("residual") or {})
    new_warnings: list[dict] = []
    degraded: list[dict] = []
    # Seeded with the primary entry's own rule_key -- defensive, never
    # actually reachable through persist.py's own dedup-by-rule_key
    # bookkeeping (the primary's rule_key is never repeated among
    # `stored_entries[1:]` by construction), but this loop only ever reads
    # the frozen snapshot, so it costs nothing to guard against a
    # malformed one explicitly rather than trust that invariant silently.
    seen_rule_keys: set[str] = set()
    if stored_entries and isinstance(stored_entries[0], dict):
        primary_entry_rule_key = stored_entries[0].get("rule_key")
        if primary_entry_rule_key:
            seen_rule_keys.add(primary_entry_rule_key)

    for entry in stored_entries[1:]:
        if not isinstance(entry, dict):
            continue
        sec_rule_key = entry.get("rule_key")
        if not sec_rule_key or sec_rule_key in seen_rule_keys:
            continue
        seen_rule_keys.add(sec_rule_key)

        sec_rule_id = entry.get("rule_id")
        sec_position_id = entry.get("position_id")
        if not sec_rule_id or not sec_position_id:
            continue
        try:
            rule = await playbook_repo.get_rule_with_children(session, uuid.UUID(str(sec_rule_id)))
            position = await playbook_repo.get_rule_position(
                session, uuid.UUID(str(sec_position_id))
            )
        except (ValueError, TypeError):
            continue
        if rule is None or position is None:
            continue

        new_residual = residual.compute_residual(rule, position, None, redline.replacement_text)
        if new_residual is None:
            continue
        if new_residual.get("basis") == "partial" and new_residual["zone"] == "green":
            new_residual["zone"] = "yellow"
        residuals[sec_rule_key] = new_residual
        if new_residual["zone"] in ("yellow", "red"):
            new_warnings.append(
                {
                    "code": "secondary_rule_residual_elevated",
                    "rule_key": sec_rule_key,
                    "zone": new_residual["zone"],
                }
            )
            flag = await _resolve_secondary_flag(session, redline, sec_rule_key, sec_position_id)
            degraded.append(
                {
                    "rule_key": sec_rule_key,
                    "rule": rule,
                    "position": position,
                    "zone": new_residual["zone"],
                    "flag": flag,
                }
            )

    rationale_updates: dict = {"residual": residuals}
    if new_warnings:
        rationale_updates["validation_warnings"] = [
            *new_warnings,
            *(prior_rationale.get("validation_warnings") or []),
        ]
    redline.rationale = {**prior_rationale, **rationale_updates}
    await session.flush()
    return degraded


async def record_decision(
    session: AsyncSession,
    redline: Redline,
    counterparty_id: uuid.UUID | None,
    clause_type: str,
    outcome: str,
    final_text: str | None,
    acknowledge_warnings: bool = False,
    original_clause_text: str | None = None,
    clause_heading_text: str | None = None,
) -> tuple[Redline, DecisionEvent]:
    """Update redline status + append NMS DecisionEvent. Flushes. Returns both.

    ``counterparty_id`` may be None (task 4.6 item 6 — unknown
    counterparty is no longer papered over with a zero/nil UUID; the
    column is nullable instead).

    Task 4.6 items 4 and 5: the DecisionEvent records ``rule_id``,
    ``rule_key``, ``position_id`` and ``playbook_version_id`` looked up
    from the redline's current rung, and an accepted decision on a
    yellow-zone rung creates a ``playbook_exception`` in ``requested``
    status.

    Plan §B2 C1: an "accepted" decision is refused with ``LadderHoldError``
    when the redline's own ``rationale.ladder_notices.hold_reason`` is set
    and the redline sits at any rung other than 0 — a held ladder never
    had alternatives generated for it, so this should not normally be
    reachable, but it is checked here (before any state changes) rather
    than trusted, matching the fail-safe direction (plan §0 item 10).

    Plan P1-D: only a redline still in ``status == 'proposed'`` may be
    decided — a second decision on an already-decided redline raises
    ``RedlineNotProposedError`` instead of creating a second
    ``decision_event``/``playbook_exception`` pair.

    Task 5.6 / P2-C + C5: when ``redline.rationale["addressed_rules"]``
    carries more than this redline's own primary rule (``persist.py``'s
    frozen per-rule provenance snapshot from generation time -- see
    ``persist._rule_provenance_entries``), one more ``DecisionEvent`` is
    appended per other distinct rule_key, each carrying *that* rule's own
    provenance rather than the primary rule's current rung. These never
    re-resolve against the database at decision time -- a toggle/refine
    between generation and decision legitimately moves the primary rule's
    own rung, but a secondary rule's provenance is exactly what it was
    when this redline was generated, and nothing since has re-evaluated it.

    Task 5.11 / P2-K: an "accepted" outcome is refused with
    ``AcknowledgeRequiredError`` when the redline's own ``rationale``
    carries `interference_detected`, a non-empty `validation_warnings`,
    or `unanchored`, unless ``acknowledge_warnings`` is True. Checked
    before any state changes, same fail-safe ordering as the ladder-hold
    check right below -- surfacing the signal, not blocking it, so the
    caller can always proceed by re-sending with the flag set. A
    "rejected" outcome never needs this: there is no adopted text to have
    silently accepted a flaw in.

    P3 "'Modified' outcome" (owner-approved): ``outcome="modified"`` is a
    reviewer edit applied and accepted in the same call. *final_text* (the
    edited text) is written onto ``redline.replacement_text`` -- unlike
    the pre-existing ``final_text`` on an "accepted" decision, which was
    only ever recorded on the ``DecisionEvent`` for audit and never
    actually applied to the redline -- then ``_reselect_objection_and_
    revalidate`` re-runs the render/interference check, the deterministic
    validators, and (same function, see its own docstring) ``rationale
    ["residual"]`` against the *edited* text (``original_clause_text`` is
    required for this; its absence is a caller error, not a 409, since
    the route always has the clause in hand by the time it gets here), so
    every check below this point (the quality-signal gate, the
    ladder-hold gate, and the green-residual exception-suspend decision
    near the end of this function) is already evaluated fresh against
    what the reviewer actually kept, never against the model's original,
    now-superseded proposal. ``redline.status`` still ends up
    ``"accepted"``, never ``"modified"`` -- only ``decision_event.outcome``
    carries that value (migration 039) -- so every existing
    ``status == 'accepted'`` consumer (``response_runner.py``,
    ``v_tabular_review``) keeps working unchanged.

    Found during jump-to-rung's own review, fixed in the same pass:

    - **The server, not the caller, decides what counts as modified.**
      ``outcome="accepted"`` sent together with a *final_text* that
      differs from ``redline.replacement_text`` is silently promoted to
      ``outcome="modified"`` before anything else runs -- otherwise a
      caller could get every one of the checks above waived just by
      mislabelling an edit as a plain accept, since a plain accept never
      re-validates or recomputes residual against *final_text* at all
      (it is recorded on the ``DecisionEvent`` for audit only).
    - **A green rung can be edited into real risk too.** The exception
      decision near the end of this function no longer only looks at
      ``position.zone == "yellow"`` -- it reads the *freshly recomputed*
      residual (``rationale["residual"][rule_key]``, kept current by
      ``_reselect_objection_and_revalidate``) and treats a yellow/red
      residual on an originally-green rung the same as a yellow rung:
      an exception is opened, with its own ``zone`` set to the residual's
      (the real risk), not the rung's now-stale declared one.
    - **A clean GREEN residual on a "modified" decision is not, by
      itself, evidence the edit is safe.** ``compute_residual`` can only
      ever report a problem it actually found; when a rule's single
      deciding parameter can't be pinned down at all (ambiguous/absent
      ``flag.parameter_values``), its own presence/absence checks never
      ran, and the "green, basis='full'" it returns is indistinguishable
      from "nothing was checked" (found during *this* review, fixing a
      gap ``residual.py``'s own docstring already calls out but never
      closes). ``_reselect_objection_and_revalidate``'s own
      ``downgrade_partial_residual`` branch now also re-parses the edited
      text's own value with ``validators.worst_candidate_zone`` and zones
      it directly -- a positive confirmation, not just "nothing broke" --
      before a GREEN-declared rung's residual is trusted as green;
      anything less (no single deciding parameter, or a re-parsed zone
      that isn't green) is downgraded to yellow, reaching the same
      exception path above. A missing residual entry altogether (e.g.
      ``rule.rule_key`` was ``None``) gets the same yellow fail-safe
      right in this function, for "modified" only -- never for a plain,
      unedited "accepted".
    - **An old approval never silently covers new text.** When the
      outcome is "modified", ``_create_exception_for_acceptance`` is
      told ``require_fresh_approval=True``, which skips its "already
      approved, nothing to do" short-circuit; if that row is still
      ``approved`` and unexpired, it is withdrawn (preserving its own
      ``agreed_text``/decision history) and a brand new row is opened for
      the edited text (see that function's own docstring for why this is
      a withdraw-and-insert rather than reopening the approved row in
      place) -- a prior approval of different wording must never stand in
      for approving this wording, and must never have its own record of
      what it actually approved silently overwritten either.
    - **Secondary rules are rescanned too, not just the primary one.**
      When a redline's ``rationale["addressed_rules"]`` names more than
      one rule (task 5.6), an edit changes the text for all of them, not
      only the primary. ``_rescan_secondary_rules_for_modified`` reruns
      each secondary rule's own residual against the edited text and
      surfaces a ``validation_warnings`` entry for any that comes back
      yellow/red -- caught by the quality-signal gate just below like any
      other warning, so an edit that reintroduces a *secondary* rule's
      red line needs the same ``acknowledge_warnings=True`` a primary one
      would.
    - **A degraded secondary rule now also gets a real exception, not
      just a dismissable warning** (gap found in review, advisor-reviewed
      plan): acknowledging the warning above used to be the *only* gate --
      a reviewer could introduce a secondary-rule breach and wave it away
      with ``acknowledge_warnings=True`` in the very same call, with no one else
      ever looking at it, unlike the PRIMARY rule's own equivalent
      degradation (which always opens/reopens a real
      ``PlaybookException``). Once every gate above has had its say (this
      must never happen inside ``_rescan_secondary_rules_for_modified``
      itself, which runs before them), one ``_create_exception_for_
      acceptance`` call per secondary rule ``_rescan_secondary_rules_for_
      modified`` reported as degraded opens/reopens a real exception for
      it, routed to that rule's own approver whenever its own originating
      flag can be recovered (``_resolve_secondary_flag``, via
      ``rationale["addressed_flag_ids"]`` -- see ``generate.py``'s own
      docstring around that machinery) and otherwise to an unassigned,
      documented fallback (never a borrow of the primary's own flag/
      approver). The warning itself is left exactly as it was -- it is
      still a same-response signal worth surfacing immediately, but
      acknowledging it no longer discharges anything by itself: the
      exception this now also opens is the real approval requirement,
      exactly mirroring how the primary rule's own yellow/degraded-green
      exception already works alongside its own warning.
    - **The pre-edit text is preserved**, not overwritten and lost:
      ``rationale["original_proposal_text"]`` (set once, from the very
      first generation) and ``rationale["edit_history"]`` (one entry per
      "modified" decision, each the text it replaced) are both written
      before ``redline.replacement_text`` is overwritten.
    - **A position-less redline's edit is checked too, not silently
      skipped.** Every check in the big ``position is not None`` block
      above never runs at all when ``position`` is ``None`` (no
      ``RulePosition`` ever existed, or the one it pointed at no longer
      resolves), which used to mean an edit could reintroduce the exact
      red line the flag was raised for with no approval gate whatsoever.
      A sibling ``elif`` branch re-fetches the flag's own ``red_line_id``
      and re-scans the *edited* text against that one red line
      (``residual.red_line_requires_approval`` -- deterministic
      phrase/regex, fail-safe to "needs approval" for anything semantic or
      unresolvable); a match opens/updates the exception exactly like the
      rule-backed path would, with ``position_id`` ``None`` on the row,
      ``rule_id`` from the flag's own ``matched_rule_id`` (``None`` only
      for a genuinely ruleless flag), and ``zone`` from the flag's own
      zone. Scoped to "modified" only, same as every other edit-only check
      here -- a plain, unedited "accepted" on this same redline is
      completely unaffected.
    """
    _require_proposed(redline)

    if outcome == "accepted" and final_text and final_text != redline.replacement_text:
        outcome = "modified"

    # Task 5.6/5.11 gap fix (advisor-reviewed): populated only when
    # outcome == "modified" (below) -- each dict names a secondary rule
    # whose residual degraded on the edited text, for a real
    # `playbook_exception` to be opened/reopened for it once every gate
    # below has had its say (never here -- see
    # `_rescan_secondary_rules_for_modified`'s own docstring for why).
    secondary_degradations: list[dict] = []

    if outcome == "modified":
        if not final_text or original_clause_text is None:
            # Never reachable via the API for a caller that actually sent
            # outcome="modified" itself: `DecisionRequest`'s own validator
            # already requires `final_text` for it, and the route always
            # resolves the clause (409 `clause_gone`) before calling this
            # far. Reachable for the accepted->modified promotion just
            # above when the clause is gone -- same fail-safe response
            # either way: refuse rather than silently keep treating a
            # changed final_text as an unchecked plain accept.
            raise ValueError(
                f"Redline {redline.id}: outcome='modified' requires both final_text "
                "and the clause's original text"
            )
        prior_rationale_for_audit = redline.rationale if isinstance(redline.rationale, dict) else {}
        edit_history = [
            *(prior_rationale_for_audit.get("edit_history") or []),
            {
                "text": redline.replacement_text,
                "replaced_at": datetime.now(UTC).isoformat(),
            },
        ]
        audit_updates = {"edit_history": edit_history}
        if "original_proposal_text" not in prior_rationale_for_audit:
            audit_updates["original_proposal_text"] = redline.replacement_text
        redline.rationale = {**prior_rationale_for_audit, **audit_updates}

        # Heading-repair fix: *final_text* is reviewer-typed and must
        # NEVER be rewritten -- the reviewer gets exactly what they
        # typed, byte-for-byte, always. Only a read-only check: does
        # *final_text* drop the clause's own heading the same way
        # `targeting.repair_heading`'s own case 4 (the bug case) would
        # detect? If so, a `heading_dropped` warning is attached via the
        # same `extra_warnings` mechanism every other validation warning
        # already uses here -- never a separate storage shape.
        heading_extra_warnings: list[dict] = []
        if targeting.heading_dropped(clause_heading_text, original_clause_text, final_text):
            heading_extra_warnings.append({"code": "heading_dropped"})
        # Same read-only reasoning as heading_dropped just above --
        # final_text is reviewer-typed and never rewritten, only checked.
        if targeting.subclause_markers_missing(
            clause_heading_text, original_clause_text, final_text
        ):
            heading_extra_warnings.append({"code": "subclause_marker_missing"})

        redline.replacement_text = final_text
        await _reselect_objection_and_revalidate(
            session,
            redline,
            original_clause_text,
            downgrade_partial_residual=True,
            extra_warnings=heading_extra_warnings or None,
        )
        secondary_degradations = await _rescan_secondary_rules_for_modified(session, redline)

    rationale_for_signals = redline.rationale or {}
    has_quality_signal = (
        bool(rationale_for_signals.get("interference_detected"))
        or bool(rationale_for_signals.get("validation_warnings"))
        or bool(rationale_for_signals.get("unanchored"))
    )
    if outcome in ("accepted", "modified") and has_quality_signal and not acknowledge_warnings:
        raise AcknowledgeRequiredError(
            f"Redline {redline.id} has an unacknowledged quality signal "
            "(interference_detected/validation_warnings/unanchored) -- "
            "resend with acknowledge_warnings=True to accept anyway"
        )
    ladder_notices = (redline.rationale or {}).get("ladder_notices") or {}
    hold_reason = ladder_notices.get("hold_reason")
    if (
        outcome in ("accepted", "modified")
        and hold_reason
        and ladder.rung_from_position(redline.position) != 0
    ):
        raise LadderHoldError(
            f"Cannot accept redline {redline.id} at rung "
            f"{redline.position!r} while its ladder is held ({hold_reason})"
        )

    # "modified" is stored as "accepted" on the redline itself (migration
    # 039's own docstring) -- only the DecisionEvent below carries the
    # literal "modified" value.
    redline.status = "accepted" if outcome == "modified" else outcome
    await session.flush()

    rule, position = await _lookup_rule_and_position(session, redline.position_id)
    primary_rule_key = rule.rule_key if rule is not None else None

    event = DecisionEvent(
        contract_id=redline.contract_id,
        counterparty_id=counterparty_id,
        clause_type=clause_type,
        position_offered=redline.position,
        recommended_stance=redline.stance_mode,
        outcome=outcome,
        final_text=final_text,
        rule_id=rule.id if rule is not None else None,
        rule_key=primary_rule_key,
        position_id=redline.position_id,
        playbook_version_id=rule.playbook_version_id if rule is not None else None,
    )
    event = await nms_repo.create_decision_event(session, event)

    def _optional_uuid(value: object) -> uuid.UUID | None:
        """Parse a stored rationale field back into a UUID, fail-safe.

        ``persist.py``'s ``rationale["addressed_rules"]`` entries store
        every id as a plain string (JSON-serialisable rationale).
        ``None``/empty/unparsable never raises here -- a malformed or
        absent value just means this secondary event's corresponding
        field stays ``None``, matching the fail-safe direction (plan §0
        item 10) rather than aborting the whole decision over one bad
        snapshot field. Nested here (rather than a module-level helper)
        since this task's ``Owns`` list restricts this file's diff to
        ``record_decision`` alone.
        """
        if not value:
            return None
        try:
            return uuid.UUID(str(value))
        except (ValueError, TypeError):
            return None

    # `persist._rule_provenance_entries` always puts the primary rule's own
    # entry first (index 0) -- skip it by position, not by matching
    # `primary_rule_key` against the entry's stored rule_key. The two can
    # legitimately disagree: `primary_rule_key` is resolved fresh, right
    # above, from `redline.position_id` (its *current* rung); if that
    # position row has since been deleted, the fresh lookup returns
    # `rule=None`/`primary_rule_key=None` while the stored entry still
    # carries the real rule_key it had at generation time -- matching by
    # value would then treat it as an unseen "secondary" and double up the
    # primary's own event.
    seen_rule_keys = {primary_rule_key}
    stored_entries = (redline.rationale or {}).get("addressed_rules") or []
    for entry in stored_entries[1:]:
        if not isinstance(entry, dict):
            continue  # fail-safe: malformed rationale never raises here
        secondary_rule_key = entry.get("rule_key")
        if secondary_rule_key is None or secondary_rule_key in seen_rule_keys:
            continue
        seen_rule_keys.add(secondary_rule_key)
        secondary_event = DecisionEvent(
            contract_id=redline.contract_id,
            counterparty_id=counterparty_id,
            clause_type=clause_type,
            # Task 5.6 / C5: always "preferred", never `redline.position`
            # (the primary rule's own current rung, which a toggle may
            # have moved to `fallback_N`) -- a secondary rule's ladder was
            # never engaged by this redline at all, so there is no rung of
            # its own being "offered" here. This matches persist.py's own
            # secondary events at generation time, which record the same
            # fixed label -- the two must agree, or the same decision would
            # read two different "offered" positions depending only on
            # when it was recorded.
            position_offered=ladder.PREFERRED_POSITION,
            recommended_stance=redline.stance_mode,
            outcome=outcome,
            final_text=final_text,
            rule_id=_optional_uuid(entry.get("rule_id")),
            rule_key=secondary_rule_key,
            position_id=_optional_uuid(entry.get("position_id")),
            playbook_version_id=_optional_uuid(entry.get("playbook_version_id")),
        )
        await nms_repo.create_decision_event(session, secondary_event)

    # Bug fix (this task): captured out of the `if` block below into this
    # outer-scope variable so the final gate-reconciliation sweep (near the
    # end of this function) can read it regardless of which branch of that
    # `if`/`elif` chain actually ran -- `None` means "not applicable"
    # (position is None, so this redline's primary flag has no rung-based
    # zone at all to report).
    primary_effective_zone: str | None = None

    if outcome in ("accepted", "modified") and position is not None:
        # Task 6.3 / N15, R7, D8, extended during jump-to-rung's own
        # review (gap 1 above): this used to gate on `position.zone ==
        # "yellow"` alone, which meant an originally-GREEN rung edited
        # into real risk (`outcome="modified"`) had no approval path at
        # all -- the residual, kept fresh by
        # `_reselect_objection_and_revalidate`, is now read regardless of
        # the rung's own declared zone. `primary_rule_key` is read fresh
        # off `redline.position_id` right above (not the frozen
        # generation-time snapshot in `rationale["addressed_rules"]`), so
        # this looks up the residual entry for the rule this redline's
        # *current* rung actually belongs to -- consistent with
        # `rationale["active_rung"]`/the DecisionEvent just appended above,
        # both of which already read off the current rung the same way. A
        # missing/absent residual entry (no rule resolved at generation
        # time, a pre-6.3 row, or a basis this module simply never
        # computed) is NOT green by default -- the fail-safe direction
        # (plan §0 item 10) is the ordinary yellow-exception path, never a
        # guessed suspension.
        residual_entries = (redline.rationale or {}).get("residual") or {}
        residual_entry = (
            residual_entries.get(primary_rule_key)
            if isinstance(residual_entries, dict) and primary_rule_key is not None
            else None
        )
        residual_zone = residual_entry.get("zone") if isinstance(residual_entry, dict) else None
        declared_zone = position.zone
        # Bug fix (this task): the zone/clearance arithmetic below --
        # the "modified, no residual entry, declared green" fail-safe, the
        # worse-of-declared-and-residual effective zone, and the
        # "modified edit re-verifies a yellow rung clean" override -- is
        # extracted verbatim into `zone_clearance.compute_primary_zone` so
        # `app.services.export.gate` can compute the exact same "does this
        # flag currently need approval" verdict at export time, long after
        # this decision, without re-deriving it differently. A pure move:
        # every comment this used to carry inline now lives on that
        # function instead.
        effective_zone, primary_effective_zone, residual_zone = zone_clearance.compute_primary_zone(
            declared_zone, residual_zone, modified=(outcome == "modified")
        )

        if declared_zone == "yellow" and residual_zone == "green":
            # A YELLOW rung's own residual actually zones green. See
            # `zone_clearance.compute_primary_zone`'s own docstring for why
            # `outcome == "modified"` already set `primary_effective_zone`
            # to "green" above -- D8's own suspend-never-withdraw call
            # stands for the unedited case: suspend the open exception
            # instead of the ordinary create/update, never withdraw it.
            if outcome != "modified":
                await _suspend_exception_for_acceptance(session, redline, rule)
        elif declared_zone == "yellow" or residual_zone in ("yellow", "red"):
            # Ordinary yellow rung, or a GREEN rung whose edited text's
            # residual has degraded -- either way, real risk that needs
            # sign-off. `zone_override` carries the real (residual) risk
            # onto the exception row when the rung's own declared zone was
            # green; `require_fresh_approval` (gap 2) stops a prior
            # approval of different (pre-edit) text from silently
            # covering this edited text.
            await _create_exception_for_acceptance(
                session,
                redline,
                rule,
                position,
                final_text,
                zone_override=effective_zone if effective_zone != declared_zone else None,
                require_fresh_approval=(outcome == "modified"),
            )
    elif outcome == "modified" and position is None and redline.flag_id is not None:
        # The true ungoverned/red-line-only path (found during this
        # review): `position` is always `None` here -- there never was a
        # `RulePosition` for this redline -- so none of the yellow/
        # residual logic above, which all keys off *position*, ever runs.
        # But the reviewer's edit may still have reintroduced the exact
        # red line this flag was raised against in the first place, and
        # that must require the same approval exception a rule-backed
        # redline gets for a reintroduced red line. `rule` is already
        # `None` here (``_lookup_rule_and_position`` only ever resolves a
        # rule *from* a position, and there is none) -- but this branch is
        # reachable for a *rule-scoped* red line too, not only a genuinely
        # ruleless one: any flag whose own position never resolved (not
        # only one with no ``rule_key`` at all) reaches here with
        # ``position is None``. ``_create_exception_for_acceptance`` is
        # told about this: it falls back to the loaded flag's own
        # ``matched_rule_id`` for the row's ``rule_id`` rather than
        # losing that link just because *rule*/*position* are both
        # unavailable here.
        flag_for_rescan = await session.get(Flag, redline.flag_id)
        red_line_id_for_rescan = (
            flag_for_rescan.red_line_id if flag_for_rescan is not None else None
        )
        if red_line_id_for_rescan is not None:
            # `Flag.red_line_id` is the one piece of information a
            # ruleless flag still carries about what it was raised
            # against -- re-fetched fresh (never trusted from a stale
            # rationale snapshot) and re-scanned against the *edited*
            # text. `red_line_requires_approval` is deliberately
            # fail-safe: a deleted red line row, or one this module
            # cannot deterministically rescan (semantic), is treated the
            # same as a confirmed match -- never silently waved through
            # just because it couldn't be positively cleared.
            red_line = await playbook_repo.get_red_line(session, red_line_id_for_rescan)
            if residual.red_line_requires_approval(red_line, redline.replacement_text):
                await _create_exception_for_acceptance(
                    session,
                    redline,
                    rule,
                    None,
                    final_text,
                    zone_override=flag_for_rescan.zone or "red",
                    require_fresh_approval=True,
                )

    # Task 5.6/5.11 gap fix (advisor-reviewed): one real `playbook_exception`
    # per secondary rule `_rescan_secondary_rules_for_modified` found
    # degraded above -- deliberately OUTSIDE the `if position is not
    # None / elif` chain above, which is entirely about the PRIMARY rule's
    # own exception: a primary redline with no position at all (the
    # ungoverned/red-line-only `elif` branch, or neither branch at all)
    # can still have a degraded secondary, and that must not be skipped
    # just because the primary itself had nothing to file. Always empty
    # unless outcome == "modified" (the only place that populates it), so
    # this is a no-op for every other outcome, same as the rest of this
    # function's "modified"-only checks.
    for degraded in secondary_degradations:
        if degraded["rule_key"] == primary_rule_key:
            # Found during this review: a toggle/refine between generation
            # and decision could in principle move the primary rule's own
            # *current* rung onto the very rule a stale `addressed_rules`
            # entry still names as "secondary" (`primary_rule_key` here is
            # resolved fresh from `redline.position_id`, never the frozen
            # snapshot). Filing a second exception under the same
            # rule_key would share the primary's own dedup_key and
            # silently clobber whatever the primary branch above just
            # wrote. Never reachable through persist.py's own
            # dedup-by-rule_key bookkeeping in the ordinary case; skipped
            # here purely as a fail-safe, mirroring the DecisionEvent
            # loop's own `seen_rule_keys` guard above.
            continue
        await _create_exception_for_acceptance(
            session,
            redline,
            degraded["rule"],
            degraded["position"],
            final_text,
            zone_override=degraded["zone"],
            require_fresh_approval=True,
            secondary=True,
            secondary_flag=degraded["flag"],
            secondary_rule_key=degraded["rule_key"],
        )

    # Bug fix (this task): close out the gate's own speculative
    # `playbook_exception` row(s) for this redline's flag(s) whenever this
    # decision's ACTUAL final outcome turns out not to need an open
    # exception after all. `app.workflows.gate._create_approval_requests`
    # opens one such row, in `requested`/`unassigned` status, the moment
    # ANY non-green flag is first raised during review -- well before any
    # human decision lands on the redline it belongs to. Every other
    # branch above only ever CREATES/UPDATES/SUSPENDS an exception for the
    # cases that still need one; nothing above this point ever goes back
    # and closes one out for the cases that turn out NOT to.
    #
    # Scoped to the PRIMARY flag's own gate row (via `redline.flag_id`)
    # plus every SECONDARY flag named in `rationale["addressed_flag_ids"]`
    # (its own pass, below, that runs for "accepted" and "modified" alike
    # -- not only "modified" -- read straight off each flag's own fields,
    # never the frozen `addressed_rules` snapshot. `persist.py`'s own
    # `_rule_provenance_entries` writes that snapshot at GENERATION time,
    # on every redline regardless of outcome -- but it skips any secondary
    # entry whose own rule never resolved, and `_rescan_secondary_rules_
    # for_modified`'s own RESCAN of it only ever runs for a "modified"
    # decision, so it is never a reliable source for this reconciliation
    # either way). A "rejected" outcome discards the whole redline -- every
    # flag it addresses (primary and secondary alike) is handled unconditionally
    # in its own pass further below, since nothing it proposed ends up in
    # the contract either way.
    # Bug fix (second review pass, this task): a gate row is keyed by
    # `dedup_key`, not by flag -- `resolver.dedup_key`'s own COALESCE
    # prefers `rule_key` over `red_line_id` over `flag_id`, so two DIFFERENT
    # flags on the same rule/clause (or the same red line/clause) share one
    # row (`_resolve_secondary_flag`'s own "strictest candidate" logic
    # exists for exactly this reason). Withdrawing a shared row the moment
    # ANY one flag on it reads clear -- rather than only once EVERY flag on
    # it does -- could close out a row a sibling flag still genuinely
    # needs. Every flag's own verdict is therefore collected into
    # `dedup_verdicts` first (ANDed together per key), and only withdrawn,
    # once per key, after every flag below has had its own say.
    dedup_verdicts: dict[str, bool] = {}
    dedup_withdraw_kwargs: dict[str, dict] = {}

    def _register_verdict(
        *,
        rule_key: str | None,
        red_line_id: uuid.UUID | None,
        flag_id: uuid.UUID | None,
        clause_key: Any,
        clear: bool,
    ) -> None:
        dedup_key_value = resolver.dedup_key(
            exception_id=uuid.uuid4(),
            rule_key=rule_key,
            red_line_id=red_line_id,
            flag_id=flag_id,
            clause_key=clause_key,
        )
        if dedup_key_value in dedup_verdicts:
            dedup_verdicts[dedup_key_value] = dedup_verdicts[dedup_key_value] and clear
        else:
            dedup_verdicts[dedup_key_value] = clear
            dedup_withdraw_kwargs[dedup_key_value] = {
                "rule_key": rule_key,
                "red_line_id": red_line_id,
                "flag_id": flag_id,
                "clause_key": clause_key,
            }

    primary_flag_for_reconcile = (
        await session.get(Flag, redline.flag_id)
        if redline.flag_id is not None and outcome != "rejected"
        else None
    )
    if primary_flag_for_reconcile is not None:
        if position is not None:
            # Exactly the complement of the suspend/create branches above:
            # `primary_effective_zone` is the SAME value those branches
            # already computed (never re-derived, and never a bare
            # `else`, which would wrongly treat an ambiguous zone --
            # e.g. a declared-red rung with no residual entry at all -- as
            # "clear" just because neither branch above happened to fire
            # for it). The one exception is the suspend branch's own
            # "modified" override just above (`declared_zone == "yellow"
            # and residual_zone == "green"`, edited -- unreachable with
            # the real `compute_residual`, only via a stub/monkeypatch,
            # since it can never improve on a rung's own declared zone):
            # that branch deliberately sets `primary_effective_zone =
            # "green"` itself, specifically so this reads as clear here
            # instead of suspended -- a verified-clean EDIT fully resolves
            # the row, unlike a plain, unedited accept of the same
            # combination, which still only suspends it (D8).
            primary_clear = primary_effective_zone == "green"
        else:
            red_line_id_for_reconcile = primary_flag_for_reconcile.red_line_id
            if red_line_id_for_reconcile is not None:
                red_line_for_reconcile = await playbook_repo.get_red_line(
                    session, red_line_id_for_reconcile
                )
                primary_clear = zone_clearance.red_line_clearance(
                    red_line_for_reconcile, redline.replacement_text
                )
            else:
                # No deterministic check exists at all for a position-less,
                # red-line-less flag: never a positive clearance, on
                # either outcome. `redline.replacement_text` is the
                # PROPOSED fix, never the text the flag was actually
                # raised against -- an unedited "accepted" is not a
                # verification of anything either, just an absence of a
                # new edit to distrust; there is nothing here that has
                # ever confirmed this exact flag's own deviation is gone.
                primary_clear = False

        _register_verdict(
            rule_key=primary_flag_for_reconcile.rule_key,
            red_line_id=primary_flag_for_reconcile.red_line_id,
            flag_id=primary_flag_for_reconcile.id,
            clause_key=primary_flag_for_reconcile.clause_key,
            clear=primary_clear,
        )

    if outcome in ("accepted", "modified"):
        # Bug fix (this task): every SECONDARY flag this redline addresses
        # (`rationale["addressed_flag_ids"][1:]` -- task 5.6's own
        # provenance machinery; index 0 is always the primary flag,
        # already handled above) gets the same reconciliation, for BOTH a
        # plain accept and a modified edit -- unlike the degraded-
        # exception loop above (which only ever runs for "modified", since
        # only an edit can newly degrade a secondary rule), a secondary
        # rule that was already clean before any edit needs its gate row
        # closed out just as much on a plain, unedited accept.
        #
        # Deliberately read-only: no residual/warning is written to
        # `redline.rationale` here (unlike `_rescan_secondary_rules_for_
        # modified`, which this reuses nothing from) -- this only ever
        # decides whether to withdraw an existing OPEN row, never creates
        # or reopens one, and never touches a plain accept's own
        # rationale, which nothing else in this function mutates either.
        #
        # Read straight off each recovered flag's own fields (`matched_
        # rule_id`/`position_id`/`red_line_id`/`rule_key`) -- not the
        # frozen `addressed_rules` snapshot, which `persist.py` writes at
        # generation time regardless of outcome, but which skips any
        # secondary entry whose own rule never resolved, and whose own
        # RESCAN (`_rescan_secondary_rules_for_modified`) only ever runs
        # for a "modified" decision to begin with.
        addressed_flag_ids = (redline.rationale or {}).get("addressed_flag_ids") or []
        for raw_id in addressed_flag_ids[1:]:
            try:
                sec_flag_id = uuid.UUID(str(raw_id))
            except (ValueError, TypeError):
                continue
            sec_flag = await session.get(Flag, sec_flag_id)
            if sec_flag is None:
                continue
            if (
                position is not None
                and sec_flag.rule_key is not None
                and sec_flag.rule_key == primary_rule_key
            ):
                # Only skipped when the PRIMARY has an actual rung
                # governing this exact rule (`position is not None`) --
                # the primary's own branch above already carries the full
                # rung-aware verdict for it, which a secondary's cruder
                # rule+position check must never second-guess. When the
                # primary has no position at all, `primary_rule_key` is
                # `None` and this condition can never match anyway, so a
                # secondary genuinely sharing a rule_key with a position-
                # less primary flag is never skipped -- `_register_verdict`
                # ANDs the two verdicts together instead, so neither one's
                # flag can unilaterally withdraw a row the other still
                # needs.
                continue

            sec_clear = False
            if sec_flag.matched_rule_id is not None and sec_flag.position_id is not None:
                sec_rule = await playbook_repo.get_rule_with_children(
                    session, sec_flag.matched_rule_id
                )
                sec_position = await playbook_repo.get_rule_position(session, sec_flag.position_id)
                if sec_rule is not None and sec_position is not None:
                    # Extracted verbatim into `zone_clearance.
                    # residual_clearance` (see its own docstring): a
                    # `basis == "partial"` (unassessed semantic red line)
                    # residual is never a positive clearance, even when its
                    # own `zone` happens to read "green" -- never withdraw
                    # on the strength of that alone.
                    sec_clear, _sec_zone = zone_clearance.residual_clearance(
                        sec_rule, sec_position, redline.replacement_text
                    )
            elif sec_flag.red_line_id is not None:
                sec_red_line = await playbook_repo.get_red_line(session, sec_flag.red_line_id)
                sec_clear = zone_clearance.red_line_clearance(
                    sec_red_line, redline.replacement_text
                )
            # Anything else (no rule, no position, no red line at all) has
            # no deterministic check available -- left open, never guessed
            # at as clear.

            _register_verdict(
                rule_key=sec_flag.rule_key,
                red_line_id=sec_flag.red_line_id,
                flag_id=sec_flag.id,
                clause_key=sec_flag.clause_key,
                clear=sec_clear,
            )

    for dedup_key_value, clear in dedup_verdicts.items():
        if not clear:
            continue
        await _withdraw_gate_exception(
            session,
            redline,
            **dedup_withdraw_kwargs[dedup_key_value],
            reason=(
                f"Superseded: redline {redline.id}'s final outcome "
                f"({outcome!r}) did not end up needing this exception after all."
            ),
        )

    # outcome == "rejected" deliberately does NOT withdraw any gate row.
    # Rejecting a redline only discards the PROPOSED fix -- the clause's
    # own original, still-flagged text is never touched and stays in the
    # contract exactly as it was. Any gate row for a flag this redline
    # would have addressed still describes a real, unresolved deviation
    # and must stay open until a human (or a future redline against the
    # same flag) actually resolves it.

    return redline, event
