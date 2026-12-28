"""Consolidated per-flag redline generation body.

``app/api/routes/redlines.py``'s ``generate_redlines`` handler and
``app/workflows/review_pipeline.py``'s S3 step used to each implement their
own copy of this exact sequence: resolve the playbook rules for the
contract's party role, look up each queued flag's rule and ladder
positions, build the NMS context, call the LLM, render tracked changes,
clear any prior redline for the same flag in the same run, and persist the
result. ``generate_for_flags`` is the single place that body now lives; both
call sites delegate to it.

The clause lookup and playbook resolution are moved in here too, so both
callers get the current-version/top-level clause scoping
``review_pipeline.py`` already had — ``redlines.py``'s generate handler
previously fetched a clause by id with no version/level scoping; it now
goes through the same lookup. A queued flag whose clause isn't found this
way (deleted, or filtered out by level/version scoping) is recorded in
``GenerateResult.skipped`` with reason ``"clause_missing"`` instead of being
silently dropped (plan §0 item 10's fail-safe direction).

Task 3.5 / C6: playbook resolution used to be a fresh ``routing.resolve()``
call (and used to run concurrently with the clause load via
``asyncio.gather`` on the one ``AsyncSession``, which SQLAlchemy does not
allow). Both are gone. Resolution now pins to the exact playbook versions
the analysis run resolved against (``routing.resolve_pinned``, caller-
supplied as ``playbook_version_ids``) so a playbook publish between
analysis and redline generation can never change a flag's rule or ladder;
the clause load runs after it, sequentially, on the same session.

Task 3.8 / plan P1-C, §B4: regeneration used to delete-then-reinsert by
``(analysis_run_id, flag_id)`` with no status filter, so an unchanged
S2 cache-hit rerun (same run, same flag ids) silently wiped accepted,
rejected, toggled or refined redlines, and ``analysis_run_id=None`` never
deleted anything, so repeated calls piled up duplicate rows. Three things
changed:

1. A clause that already has a non-``proposed`` (decided) redline in the
   run is skipped (``reason="decided"``) before any LLM work -- a decided
   redline is never deleted or regenerated, with or without ``force``.
2. A clause's prior ``proposed`` row is deleted (``status='proposed'``
   only) right before the new one is inserted, scoped by
   ``(contract_id, analysis_run_id, clause_id)`` -- including when
   ``analysis_run_id`` is ``None``, so the no-run case no longer piles up.
   Task 3.12 / P2-F + N12 replaced the original placeholder here (which
   always treated a ``proposed`` row as differing from its current
   inputs -- see task 3.8's report) with a real per-clause ``input_hash``
   comparison, on the ladder/LLM path only: a ``proposed`` row whose
   stored ``rationale.input_hash`` matches this call's freshly computed
   one is left exactly as it is, with reason ``"unchanged"`` recorded in
   ``skipped`` instead of a delete + regenerate, unless ``force``.
3. The delete + persist for one flag run inside a ``SAVEPOINT``
   (``session.begin_nested()``). A concurrent run that already inserted a
   redline for the same clause hits one of migration 030's partial unique
   indexes; that ``IntegrityError`` rolls back only this flag's savepoint
   and is recorded in ``skipped`` as ``"concurrent_insert"`` instead of
   aborting the whole batch.

A flag whose own ``analysis_run_id`` doesn't match the *analysis_run_id*
this call was made with is skipped with reason ``"stale_version"`` before
any of the above. ``analysis_run_id`` is always the caller's one
version-consistent run -- ``analysis_repo.get_current_run`` only ever
returns a run on the contract's current version, and ``review_pipeline.py``
passes the run it just created in this same transaction -- so a flag that
doesn't match it came from a different, possibly superseded run (a version
promotion raced ahead of this call, or ``get_flags_for_contract``'s
unscoped fallback mixed in a flag from an abandoned run). This needs no
extra DB round trip: it falls out of data already on the flag and the
call's own argument. ``redlines.py``'s manual route turns an all-flags-
stale batch into a 409, mirroring task 3.5's ``rule_not_in_pinned_versions``.

Task 3.9 / plan N13: a real S2 rerun (same contract version, a fresh
``analysis_run``) mints new flag ids, so without help every clause a human
already decided on the previous run would be thrown away and regenerated
from scratch -- the LLM call, the rung selection, all of it, only to very
likely land on the same text a person already accepted or rejected. Before
any LLM work, a flag whose clause has no *in-run* decision yet (the
``existing`` check above found nothing, or found a still-``proposed`` row)
is checked against ``redline_repo.get_decided_redline_for_carry_forward``
for an exact-match decided redline from a *different* run of the same
contract version: same ``clause_key``, same ``rule_key``/``red_line_id``
(off the old redline's own flag), and the current clause's
``text_sha256`` unchanged from the old one's. A match is copied into this
run verbatim (same status/texts/position, ``rationale["carried_from"]``
set to the old redline's id, a new ``flag_id`` since the new flag is what
this carried-forward redline is now "for") with no new ``decision_event``
-- the decision already happened and must not be re-recorded. No fuzzy
matching: a clause whose text changed, or whose key didn't resolve, falls
through to ordinary generation below.

Task 3.10 / P2-E (part 1): the per-flag loop used to make its ``smart``-tier
LLM call sequentially, so one ``LLMError`` on flag N aborted before the loop
reached flag N+1, throwing away every earlier *paid* call's work along with
it. The loop is now three phases:

1. **Prepare** (sequential, on the session, unchanged from before this
   task): every flag's filtering checks, carry-forward lookup and copy, and
   the ungoverned red-line (deterministic, non-LLM) path all still run and
   persist exactly as before, one flag at a time. A flag that needs an LLM
   call instead has its ladder/NMS inputs resolved here and is queued as an
   ``_LLMPrepared`` item -- plain snapshots only (``clause.text``,
   ``contract.context``, …), never the ORM ``clause``/``contract`` objects
   themselves, since phase 2 reads them from a worker thread with no
   session attached.
2. **Generate** (concurrent, off the session): every queued item's LLM call
   (plus its render, which is just as pure and can fail the same way) runs
   via ``asyncio.to_thread`` under a shared ``asyncio.Semaphore(3)``, and
   ``asyncio.gather(..., return_exceptions=True)`` so one item's exception
   never cancels the others in flight.
3. **Persist** (sequential, back on the session, in prepare order): each
   item whose phase-2 result is an exception is recorded in ``failed``
   instead of persisted -- the prior ``proposed`` row, if any, is left
   exactly as it was (fail-safe direction: a failed regeneration must never
   leave a clause with no redline at all). Every successful item goes
   through the same delete-then-insert-under-SAVEPOINT sequence the
   ungoverned/carry-forward paths already used.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.llm.schemas.redline import AlternativeProposal
from app.db.models.contract import Contract
from app.db.models.redline import Redline
from app.db.repositories import clause_repo, field_repo, nms_repo, redline_repo, taxonomy_repo
from app.schemas.analysis import FlagDTO
from app.schemas.playbook import ContextNotice
from app.services.contract_analysis.party_role import (
    derive_party_role_detail,
    get_counterparty_role_label,
    get_own_party_role_label,
    party_role_assumption,
)
from app.services.playbook import routing
from app.services.redline import (
    anchors,
    eligibility,
    glossary,
    insertion,
    insertion_gate,
    ladder,
    llm_call,
    persist,
    red_line_path,
    render,
    residual,
    stance,
    targeting,
    templates,
    validators,
)

logger = logging.getLogger(__name__)


@dataclass
class GenerateResult:
    redlines: list[Redline]
    # Queued flags that could not be redlined, as {"flag_id": str, "reason": str}.
    skipped: list[dict] = field(default_factory=list)
    # Task 3.10: a queued flag whose LLM call or render raised in phase 2,
    # as {"flag_id": str, "error_class": str, "error": str}. Its prior
    # `proposed` row, if any, is left untouched (fail-safe direction) --
    # the flag is simply absent from `redlines` this call.
    failed: list[dict] = field(default_factory=list)
    # Human-readable notes a caller should surface for human review, e.g. a
    # guessed party_role (R4 fix item 4).
    assumptions: list[str] = field(default_factory=list)
    # routing.resolve's own output, surfaced here because resolve now runs
    # inside this function. review_pipeline.py's PipelineResult still needs
    # these for gate.py (playbook_version_ids on the review_run row and the
    # missing-context notices), so they're carried through rather than
    # making review_pipeline.py call routing.resolve a second time.
    pinned_version_ids: list[uuid.UUID] = field(default_factory=list)
    context_notices: list[ContextNotice] = field(default_factory=list)


@dataclass
class _LLMPrepared:
    """One flag's phase-1 output, queued for phase 2's concurrent LLM call.

    Only plain, already-resolved values that phase 2's worker thread needs
    for the LLM call and the render that follows it. ``clause`` and
    ``selection`` are kept for phase 3 (persist, back on the session) only
    -- phase 2 never touches them.
    """

    flag: FlagDTO
    clause: Any  # ORM Clause row; read only in phase 1/3, never phase 2.
    clause_text: str
    clause_char_start: int | None
    preferred_language: str | None
    nms_context: str
    fallback_positions: list
    hold_reason: str | None
    rule: Any
    preferred_position: Any
    matched_objection: Any
    selection: Any
    # Task 3.12 / P2-F + N12: this item's own input fingerprint, computed in
    # phase 1 before the LLM call was ever queued -- phase 3 writes it onto
    # the persisted row's rationale so the *next* call for this clause can
    # compare against it and skip the LLM call entirely.
    input_hash: str
    # Task 5.7 / N9: ladder.withheld_rungs' own output for this flag's
    # ladder selection -- forwarded to persist.py's rationale assembly
    # unchanged. Computed in phase 1 alongside `selection` itself.
    withheld_rungs: list[dict]
    # Task 5.6 / P2-C + C2: every other eligible flag on this same clause
    # (one that lost the primary pick in queue_clauses) plus every
    # `dependency`-classified secondary flag on it (eligibility.classify's
    # `secondary` list) -- sent to the model as additional anchored issues
    # for this one redline to resolve, and recorded in
    # `rationale.addressed_flag_ids`/one decision_event per addressed
    # rule_key (persist.py). Plain FlagDTOs only, never an ORM row.
    secondary_flags: list[FlagDTO]
    # Task 5.8 / N10: the level-1 clause's own id, always -- recorded onto
    # `redline.target_clause_id`/`rationale.target_clause_id` even when the
    # target is the level-1 clause itself (`target_clause_id == clause.id`,
    # today's seed data every time).
    target_clause_id: uuid.UUID
    # Non-None only when the target is a nested descendant of `clause`
    # (`target.id != clause.id`) -- tells `_generate_and_render` to
    # generate against this span instead of the full level-1 text, and
    # splice the result back in afterwards. `None` (the common case today)
    # means "no splice; target is the level-1 clause" and
    # `_generate_and_render` never touches these three at all.
    target_text: str | None
    target_char_start: int | None
    target_char_end: int | None
    # Heading-repair fix: snapshotted here in phase 1 (never read off
    # `clause` directly in `_run_one`/phase 2 -- this dataclass's own
    # docstring says phase 2 never touches `clause`, only plain,
    # already-resolved values like this one).
    clause_heading_text: str | None = None


def _safe_joined_ids(values: Any) -> str:
    """``",".join(sorted(str(v) for v in values))``, but never raises on a
    *values* that isn't actually iterable (a loosely-typed test double for
    ``resolved.pinned_version_ids``/offered positions that never set it
    explicitly) -- falls back to ``str(values)`` so the hash is still a
    deterministic string, just not a meaningfully sorted one for that
    malformed input. Production inputs (``resolved.pinned_version_ids``,
    the ladder's own offered-position list) are always real lists/sequences
    and never hit the except branch.
    """
    try:
        return ",".join(sorted(str(v) for v in values))
    except TypeError:
        return str(values)


def _compute_input_hash(
    *,
    clause_text_sha256: str | None,
    clause_text: str,
    flag: FlagDTO,
    offered_positions: list,
    pinned_version_ids: list,
    stance_mode: str,
    nms_context: str,
    field_values: dict[str, Any] | None = None,
    own_role_label: str | None = None,
    counterparty_role_label: str | None = None,
    secondary_flags: list[FlagDTO] | None = None,
    clause_char_start: int | None = None,
) -> str:
    """Task 3.12 / P2-F + N12: a stable fingerprint of everything that
    actually feeds this clause's LLM-backed redline.

    Covers: the target clause's own identity (``text_sha256``, falling back
    to the raw text when a clause has no hash yet), the addressed flag's
    ``rule_key``/matched ``position_id``/``parameter_values``, the position
    ids actually offered to the model this time (post hold-reason
    filtering -- an empty list when the hold path applies, exactly what
    ``llm_call.generate_redline`` will see), the exact playbook versions
    this run pinned against, the stance mode, the deterministic NMS
    context string, and ``llm_call.REDLINE_PROMPT_VERSION`` (so a prompt
    wording change invalidates every cached "unchanged" decision).

    Task 5.3 / N3, N4: *field_values*/*own_role_label*/*counterparty_role_label*
    now also feed the prompt (via ``llm_call.generate_redline``'s
    ``defined_terms``/``party_role``/``own_role_label``/
    ``counterparty_role_label``), so a changed field value or role label
    must invalidate the "unchanged" skip exactly like any other input does
    -- without this, a `[amount]` placeholder fix made by editing the
    contract field, or a corrected ``role_label``, would silently never
    regenerate the redline.

    Deliberately does NOT read ``run.input_hash`` (``AnalysisRun``'s own
    column) -- that is a contract/document-level fingerprint from a
    different layer (S2), too coarse to stand in for this clause-level
    check, and the plan is explicit that it is at most a coarse shortcut,
    never the authoritative comparison. The per-clause hash below is the
    only thing a `proposed` row's `rationale.input_hash` is ever compared
    against.

    ``json.dumps(..., sort_keys=True, default=str)`` for
    ``parameter_values`` so key order never matters and any non-JSON value
    (e.g. a stray UUID) still serialises deterministically instead of
    raising.

    Task 5.6 / P2-C: *secondary_flags* -- the other eligible/dependency
    flags on this same clause whose quote and detail now also reach the
    prompt as additional anchored issues (module docstring; see
    ``_generate_and_render``) -- must invalidate the "unchanged" skip
    exactly like any other input, or a secondary issue that newly appears
    (or changes, or disappears) on this clause would never actually
    trigger a fresh call. Folded in as the *rendered prompt lines
    themselves* (``llm_call.secondary_issue_lines``, sorted by content so
    the hash never depends on *secondary_flags*'s input order) rather than
    each flag's raw ``rule_key``/``position_id``/``parameter_values`` --
    deliberately, because a ``dependency`` flag (``dependencies.py``) sets
    neither ``position_id`` nor ``parameter_values`` at all; its relation,
    related rule key and reason live only in ``detail``, which only
    reaches the hash by going through the same rendering the prompt itself
    uses. Hashing what the model actually sees can't miss a changed
    dependency reason the way hashing those three fields alone would.

    The rendered lines alone don't carry each secondary flag's own
    ``rule_key`` (``secondary_issue_lines`` renders flag_type/severity/
    reason/quote, never rule_key) -- it drives ``persist.py``'s
    ``addressed_rules``/decision-event bookkeeping without ever reaching
    the prompt, so it is folded in separately, sorted the same way.
    """
    secondary_fingerprint = "\x1e".join(
        sorted(
            llm_call.secondary_issue_lines(secondary_flags or [], clause_text, clause_char_start)
        )
    )
    secondary_rule_keys = ",".join(sorted(f.rule_key or "" for f in (secondary_flags or [])))
    parts = [
        str(clause_text_sha256) if clause_text_sha256 else clause_text,
        str(flag.rule_key) if flag.rule_key else "",
        str(flag.position_id) if flag.position_id is not None else "",
        json.dumps(flag.parameter_values or {}, sort_keys=True, default=str),
        _safe_joined_ids(getattr(p, "id", p) for p in offered_positions),
        _safe_joined_ids(pinned_version_ids),
        stance_mode,
        nms_context,
        llm_call.REDLINE_PROMPT_VERSION,
        json.dumps(field_values or {}, sort_keys=True, default=str),
        own_role_label or "",
        counterparty_role_label or "",
        secondary_fingerprint,
        secondary_rule_keys,
    ]
    digest_input = "\x1f".join(parts)
    return hashlib.sha256(digest_input.encode("utf-8")).hexdigest()


def _generate_render_and_open(
    clause_text: str,
    flag: FlagDTO,
    preferred_language: str | None,
    nms_context: str,
    stance_mode: str,
    fallback_positions: list,
    hold_reason: str | None,
    rule: Any,
    context: dict | None,
    clause_char_start: int | None,
    *,
    field_values: dict[str, Any] | None = None,
    party_role: str | None = None,
    own_role_label: str | None = None,
    counterparty_role_label: str | None = None,
    secondary_flags: list[FlagDTO] | None = None,
    target_text: str | None = None,
    target_char_start: int | None = None,
    target_char_end: int | None = None,
    strict_render: bool = False,
    opening_position: Any | None = None,
    clause_heading_text: str | None = None,
) -> tuple[Any, Any, list[dict], Any | None]:
    """The pure (no DB, no session) half of one LLM-backed redline: the
    ``smart``-tier call itself, plus the render that turns its output into
    tracked changes. Run inside ``asyncio.to_thread`` by phase 2, so any
    exception it raises (LLMError, a render ValueError, …) surfaces as that
    item's ``gather`` result and is recorded in ``failed`` rather than
    aborting the rest of the batch.

    Task 5.2 / P2-D + N2: after the call + render, the deterministic
    validators (``validators.check``) run against the clause's own
    defined-term glossary. A hard fail (empty, or identical to the clause
    after normalisation) earns exactly one retry of the whole call+render;
    a still-empty replacement after that retry raises
    ``validators.RedlineValidationError`` -- caught by phase 2's
    ``asyncio.gather(..., return_exceptions=True)`` and recorded in
    ``failed`` by phase 3, exactly like an ``LLMError`` -- so an empty
    replacement is never persisted. A still-identical replacement is not
    raised: the final return's ``warnings`` carries its hard-fail code
    (prepended) alongside any ordinary warnings, so phase 3 can persist it
    with ``rationale.validation_warnings`` recording why.

    Task 5.3 / N4 + N3 + N2 (prompt): three more things happen in here now.

    1. The clause's own defined terms (``terms``, already computed for
       task 5.2's checks) and the party role mapping
       (*party_role*/*own_role_label*/*counterparty_role_label*) are sent
       to ``llm_call.generate_redline`` so the model reuses this contract's
       own defined terms and party labels instead of inventing or
       paraphrasing them -- no string substitution happens in code (task
       5.3 step 3's explicit constraint).
    2. ``validators.fill_placeholders`` fills any ``[X]``/``{{var}}``
       placeholder the model left in the replacement or an alternative
       from *field_values* via the matching ``rule_parameter.field_key``
       -- a deterministic, code-level substitution (unlike 1 above, a
       known field value is a fact, not something to ask the model to
       adapt). This runs *before* ``render.render`` so the tracked-change
       diff is against the filled text, never the raw placeholder.
       ``validators.check``'s own ``unfilled_placeholder`` warning still
       fires for anything left unfilled.
    3. ``validators.check`` is additionally given *rule* (for the
       phrase/regex red-line re-check), the flag's own verified quote (for
       ``breaching_value_retained``) and, when the flag's
       ``parameter_values`` names exactly one of *rule*'s parameters, that
       parameter plus each alternative's own rung zone (for the
       parse_parameter_value/zone_for_parameter re-check) -- U5's public
       red-line matcher and the zone functions are reused, never
       reimplemented.

    Task 5.6 / P2-C + C2: *secondary_flags* -- every other eligible flag
    on this clause plus every `dependency`-classified flag on it (see the
    module docstring and ``generate_for_flags``'s per-clause grouping) --
    are forwarded to ``llm_call.generate_redline`` as additional anchored
    issues this one replacement should also resolve. They are not
    re-redlined on their own; there is still exactly one redline per
    clause.

    Task 5.8 / N10: *target_text*/*target_char_start*/*target_char_end* --
    when set (the flag's span falls fully inside a nested child of the
    level-1 clause *clause_text* is), generation, the defined-term
    glossary, the verified quote, the secondary-issue quotes and
    ``validators.check`` all run against *target_text* alone, not the
    full level-1 *clause_text* -- only that clause's own text is ever sent
    to the LLM. The replacement and every alternative are then spliced
    (``targeting.splice_replacement``) back into the full *clause_text* at
    the target's own position before ``render.render`` runs, so the
    returned redline is still level-1-clause-scoped exactly as before this
    task. ``None`` (the default, and what every call site passes when the
    target is the level-1 clause itself) skips all of this: *clause_text*/
    *clause_char_start* are used throughout and nothing is spliced --
    byte-for-byte this function's pre-task-5.8 behaviour.

    Task 6.1 follow-up / D4: *opening_position* -- ``LadderSelection.opening``
    for this flag's ladder selection, or ``None`` -- is ``ladder.py``'s pick
    of the rung this redline should actually OPEN at (Light stance's
    most-conceding offerable GREEN rung, when one exists; ``preferred``
    itself otherwise/always for Balanced/Firm). When it names a real
    fallback rung (non-zero ``rung``), the rung-0 ``replacement_text`` the
    model produced is swapped for that rung's own already-reconciled
    ``alternatives`` entry *before* ``render.render`` runs below, and the
    demoted rung-0 text is folded back into ``alternatives`` so a later
    toggle can still reach it -- see the inline comment right before that
    swap for why it must happen before the render call and not after. The
    4th return value, ``effective_opening``, is *opening_position* when the
    swap actually happened, else ``None`` (including the ordinary
    Balanced/Firm case, and the fail-safe case where no matching
    alternative was found) -- callers forward exactly this value, never
    *opening_position* itself, into ``persist.persist_redline``'s own
    ``opening_position`` parameter, so a redline is never persisted
    claiming a rung it has no real text for.
    """
    gen_text = target_text if target_text is not None else clause_text
    gen_char_start = target_char_start if target_text is not None else clause_char_start
    terms = glossary.defined_terms(gen_text)
    flagged_quote = llm_call.verified_quote(gen_text, flag, gen_char_start)

    # The single rule parameter this flag's own deciding value belongs to,
    # when unambiguous (exactly one key) -- anything else (no rule, no
    # parameter_values, more than one key) skips the zone re-check entirely
    # rather than guessing which of several extracted values to re-check
    # (plan §0 item 10: fail-safe, never guess).
    deciding_parameter = None
    if rule is not None and flag.parameter_values and len(flag.parameter_values) == 1:
        (only_key,) = flag.parameter_values.keys()
        deciding_parameter = next(
            (p for p in (getattr(rule, "parameters", None) or []) if p.key == only_key), None
        )

    zone_by_position_id = {p.id: p.zone for p in (fallback_positions or [])}

    # Task 5.6 / P2-C: render.render's non-interference check is anchored
    # to a single flag's own [char_start, char_end] span. The model is now
    # told to also resolve every anchored secondary issue's quote within
    # this same replacement -- an edit it makes there would fall outside
    # the primary flag's own narrower span and be misread as
    # "interference" if render were still anchored to the primary alone.
    # Widen the span (in contract-level coordinates, same as flag's own)
    # to cover every secondary flag that actually has one, mirroring the
    # red_line_path branch's own model_copy widening above in this same
    # file. Only ``render_flag`` changes; ``flag`` itself (quote,
    # deciding_parameter, the LLM call) is untouched.
    #
    # A secondary only widens the window when its quote actually resolves
    # (``llm_call.verified_quote`` -- the exact same check that puts a
    # "Quote: ..." line in the prompt in the first place, so "the model
    # was shown this span" and "this span is allowed to change" are always
    # the same set). Never its raw char_start/char_end: those are
    # contract-level offsets that could be stale or mismatched against
    # *this* clause (the same risk ``verified_quote`` already guards
    # against for the primary flag) -- widening the window on an
    # unverified offset would push it outside the clause text and fail
    # the non-interference check *open* (render.render's own
    # ``unanchored`` branch turns the whole check off when a span doesn't
    # fit), the opposite of the fail-safe direction (plan §0 item 10).
    render_flag = flag
    if flag.char_start is not None and flag.char_end is not None:
        starts = [flag.char_start]
        ends = [flag.char_end]
        for secondary in secondary_flags or []:
            if (
                secondary.char_start is not None
                and secondary.char_end is not None
                and llm_call.verified_quote(gen_text, secondary, gen_char_start) is not None
            ):
                starts.append(secondary.char_start)
                ends.append(secondary.char_end)
        if len(starts) > 1:
            render_flag = flag.model_copy(update={"char_start": min(starts), "char_end": max(ends)})

    # Task 6.4 / N16 (part 2), plan §R8: partition *fallback_positions*
    # up front, BEFORE the LLM is ever asked for anything, into rungs
    # whose own canonical language differs from rung 0's only by a
    # handful of small spans (6.2's `templates.cached_template_substitutions`
    # eligibility table) and the rest. Only the rest are sent to the model
    # as "allowed fallback positions" below -- a template-eligible rung
    # the model was ALSO asked to draft would save nothing on a success,
    # and would pay for that rung twice on a failure, making "call the
    # LLM for that rung only" (this task's own fallback wording)
    # meaningless. `isinstance` guards on both texts being real strings
    # (several existing tests pass a bare `MagicMock()`/duck-typed
    # position whose `.language` auto-creates as a Mock, not a string) so
    # this partitioning never raises on a test double that predates this
    # task.
    template_positions: list[Any] = []
    template_hunks: dict[Any, list[dict]] = {}
    llm_fallback_positions: list[Any] = list(fallback_positions or [])
    if not hold_reason and fallback_positions:
        playbook_version_id = getattr(rule, "playbook_version_id", None)
        if isinstance(preferred_language, str) and playbook_version_id is not None:
            llm_fallback_positions = []
            for position in fallback_positions:
                position_text = getattr(position, "language", None)
                position_id = getattr(position, "id", None)
                subs = (
                    templates.cached_template_substitutions(
                        playbook_version_id, position_id, preferred_language, position_text
                    )
                    if isinstance(position_text, str) and position_id is not None
                    else None
                )
                if subs is not None:
                    template_positions.append(position)
                    template_hunks[position_id] = subs
                else:
                    llm_fallback_positions.append(position)

    def _attempt() -> tuple[Any, str | None, list[dict], dict[str, str]]:
        redline_out = llm_call.generate_redline(
            gen_text,
            flag,
            preferred_language,
            nms_context,
            stance_mode,
            llm_fallback_positions,
            hold_reason=hold_reason,
            rule=rule,
            context=context,
            clause_char_start=gen_char_start,
            defined_terms=sorted(terms),
            party_role=party_role,
            own_role_label=own_role_label,
            counterparty_role_label=counterparty_role_label,
            secondary_issues=secondary_flags,
        )
        # Plain attribute assignment, not `model_copy` -- several existing
        # test doubles for `llm_call.generate_redline`'s return value are
        # bare `MagicMock()` stand-ins (not real `RedlineOut` instances),
        # and `MagicMock().model_copy(...)` silently returns an unrelated
        # new mock rather than actually copying any field.
        # `RedlineOut`/`AlternativeProposal` are both mutable pydantic
        # models, so this is a safe in-place fill either way.
        redline_out.replacement_text = validators.fill_placeholders(
            redline_out.replacement_text, rule, field_values
        )
        for alternative in redline_out.alternatives:
            alternative.text = validators.fill_placeholders(alternative.text, rule, field_values)

        # Task 6.4 / N16 (part 2): resolve each template-eligible rung's
        # own alternative now that `redline_out.replacement_text` (rung
        # 0's own contract-adapted text) is known -- template transfer
        # (`templates.apply_substitutions`) onto that text, falling back
        # to a dedicated per-rung LLM call
        # (`llm_call.generate_alternative_for_position`) only when the
        # transfer's anchors don't all resolve exactly once. Appended in
        # rung order at the end and merged in below so
        # `redline_out.alternatives` ends up carrying every originally
        # offered rung exactly once, same as `ladder.reconcile_alternatives`
        # would have produced from the full, unpartitioned list.
        alt_sources: dict[str, str] = {}
        for position in template_positions:
            position_id = getattr(position, "id", None)
            subs = template_hunks.get(position_id, [])
            new_text, errors = templates.apply_substitutions(redline_out.replacement_text, subs)
            if not errors:
                text, source = new_text, "template"
            else:
                alt = llm_call.generate_alternative_for_position(
                    gen_text,
                    flag,
                    preferred_language,
                    nms_context,
                    stance_mode,
                    position,
                    rule=rule,
                    context=context,
                    clause_char_start=gen_char_start,
                    defined_terms=sorted(terms),
                    party_role=party_role,
                    own_role_label=own_role_label,
                    counterparty_role_label=counterparty_role_label,
                )
                text, source = alt.text, "llm"
            text = validators.fill_placeholders(text, rule, field_values)
            redline_out.alternatives.append(
                AlternativeProposal(
                    label=getattr(position, "label", None),
                    text=text,
                    position_id=position_id,
                    rung=getattr(position, "rung", None),
                    zone=getattr(position, "zone", None),
                    approver_role_id=getattr(position, "approver_role_id", None),
                    give_get=getattr(position, "give_get", None),
                    summary=getattr(position, "summary", None),
                    internal_note=getattr(position, "internal_note", None),
                )
            )
            alt_sources[str(getattr(position, "rung", None))] = source
        if template_positions:
            redline_out.alternatives.sort(key=lambda a: a.rung if a.rung is not None else 0)

        # Task 6.4 / N16 (part 2), plan §R8 verbatim path: only when N10
        # (`targeting.find_target_clause`) actually narrowed generation
        # down to a genuine nested sub-clause (`target_text is not None`
        # -- happens whenever a flag's span falls entirely inside one
        # real inline sub-item of a level-1 clause; only a no-op on a
        # flat clause tree, not the general case) AND N2's real glossary
        # confirms every
        # term *gen_text* itself defines still appears in the candidate
        # rung's own canonical language
        # (`templates.verbatim_eligible`). Applied only to an alternative
        # that template transfer didn't already resolve above -- never
        # the primary `replacement_text` itself, since a fully
        # LLM-free redline would still need a `counterparty_comment`
        # this task has no deterministic way to produce (see the task's
        # own report).
        if target_text is not None:
            for alternative in redline_out.alternatives:
                if alt_sources.get(str(alternative.rung)) is not None:
                    continue
                position = next(
                    (
                        p
                        for p in (fallback_positions or [])
                        if getattr(p, "id", None) == alternative.position_id
                    ),
                    None,
                )
                position_text = (
                    getattr(position, "language", None) if position is not None else None
                )
                if isinstance(position_text, str) and templates.verbatim_eligible(
                    gen_text, position_text
                ):
                    alternative.text = validators.fill_placeholders(
                        position_text, rule, field_values
                    )
                    alt_sources[str(alternative.rung)] = "verbatim"

        # Heading-repair fix (upstream of the DOCX-export heading/
        # numbering bug): applied here, after the template-transfer/
        # verbatim blocks above (so `templates.apply_substitutions`'s own
        # exactly-once anchors are never resolved against text this
        # hasn't touched yet) and before `validators.check` just below
        # (so a headless-but-otherwise-unchanged rewrite still correctly
        # trips `HARD_FAIL_IDENTICAL` once the heading is back). Skipped
        # entirely when `target_text is not None` (the nested-target
        # path -- a real, reachable path on documents with inline
        # sub-items, not dead code; see `targeting.splice_replacement`'s
        # own call sites) -- a full-clause-scoped repair must never run
        # against a narrower-than-full-clause target.
        # The warning this first pass's own repair might produce is
        # deliberately NOT merged into this attempt's `warnings` -- the
        # final pass below (after the D4 opening-rung swap, right before
        # `render.render`) runs again on whatever text actually ends up
        # persisted and is the only one whose warning is kept; a code
        # computed here could describe text that D4 goes on to demote back
        # into `alternatives` rather than what is actually proposed.
        if (
            target_text is None
            and isinstance(clause_heading_text, str)
            and clause_heading_text.strip()
        ):
            redline_out.replacement_text, _ = targeting.repair_heading(
                clause_heading_text, clause_text, redline_out.replacement_text
            )
            for alternative in redline_out.alternatives:
                alternative.text, _ = targeting.repair_heading(
                    clause_heading_text, clause_text, alternative.text
                )

        alternative_zones = [
            zone_by_position_id.get(a.position_id) for a in redline_out.alternatives
        ]
        # Task 5.8 / N10: validated against *gen_text* (the target clause's
        # own text, pre-splice) -- the exact text the model was shown and
        # the exact text its replacement/alternatives are scoped to.
        # render.render (below, after the retry loop settles and the
        # result is spliced back in) is the only check that needs the
        # full level-1 text instead.
        hard_fail, warnings = validators.check(
            gen_text,
            redline_out.replacement_text,
            alternatives=[a.text for a in redline_out.alternatives],
            position_language=preferred_language,
            terms=terms,
            flagged_quote=flagged_quote,
            rule=rule,
            parameter=deciding_parameter,
            context=context,
            alternative_zones=alternative_zones,
        )
        # Task 5.10 / P2-A part 2: llm_call.generate_redline's own anchor-
        # resolution warnings (an edit that stayed unresolved even after
        # its own internal retry) surface the same way every other
        # validator warning does -- merged into `warnings`, persisted in
        # `rationale.validation_warnings` by phase 3 below. They are never
        # a hard fail on their own: `redline_out.replacement_text` is
        # always something usable (a partial apply, or a full_rewrite
        # fallback) by the time it gets here. `isinstance` guard: several
        # existing tests stand `llm_call.generate_redline` in with a bare
        # `MagicMock()` that has no real `anchor_warnings` list -- reading
        # an auto-created mock attribute back as a list to spread would
        # raise, not silently do nothing.
        redline_anchor_warnings = getattr(redline_out, "anchor_warnings", None)
        if isinstance(redline_anchor_warnings, list):
            warnings = [*redline_anchor_warnings, *warnings]
        return redline_out, hard_fail, warnings, alt_sources

    redline_out, hard_fail, warnings, alt_sources = _attempt()
    if hard_fail is not None:
        redline_out, hard_fail, warnings, alt_sources = _attempt()

    if hard_fail == validators.HARD_FAIL_EMPTY:
        raise validators.RedlineValidationError(
            "generate_redline produced an empty replacement after one retry"
        )
    if hard_fail is not None:
        warnings = [{"code": hard_fail}, *warnings]

    # Task 5.8 / N10: splice the target-scoped replacement/alternatives
    # back into the full level-1 clause text -- only when a target was
    # actually passed in (the nested case); the common case today
    # (target_text is None) leaves redline_out exactly as the model/
    # fill_placeholders produced it, matching this function's behaviour
    # before this task byte-for-byte.
    if target_text is not None:
        redline_out.replacement_text = targeting.splice_replacement(
            clause_text,
            clause_char_start,
            target_char_start,
            target_char_end,
            redline_out.replacement_text,
        )
        for alternative in redline_out.alternatives:
            alternative.text = targeting.splice_replacement(
                clause_text,
                clause_char_start,
                target_char_start,
                target_char_end,
                alternative.text,
            )

    # Task 5.10 / P2-A part 2 step 4: widen the non-interference check's
    # "allowed" region from render_flag's own exact span out to the bounds
    # of the sentence containing it, so an anchored edit that lands next to
    # the quote but still inside its containing sentence is not misread as
    # interference. sentence_bounds operates on gen_text (target-relative)
    # coordinates; render.render works in clause_text-relative coordinates
    # (same space clause_char_start rebases flag offsets into), so the
    # result is shifted by `offset` -- the target's own position within
    # clause_text (0 when there is no nested target, i.e. gen_text IS
    # clause_text).
    offset = gen_char_start - clause_char_start if gen_char_start is not None else 0
    allowed_span: tuple[int, int] | None = None
    if render_flag.char_start is not None and render_flag.char_end is not None:
        rel_start = render_flag.char_start - (gen_char_start or 0)
        rel_end = render_flag.char_end - (gen_char_start or 0)
        if 0 <= rel_start <= rel_end <= len(gen_text):
            sent_start, sent_end = anchors.sentence_bounds(gen_text, rel_start, rel_end)
            allowed_span = (sent_start + offset, sent_end + offset)

    # Task 5.10 step 3: a wholesale rung-0 rewrite replaced the WHOLE target
    # span -- that is a deliberate replacement, not an anomaly, so it must
    # never trip the non-interference check no matter how much of the
    # clause it touches. Overrides (rather than widens) the sentence-bounds
    # span above: the full target span is, by construction, at least as
    # wide as any single sentence within it.
    # `is True`, not a truthy check: several existing tests stand
    # `llm_call.generate_redline` in with a bare `MagicMock()`, whose
    # auto-created `.full_rewrite` attribute is itself a (truthy) MagicMock
    # -- `is True` is the only way to tell "the real RedlineOut really set
    # this" from "this is an unconfigured mock attribute".
    if redline_out.full_rewrite is True:
        allowed_span = (offset, offset + len(gen_text))

    # Task 6.1 follow-up / D4: when the ladder says this redline should
    # actually open at a fallback rung (Light stance, a most-conceding
    # offerable green rung), promote that rung's own already-reconciled
    # `alternatives` entry into `replacement_text` -- BEFORE `render.render`
    # runs below, not after. `render.render`'s tracked_changes/
    # interference_detected are a diff against whatever text ends up in
    # `redline_out.replacement_text`; doing this swap after render would
    # leave `tracked_changes` describing the rung-0 edit while
    # `redline.position` (persist.py, from the `effective_opening` this
    # returns) claims a different rung's text entirely -- a redline whose
    # text and position disagree, which is worse than never wiring D4 into
    # persistence at all. `opening_position` is always a member of
    # `fallback_positions` when its own rung is non-zero (ladder.py's own
    # `.opening` docstring: `.offered`/`fallback_positions` is deliberately
    # never trimmed by this choice), so `redline_out.alternatives` --
    # reconciled against exactly those positions by
    # `ladder.reconcile_alternatives` inside `llm_call.generate_redline` --
    # always has a matching entry to promote; the `is None` fail-safe below
    # (never happens given the above) simply leaves the redline opening at
    # rung 0, exactly as if `opening_position` had never been passed, rather
    # than persist a rung with no real text behind it. The demoted rung-0
    # text is the model's own adapted wording (not the raw playbook
    # `language`), folded back into `alternatives` (via the rule's own
    # preferred-position metadata, `ladder.preferred_position`) so a later
    # toggle can still reach it.
    effective_opening = None
    opening_rung = getattr(opening_position, "rung", None) if opening_position is not None else None
    if opening_position is not None and opening_rung:
        opening_alt = next(
            (a for a in redline_out.alternatives if a.position_id == opening_position.id),
            None,
        )
        if opening_alt is not None:
            demoted_position = ladder.preferred_position(rule)
            demoted_entry = AlternativeProposal(
                label=getattr(demoted_position, "label", None) or "Preferred position",
                text=redline_out.replacement_text,
                position_id=getattr(demoted_position, "id", None),
                rung=getattr(demoted_position, "rung", None) or 0,
                zone=getattr(demoted_position, "zone", None),
                approver_role_id=getattr(demoted_position, "approver_role_id", None),
                give_get=getattr(demoted_position, "give_get", None),
                summary=getattr(demoted_position, "summary", None),
                internal_note=getattr(demoted_position, "internal_note", None),
            )
            redline_out.replacement_text = opening_alt.text
            remaining = [
                a for a in redline_out.alternatives if a.position_id != opening_position.id
            ]
            redline_out.alternatives = sorted(
                [demoted_entry, *remaining],
                key=lambda a: a.rung if a.rung is not None else 0,
            )
            effective_opening = opening_position
            # Task 6.4 / N16 (part 2): the rung this D4 swap just promoted
            # into `replacement_text` may itself be the verbatim-sourced
            # text from `_attempt()` above (rare -- only possible when
            # `target_text is not None`) -- a deliberate wholesale
            # replacement of the whole target, exactly like the existing
            # rung-0 `replace_span` fallback in `llm_call.generate_redline`,
            # so it earns the same `full_rewrite` treatment (widens
            # `render.render`'s non-interference check below over the
            # whole span instead of flagging it).
            if alt_sources.get(str(opening_rung)) == "verbatim":
                redline_out.full_rewrite = True
                # `allowed_span` was already computed above (before this
                # D4 swap ran) off the PRE-swap `full_rewrite` value --
                # widen it now too, exactly the same way, or this swap's
                # verbatim text would still be checked against only the
                # narrower sentence-bounds span.
                allowed_span = (offset, offset + len(gen_text))

    # Heading-repair fix, final pass: runs again (idempotently -- see
    # `targeting.repair_heading`'s own docstring) on whatever text is
    # actually about to be rendered/persisted, after every earlier step
    # that could still swap `replacement_text` (the splice above, and the
    # D4 opening-rung promotion just above). Only the PRIMARY
    # `replacement_text`'s own warning is merged into `warnings` here --
    # each alternative's own text is still repaired (so toggling into one
    # later never carries a dropped/changed heading), but its warning is
    # deliberately NOT raised now: that rung isn't the active text this
    # redline is actually proposing today, and `operations.
    # _apply_rung_change` raises the same warning again, correctly, the
    # moment a toggle/jump actually activates it. Raising every queued
    # alternative's own code here too would force
    # `record_decision`'s `acknowledge_warnings` gate on accepting the
    # PRIMARY text over a change that only ever applies to an alternative
    # nobody has selected.
    if target_text is None and isinstance(clause_heading_text, str) and clause_heading_text.strip():
        redline_out.replacement_text, heading_code = targeting.repair_heading(
            clause_heading_text, clause_text, redline_out.replacement_text
        )
        if heading_code is not None:
            warnings = [{"code": heading_code}, *warnings]
        for alternative in redline_out.alternatives:
            alternative.text, _ = targeting.repair_heading(
                clause_heading_text, clause_text, alternative.text
            )

    # Sub-clause marker check (read-only, non-blocking warning): a
    # separate issue from the heading-repair pass just above -- a
    # level-1 clause's own text can carry inline sub-paragraph numbering
    # ("6.1"/"6.2"/"(a)"/"(b)") that sections.py splits into separate
    # level>=2 Clause rows for analysis, even though Layer 1/2 flagging
    # always matches text against the level-1 clause (generation itself
    # can still be narrowed to a nested child -- `target_text` above --
    # when a flag's span falls fully inside one). Checked unconditionally
    # here (unlike the heading-repair pass above, NOT gated on
    # `target_text is None`) because `clause_text` and
    # `redline_out.replacement_text` are always full level-1-clause-
    # scoped by this point in the function -- the splice a few steps
    # above already folded a nested target's narrower generation back
    # into the full clause text, so comparing the two full texts here is
    # correct whether or not this redline's generation was narrowed to a
    # nested target. Only the PRIMARY replacement_text is checked, same
    # reasoning as the heading-repair pass's own comment: each
    # alternative is a rung nobody has selected yet, and
    # `operations._apply_rung_change` runs this same check again,
    # correctly, the moment a toggle/jump actually activates one.
    if isinstance(clause_heading_text, str) and clause_heading_text.strip():
        if targeting.subclause_markers_missing(
            clause_heading_text, clause_text, redline_out.replacement_text
        ):
            warnings = [{"code": "subclause_marker_missing"}, *warnings]

    render_result = render.render(
        clause_text,
        redline_out.replacement_text,
        render_flag,
        clause_char_start=clause_char_start,
        allowed_span=allowed_span,
        strict=strict_render,
    )

    return redline_out, render_result, warnings, effective_opening, alt_sources


def _generate_and_render(*args: Any, **kwargs: Any) -> tuple[Any, Any, list[dict]]:
    """Back-compat 3-tuple wrapper around ``_generate_render_and_open``.

    Every caller/test that predates task 6.1's D4 follow-up (and has no
    reason to care about an opening-rung swap -- it never passes
    ``opening_position``) calls this name and still gets exactly the
    3-tuple it always has. Only ``generate_for_flags``'s own ``_run_one``
    calls ``_generate_render_and_open`` directly, to get the 4th
    (``effective_opening``) value it needs for ``persist.persist_redline``.
    Keeping this thin wrapper under the old name, rather than changing
    every existing call site's unpacking, means a test file this task
    does not own (``test_validators.py``) needed no edits at all.

    Task 6.4 / N16 (part 2) added a 5th return value (``alt_sources``,
    this call's own ``{rung: "template"|"llm"|"verbatim"}`` provenance
    map) for the exact same reason ``effective_opening`` is stripped here
    rather than threaded through -- callers predating that task have no
    use for it and keep getting the 3-tuple they always have.
    """
    *rest, _effective_opening, _alt_sources = _generate_render_and_open(*args, **kwargs)
    return tuple(rest)  # type: ignore[return-value]


async def generate_for_flags(
    session: AsyncSession,
    contract: Contract,
    flags: list[FlagDTO],
    stance_mode: str,
    analysis_run_id: uuid.UUID | None,
    review_run_id: uuid.UUID | None = None,
    force: bool = False,
    playbook_version_ids: list[uuid.UUID | str] | None = None,
    strict_render: bool = False,
) -> GenerateResult:
    """Redline every flag in *flags* that the stance mode admits.

    Args:
        session: Active async DB session (caller manages transaction).
        contract: The contract being redlined.
        flags: All flags for the contract (unfiltered) — ``stance.queue_clauses``
            applies the stance-mode severity filter and one-flag-per-clause
            collapse inside this function.
        stance_mode: One of 'light', 'balanced', 'firm'. Named ``stance_mode``
            rather than the plan's ``stance`` to avoid shadowing the
            ``app.services.redline.stance`` module this function calls into.
        analysis_run_id: The current analysis_run, or None. When set, any
            prior redline for a queued flag within this run is deleted
            before the new one is persisted (task 4.7's idempotent rerun).
        review_run_id: The review_run this generation is part of, or None
            (``redlines.py``'s standalone endpoint has no review_run).
        force: Bypasses the task 3.12 input_hash "unchanged" skip on the
            ladder/LLM path -- a 'proposed' redline whose stored
            input_hash matches is regenerated anyway when ``force`` is
            set. Has no effect on a non-'proposed' (decided) redline,
            which is never regenerated, with or without ``force``.
        playbook_version_ids: The analysis run's own pinned playbook
            versions (task 3.5 / C6) — ``AnalysisRun.playbook_version_ids``,
            stored as JSONB strings, so either UUIDs or strings are
            accepted. Rules are resolved from exactly these versions via
            ``routing.resolve_pinned``, never a fresh ``routing.resolve()``,
            so a publish between analysis and redline generation cannot
            change a flag's ladder. ``None``/empty means no pinned versions
            are known (no analysis run yet); every rule-tied flag is then
            skipped with reason ``"rule_not_in_pinned_versions"`` rather
            than silently resolving the playbook's current versions fresh.
        strict_render: Task 5.10 / P2-A part 2 step 5 -- when True
            (``review_pipeline.py``'s full autonomous run; the manual
            ``redlines.py`` route leaves this at its default False),
            ``render.render`` raises ``render.NonInterferenceError``
            instead of just setting ``interference_detected`` when a
            change falls outside the allowed region. Caught here, per
            flag, and recorded in ``failed`` (same shape as any other
            phase-2 exception) rather than aborting the rest of the
            batch -- one flag's strict-render failure must never cost
            every other flag in the same run its own redline.

    Returns:
        A ``GenerateResult`` with the persisted ``Redline`` rows plus
        ``skipped``/``failed``/``assumptions`` bookkeeping.
    """
    # Task 4.6 item 6: an unknown counterparty is None, not a zero/nil UUID
    # placeholder — decision_event.counterparty_id is nullable (migration 013).
    counterparty_id = contract.counterparty_id

    party_role, guessed, basis = await derive_party_role_detail(session, contract)
    assumptions: list[str] = []
    if guessed:
        assumptions.append(party_role_assumption(party_role, basis or "unspecified basis"))

    # Task 5.3 / N3 + placeholder filling: fetched once per call (phase 1,
    # on the session) rather than per flag -- every queued flag's phase-2
    # worker thread reads the same plain dict/strings, never the session or
    # an ORM row directly. `own_role_label`/`counterparty_role_label` feed
    # the prompt's party-role mapping section; `field_values` feeds
    # `validators.fill_placeholders`. Both are pure prompt/fill
    # *enhancements*, never on the critical path a flag must resolve
    # through (unlike the rule/clause lookups below) -- a lookup failure
    # here degrades to "send nothing extra" rather than aborting the whole
    # batch, so a transient issue reading contract_party/contract_field
    # never blocks every other flag's redline.
    own_role_label: str | None = None
    counterparty_role_label: str | None = None
    field_values: dict[str, Any] = {}
    try:
        own_role_label = await get_own_party_role_label(session, contract.id)
        counterparty_role_label = await get_counterparty_role_label(session, contract.id)
        if contract.current_version_id is not None:
            field_rows = await field_repo.values_in_force(session, contract.current_version_id)
            field_values = {key: row.value for key, row in field_rows.items()}
    except Exception:
        logger.warning(
            "contract %s: could not resolve role labels / field values for redline prompts",
            contract.id,
            exc_info=True,
        )

    # C6: resolve against the exact playbook versions the analysis run
    # pinned, not whichever versions are currently published — a publish
    # between analysis and redline generation must never change a flag's
    # rule or ladder. Sequential, not concurrent: both this and the clause
    # load below are bound to the same AsyncSession, which SQLAlchemy does
    # not allow to run concurrently (the old asyncio.gather here was a bug).
    version_ids = [
        v if isinstance(v, uuid.UUID) else uuid.UUID(str(v)) for v in (playbook_version_ids or [])
    ]
    resolved = await routing.resolve_pinned(session, version_ids, contract.context)
    # Task 5.8 / N10: "all", not the default "top" (level 1 only) -- every
    # flag's own clause_id is still always a level-1 clause (clause_map
    # below, and redline.clause_id, are completely unaffected), but
    # targeting.find_target_clause needs the full parent_id tree under it
    # to find the deepest child clause a flag's span actually falls inside.
    # Today's seed data has no clause with a parent_id set at all, so this
    # is a strict superset of the rows "top" would have returned.
    clauses = await clause_repo.get_clauses_for_contract(session, contract.id, level="all")
    if resolved.context_notices:
        logger.warning(
            "contract %s: %d rule(s) kept despite missing deal context: %s",
            contract.id,
            len(resolved.context_notices),
            [(n.rule_key, n.missing_keys) for n in resolved.context_notices],
        )

    # Rules are looked up per flag by the flag's own rule_key only (C10):
    # routing.rule_for_flag's clause-type fallback is never invoked here
    # any more, so a flag with no rule_key (a free-standing vague/high_risk
    # flag, or a global/playbook-scope red-line flag) gets rule=None
    # instead of borrowing whichever rule in the same clause family happens
    # to sort first. See the loop below.
    rules_by_key = routing.rules_by_rule_key(resolved)
    clause_map = {c.id: c for c in clauses}
    # C6: the rule ids actually present in the pinned resolution, so a flag
    # whose matched_rule_id has drifted out of the pinned versions (the rule
    # was removed, or the version itself doesn't resolve) is caught
    # explicitly below rather than silently falling through to rule=None
    # via rule_for_flag's rule_key lookup. getattr guards test doubles that
    # don't set `.id`.
    rule_ids = {getattr(r, "id", None) for r in resolved.rules} - {None}

    # C2: drop flag types that were never meant to reach redline generation
    # (not_assessed, unverified_missing, needs_judgment, pre_approved,
    # insertion-disabled `missing`) before stance filtering, and rank the
    # per-clause primary by zone/red-line severity rather than by flag
    # severity alone. `dependency` flags become secondary issues (below).
    flags_eligible, secondary, skipped = eligibility.classify(flags)
    queued = stance.queue_clauses(flags_eligible, stance_mode, rank=eligibility.primary_rank)

    # Task 5.6 / P2-C + C2: every clause's full set of "other" issues --
    # every eligible flag that lost the primary pick above, plus every
    # `dependency` flag classified as secondary -- grouped by clause so the
    # per-flag loop below can look its own clause up by id in O(1). Built
    # from `flags_eligible`/`secondary` (pre-stance-filter), not `queued`,
    # deliberately: a dependency flag is never stance-filtered at all today
    # (`eligibility.classify` routes it to `secondary` unconditionally), so
    # an "other eligible flag" sharing its clause is treated the same way
    # here for consistency, rather than reintroducing a severity gate nothing
    # else in this pipeline applies to secondary issues.
    eligible_by_clause: dict[uuid.UUID, list[FlagDTO]] = {}
    for f in flags_eligible:
        if f.clause_id is not None:
            eligible_by_clause.setdefault(f.clause_id, []).append(f)
    secondary_by_clause: dict[uuid.UUID, list[FlagDTO]] = {}
    for f in secondary:
        if f.clause_id is not None:
            secondary_by_clause.setdefault(f.clause_id, []).append(f)

    redlines: list[Redline] = []
    failed: list[dict] = []
    # Task 3.10 / P2-E: flags needing an LLM call are queued here instead of
    # calling llm_call.generate_redline inline -- phase 2 below runs them
    # all concurrently, bounded, off the session.
    llm_prepared: list[_LLMPrepared] = []

    # Task 9.7 / plan §R5, §R6: N6 insertion-builder call-out, disabled by
    # default. `eligibility.classify` above already routed every
    # `flag_type == "missing"` flag into `skipped` with reason
    # "insertion_disabled" (N6 stays off) -- this block's only job is to
    # *promote* one of those flags into a real inserted redline, and only
    # when BOTH the family is on the (today empty)
    # `Settings.redline_insertion_families` allowlist AND task 9.6's gate
    # (`insertion_gate.evaluate_insertion_gate`) says `"insert"`.
    #
    # The empty-allowlist check (`insertion_families` below) is the very
    # first thing this block does, before any extra query or loop -- with
    # today's real config (`[]`) this whole block is exactly one attribute
    # read and nothing else. That is the regression-safety property task
    # 9.7's spec calls out as the most important one this task must
    # preserve on the live pipeline: `generate_for_flags` never calls the
    # builder at all while the allowlist is empty.
    #
    # `unverified_missing` flags never reach this block (the `missing_flags`
    # filter below is `flag_type == "missing"` only) -- plan §R5 gate
    # condition 1 ("never unverified_missing") is enforced here
    # independently of, and before, the gate's own identical check, per
    # ground rule 6: a fail-closed property this important is never left to
    # a single layer.
    missing_flags = [f for f in flags if f.flag_type == "missing"]
    insertion_families = get_settings().redline_insertion_families
    if missing_flags and insertion_families:
        family_rows = {row.key: row for row in await taxonomy_repo.list_clause_families(session)}
        family_sort_order = {key: row.sort_order for key, row in family_rows.items()}
        for flag in missing_flags:
            family = flag.clause_type
            if family is None:
                continue
            required_rule_keys = list((flag.detail or {}).get("required_rule_keys") or [])
            if not required_rule_keys and flag.rule_key:
                required_rule_keys = [flag.rule_key]
            family_row = family_rows.get(family)
            decision = insertion_gate.evaluate_insertion_gate(
                flag_type=flag.flag_type,
                zone=flag.zone or "",
                family=family,
                required_rule_keys=required_rule_keys,
                allowlist=insertion_families,
                clauses=clauses,
                presence_patterns={
                    key: row.presence_patterns
                    for key, row in family_rows.items()
                    if row.presence_patterns
                },
                family_synonyms=family_row.synonyms if family_row is not None else [],
                # Task 9.7 does not plumb Document Processing's own
                # `section_not_anchored` ingest warnings through to
                # redline generation -- nothing persists them anywhere
                # `generate_for_flags` can read today (flagged in the task
                # report as a named gap, not fixed here: doing so means a
                # new persisted column/field outside this task's Owns
                # list). Condition 5 therefore always "passes" here. This
                # is harmless in practice: the empty allowlist already
                # makes this whole block dead code on the live pipeline,
                # and conditions 2/3/4 still gate everything else when a
                # family is ever actually enabled.
                unanchored_families=(),
            )
            if decision.action != "insert":
                # "append" (the 08 SAFEGUARDS short-heading-body case) and
                # "skip" both leave the flag exactly as `classify` already
                # left it -- its "insertion_disabled" entry stays in
                # `skipped`. This confirms (never reimplements) task 9.6's
                # own append routing: this call-out never builds an insert
                # for a gate decision of "append".
                continue
            built = insertion.build_insertion(
                family=family,
                required_rule_keys=required_rule_keys,
                rules_by_key=rules_by_key,
                clauses=clauses,
                family_sort_order=family_sort_order,
                family_name=family_row.name if family_row is not None else None,
                party_role=party_role,
                own_role_label=own_role_label,
                counterparty_role_label=counterparty_role_label,
            )
            if built is None:
                # No safe anchor, or no rule in the family actually has
                # rung-0 language to insert -- fail-safe skip (ground rule
                # 6), leaving the existing "insertion_disabled" entry in
                # `skipped` untouched.
                continue
            try:
                async with session.begin_nested():
                    inserted = Redline(
                        contract_id=contract.id,
                        clause_id=None,
                        flag_id=flag.id,
                        review_run_id=review_run_id,
                        analysis_run_id=analysis_run_id,
                        contract_version_id=contract.current_version_id,
                        clause_key=flag.clause_key,
                        target_clause_id=None,
                        stance_mode=stance_mode,
                        position="preferred",
                        replacement_text=built.text,
                        tracked_changes=[dataclasses.asdict(built.change)],
                        alternatives=[],
                        explanation=(
                            f"Inserted a new clause for the missing '{family}' family "
                            "(plan §R5/N6 insertion builder, rung-0 language)."
                        ),
                        counterparty_comment="",
                        rationale={
                            "flag_type": flag.flag_type,
                            "flag_severity": flag.severity,
                            "stance_mode": stance_mode,
                            "insertion": {
                                "family": built.family,
                                "section_number": built.section_number,
                                "anchor_kind": built.anchor_kind,
                                "anchor_clause_id": (
                                    str(built.anchor_clause_id)
                                    if built.anchor_clause_id is not None
                                    else None
                                ),
                                "rule_keys_used": list(built.rule_keys_used),
                                "warnings": list(built.warnings),
                                "gate_reasons": list(decision.reasons),
                            },
                        },
                        status="proposed",
                    )
                    session.add(inserted)
                    await session.flush()
            except IntegrityError:
                skipped.append({"flag_id": str(flag.id), "reason": "concurrent_insert"})
                continue
            # This flag was actually inserted -- drop the blanket
            # "insertion_disabled" entry `classify` added for it above;
            # `skipped` must never claim a flag was dropped when a real
            # redline now exists for it.
            skipped[:] = [s for s in skipped if s.get("flag_id") != str(flag.id)]
            redlines.append(inserted)

    for flag in queued:
        # Task 3.8 / plan §B4: "must land before X1" -- *analysis_run_id*
        # is the caller's one version-consistent run (``redlines.py``'s
        # route resolves it via ``analysis_repo.get_current_run``, which
        # already only returns a run on the contract's current version;
        # ``review_pipeline.py`` passes the run it just created in this
        # same transaction). A flag whose own ``analysis_run_id`` doesn't
        # match it came from ``get_flags_for_contract``'s unscoped
        # fallback (no current run at all, or a race between that fetch
        # and this one after a version promotion) -- i.e. a flag that
        # belongs to a different, possibly superseded run/version. ``!=``
        # treats "both None" (no run-scoping in play at all -- legacy data
        # or a caller that never wired up the run table) as NOT stale, by
        # design: "unknown" must never read as "stale".
        if flag.analysis_run_id != analysis_run_id:
            skipped.append({"flag_id": str(flag.id), "reason": "stale_version"})
            continue

        clause = clause_map.get(flag.clause_id) if flag.clause_id is not None else None
        if clause is None:
            skipped.append({"flag_id": str(flag.id), "reason": "clause_missing"})
            continue

        # C6: a rule-tied flag whose matched rule isn't in the pinned
        # playbook versions (publish drift, or no pinned versions known at
        # all) is skipped rather than silently redlined against a different
        # rule's ladder. Only one flag is skipped, not the whole batch — a
        # caller decides whether every flag failing this way warrants a 409
        # (plan §0 item 10: record the skip, don't block the rest).
        if flag.matched_rule_id is not None and flag.matched_rule_id not in rule_ids:
            skipped.append({"flag_id": str(flag.id), "reason": "rule_not_in_pinned_versions"})
            continue

        # Task 3.8 / plan P1-C: a clause already decided (accepted,
        # rejected, auto_applied, escalated) in this run is never touched
        # again -- no delete, no regeneration, force or not. A 'proposed'
        # row here is NOT skipped; it falls through, and the ladder/LLM
        # path below (task 3.12) either regenerates it or, when its
        # stored input_hash matches, skips the LLM call and leaves it as
        # it is (reason "unchanged"). The deterministic red-line path has
        # no input_hash check -- that regenerate-unconditionally behaviour
        # is unchanged there.
        existing = await redline_repo.get_existing_redline_for_clause(
            session, contract.id, analysis_run_id, clause.id
        )
        if existing is not None and existing.status != "proposed":
            skipped.append({"flag_id": str(flag.id), "reason": "decided"})
            continue

        # Task 3.9 / plan N13: exact-match carry-forward from a prior run
        # of this same contract version, before any LLM work. Guarded on
        # both identity pieces being known -- an unmatched clause_key (no
        # X2 matcher result) or a clause with no computed text_sha256
        # never carries a decision forward (fail-safe direction, plan §0
        # item 10); it just falls through to ordinary generation below.
        carried = None
        if flag.clause_key is not None and clause.text_sha256 is not None:
            carried = await redline_repo.get_decided_redline_for_carry_forward(
                session,
                contract.id,
                contract.current_version_id,
                analysis_run_id,
                flag.clause_key,
                flag.rule_key,
                flag.red_line_id,
                clause.text_sha256,
            )

        if carried is not None:
            try:
                async with session.begin_nested():
                    await redline_repo.delete_proposed_for_clause_in_run(
                        session, contract.id, analysis_run_id, clause.id
                    )
                    copy = Redline(
                        contract_id=contract.id,
                        clause_id=carried.clause_id,
                        flag_id=flag.id,
                        review_run_id=review_run_id,
                        analysis_run_id=analysis_run_id,
                        contract_version_id=carried.contract_version_id,
                        clause_key=carried.clause_key,
                        target_clause_id=carried.target_clause_id,
                        playbook_version_id=carried.playbook_version_id,
                        position_id=carried.position_id,
                        objection_id=carried.objection_id,
                        stance_mode=carried.stance_mode,
                        position=carried.position,
                        replacement_text=carried.replacement_text,
                        tracked_changes=carried.tracked_changes,
                        alternatives=carried.alternatives,
                        explanation=carried.explanation,
                        counterparty_comment=carried.counterparty_comment,
                        rationale={
                            **(carried.rationale or {}),
                            "carried_from": str(carried.id),
                        },
                        status=carried.status,
                    )
                    copy = await redline_repo.create_redline(session, copy)
            except IntegrityError:
                skipped.append({"flag_id": str(flag.id), "reason": "concurrent_insert"})
                continue
            redlines.append(copy)
            continue

        rule = (
            routing.rule_for_flag(flag.rule_key, clause.clause_type, rules_by_key, {})
            if flag.rule_key
            else None
        )

        # Task 5.8 / N10: the deepest clause under `clause` (the level-1
        # clause flag.clause_id always points at -- unchanged by this task)
        # whose own span fully contains the flag's. `target == clause`
        # (by id) only when the flag's span doesn't fall entirely inside
        # one real inline sub-item -- a flag anchored inside a genuine
        # child clause (e.g. "2(a)") returns that child instead; see
        # targeting.find_target_clause's own docstring.
        target = targeting.find_target_clause(clause, clauses, flag.char_start, flag.char_end)
        target_is_nested = target.id != clause.id

        # Task 5.6 / P2-C + C2: every other eligible flag on this clause
        # (lost the primary pick) plus every dependency flag on it --
        # filtered through the same guards the primary flag itself already
        # passed above (stale-run, matched_rule_id in the pinned set) and,
        # for everything except a `dependency` flag, the stance severity
        # gate too (`stance.queue_clauses` on a singleton list -- the same
        # function `queue_clauses` already applied to the whole batch,
        # never a parallel severity table of its own). A `dependency` flag
        # is exempt from the severity gate: `eligibility.classify` routes
        # it to `secondary` unconditionally, with no stance check at all
        # (plan P2-C/C2's own wording -- these are NOT stance-filtered).
        # "Qualifying" otherwise means "would have queued on its own": the
        # fail-safe direction (plan §0 item 10) is fewer secondaries, not
        # more, so a flag failing any of these never reaches the prompt or
        # the decision-event bookkeeping below. Sorted by id for a
        # deterministic candidate order (final prompt/hash ordering is by
        # rendered content, not this order).
        def _qualifies_as_secondary(candidate: FlagDTO) -> bool:
            if candidate.analysis_run_id != analysis_run_id:
                return False
            if candidate.matched_rule_id is not None and candidate.matched_rule_id not in rule_ids:
                return False
            if candidate.flag_type != "dependency" and not stance.queue_clauses(
                [candidate], stance_mode
            ):
                return False
            return True

        clause_secondary_flags = sorted(
            (
                f
                for f in (
                    [f for f in eligible_by_clause.get(flag.clause_id, []) if f.id != flag.id]
                    + secondary_by_clause.get(flag.clause_id, [])
                )
                if _qualifies_as_secondary(f)
            ),
            key=lambda f: str(f.id),
        )

        # C10: a red-line flag with no rule_key (global/playbook-scope,
        # or a contract-wide semantic red line) is not a playbook-ladder
        # deviation — it is prohibited language, full stop. Its "redline"
        # is the mechanical strike/replace in red_line_path, never the LLM,
        # and it never borrows another rule's ladder. A rule-scoped red
        # line (rule_key set) keeps going through the ladder path below
        # exactly as before, since rule_for_flag already resolves it
        # correctly.
        is_ungoverned_red_line = flag.red_line_id is not None and not flag.rule_key
        selection = None
        preferred_position = None
        matched_objection = None
        red_line_info = None

        if is_ungoverned_red_line:
            # Task 5.8 / N10: the deterministic strike/replace runs against
            # only the target clause's own text -- `target.text ==
            # clause.text` whenever `target_is_nested` is False (the
            # common case; also the only case on a flat clause tree), so
            # this is byte-for-byte what ran here before this task in
            # that case.
            build_result = red_line_path.build(target.text, flag, rule)
            if isinstance(build_result, red_line_path.Skip):
                skipped.append({"flag_id": str(flag.id), "reason": build_result.reason})
                continue
            redline_out = build_result
            preferred_language = ladder.rung0_language(rule)
            detail = flag.detail or {}
            red_line_info = {"key": detail.get("red_line_key"), "action": detail.get("action")}

            # The flag's own char_start/char_end are the narrow matched
            # phrase (S2); render.render's interference check must be
            # anchored to the whole struck/replaced sentence instead, or
            # every deterministic red-line redline would be mis-flagged as
            # interference.
            span = red_line_path.match_span(target.text, flag)
            render_flag = (
                flag.model_copy(
                    update={
                        "char_start": target.char_start + span[0],
                        "char_end": target.char_start + span[1],
                    }
                )
                if span is not None
                else flag
            )
            if target_is_nested:
                # Splice the target-scoped replacement back into the full
                # level-1 text before rendering -- render.render's
                # interference check, and the persisted
                # redline.replacement_text, are always level-1-clause-
                # scoped (plan step 4).
                redline_out.replacement_text = targeting.splice_replacement(
                    clause.text,
                    clause.char_start,
                    target.char_start,
                    target.char_end,
                    redline_out.replacement_text,
                )
            # Task 5.10 / P2-A part 2 step 5: this branch runs inline, on
            # the session, not inside phase 2's `asyncio.gather` -- a
            # `NonInterferenceError` here must be caught explicitly, or it
            # would propagate straight out of this whole function and
            # abort every other queued flag's redline along with it.
            try:
                render_result = render.render(
                    clause.text,
                    redline_out.replacement_text,
                    render_flag,
                    clause_char_start=clause.char_start,
                    strict=strict_render,
                )
            except render.NonInterferenceError as exc:
                failed.append(
                    {
                        "flag_id": str(flag.id),
                        "error_class": type(exc).__name__,
                        "error": str(exc),
                    }
                )
                continue
        else:
            # C3: never offer a rung the counterparty hasn't even asked past —
            # matched_position_id is the rung this flag's own clause already
            # sits at (flag.position_id), so only strictly-better rungs survive.
            # Task 6.1 / N11, D1: stance_mode now also gates which zones
            # are offerable (firm: green only; balanced/light: green +
            # yellow; red never, under any stance).
            selection = ladder.select_offered_positions(
                rule,
                contract.context,
                matched_position_id=flag.position_id,
                non_negotiable=flag.non_negotiable,
                stance_mode=stance_mode,
            )
            preferred_position = selection.preferred
            fallback_positions = selection.offered

            # Task 5.7 / N9: fallback rungs that are not ruled out by the
            # rule's own conditions (routing.offerable_positions' fail-closed
            # read) but whose conditions name a context key this deal's
            # context never supplied, and that select_offered_positions'
            # plain `matches()` therefore dropped silently -- surfaced in
            # rationale.withheld_rungs (persist.py) instead, rather than
            # just vanishing from the offered ladder with no trace.
            withheld = ladder.withheld_rungs(
                rule,
                routing.offerable_positions(rule, contract.context),
                fallback_positions,
                matched_position_id=flag.position_id,
                non_negotiable=flag.non_negotiable,
                stance_hidden=selection.stance_hidden,
            )

            # C3: under firm stance, a green flag with nothing better than its
            # own matched rung is skipped outright rather than redlined — saves
            # the LLM call entirely (eligibility.firm_stance_green_skip).
            # Task 6.1 / D3: the one exception -- a counterparty who has
            # already accepted rung 0 for this exact rule before. The hook
            # always returns False today (see its own docstring); this is
            # the deliberate fail-safe until task 9.4.
            if eligibility.firm_stance_green_skip(flag, stance_mode, rule, fallback_positions):
                if not await eligibility.counterparty_accepted_rung0(
                    session, counterparty_id, flag.rule_key
                ):
                    skipped.append({"flag_id": str(flag.id), "reason": "no_better_rung"})
                    continue

            # Rung-0 language comes from the rule's positions only (the legacy
            # flat column is gone, migration 015).
            preferred_language = (
                preferred_position.language
                if preferred_position is not None
                else ladder.rung0_language(rule)
            )
            # Task 5.5 / C4: select_best_objection now matches against the
            # rung this redline actually opens at, not the lowest offered
            # fallback -- see ladder.select_best_objection. Task 6.1
            # follow-up / D4: that rung is `selection.opening`, not always
            # the preferred position any more -- `.opening` already equals
            # `.preferred` for every stance except Light with an offerable
            # green fallback (ladder.py), so this is byte-for-byte the old
            # behaviour for Balanced/Firm and only actually changes the
            # match for the one case D4 exists to fix.
            matched_objection = ladder.select_best_objection(
                rule, selection.opening.id if selection.opening is not None else None
            )

            pattern = await nms_repo.get_counterparty_pattern(
                session, counterparty_id, clause.clause_type
            )
            # ``counterparty_pattern`` now filters to
            # actor='counterparty' (migration 037), so before N14 has
            # produced real counterparty-response events this returns None
            # for every contract. Also fetch ``reviewer_pattern`` (our own
            # accept/reject log, actor='reviewer') so the context string
            # degrades to that signal instead of going fully empty.
            reviewer_pattern = await nms_repo.get_reviewer_pattern(
                session, counterparty_id, clause.clause_type
            )
            nms_context = stance.build_nms_context(
                pattern, stance_mode, reviewer_pattern=reviewer_pattern
            )

            # Task 3.12 / P2-F + N12: the positions actually offered to the
            # model this time -- empty once a hold reason applies, exactly
            # mirroring `llm_call.generate_redline`'s own
            # `positions = [] if hold_reason else (fallback_positions or [])`,
            # so the hash reflects what the model will really see rather
            # than the pre-hold-filter ladder selection.
            offered_positions = [] if selection.hold_reason else fallback_positions
            input_hash = _compute_input_hash(
                clause_text_sha256=getattr(clause, "text_sha256", None),
                clause_text=clause.text,
                flag=flag,
                offered_positions=offered_positions,
                pinned_version_ids=resolved.pinned_version_ids,
                stance_mode=stance_mode,
                nms_context=nms_context,
                field_values=field_values,
                own_role_label=own_role_label,
                counterparty_role_label=counterparty_role_label,
                secondary_flags=clause_secondary_flags,
                clause_char_start=clause.char_start,
            )

            # Task 3.12 / P2-F + N12: a `proposed` row from an earlier call
            # whose own input_hash matches this one means nothing that
            # would change the LLM's output has changed since -- skip the
            # (paid) LLM call entirely rather than regenerating wording
            # that would almost certainly come back identical. `force`
            # bypasses this; a `proposed` row with no recorded input_hash
            # at all (pre-3.12 data, or a non-dict rationale) never matches
            # anything, so it always falls through to regeneration below
            # -- the fail-safe direction (plan §0 item 10): an unknown
            # match status must never read as "unchanged".
            if existing is not None and existing.status == "proposed" and not force:
                existing_rationale = getattr(existing, "rationale", None) or {}
                if (
                    isinstance(existing_rationale, dict)
                    and existing_rationale.get("input_hash") == input_hash
                ):
                    skipped.append({"flag_id": str(flag.id), "reason": "unchanged"})
                    continue

            # Task 3.10 / P2-E: no LLM call here any more -- queue this
            # flag's resolved inputs for phase 2's concurrent generation and
            # move on to the next flag, still sequentially, still on the
            # session. Everything this item's phase-2/3 work needs is a
            # plain snapshot (clause.text/char_start, not `clause` itself)
            # except `clause`/`selection`, which phase 3 reads back on the
            # session and never passes into the worker thread.
            llm_prepared.append(
                _LLMPrepared(
                    flag=flag,
                    clause=clause,
                    clause_text=clause.text,
                    clause_char_start=clause.char_start,
                    preferred_language=preferred_language,
                    nms_context=nms_context,
                    fallback_positions=fallback_positions,
                    hold_reason=selection.hold_reason,
                    rule=rule,
                    preferred_position=preferred_position,
                    matched_objection=matched_objection,
                    selection=selection,
                    input_hash=input_hash,
                    withheld_rungs=withheld,
                    secondary_flags=clause_secondary_flags,
                    target_clause_id=target.id,
                    target_text=target.text if target_is_nested else None,
                    target_char_start=target.char_start if target_is_nested else None,
                    target_char_end=target.char_end if target_is_nested else None,
                    clause_heading_text=getattr(clause, "heading_text", None),
                )
            )
            continue

        # Task 3.8 / plan P1-C: delete this clause's prior `proposed` row
        # (only `proposed` -- a decided row already short-circuited above)
        # and persist the new one inside a SAVEPOINT. A concurrent run that
        # already inserted a redline for the same clause between our
        # `get_existing_redline_for_clause` check above and this insert
        # hits migration 030's unique index; the IntegrityError rolls back
        # only this flag's savepoint, not the whole batch.
        try:
            async with session.begin_nested():
                await redline_repo.delete_proposed_for_clause_in_run(
                    session, contract.id, analysis_run_id, clause.id
                )
                redline, _ = await persist.persist_redline(
                    session,
                    contract.id,
                    counterparty_id,
                    clause.clause_type,
                    flag,
                    redline_out,
                    render_result,
                    stance_mode,
                    preferred_language,
                    review_run_id=review_run_id,
                    analysis_run_id=analysis_run_id,
                    rule=rule,
                    preferred_position=preferred_position,
                    matched_objection=matched_objection,
                    red_line=red_line_info,
                    contract_version_id=contract.current_version_id,
                    clause_key=flag.clause_key,
                    # No `secondary_flags` here: this call is only reached
                    # by the deterministic red-line path
                    # (`is_ungoverned_red_line`), which never calls the
                    # model at all -- a secondary issue's quote/detail was
                    # never actually sent anywhere, so recording it as
                    # "addressed" here would be false provenance (and
                    # would wrongly create/decide an NMS event for a rule
                    # this redline never touched).
                )
                # Record the hold, if any, in rationale.ladder_notices (plan
                # §B2 C1 item 6), and -- task 5.8 / N10 -- the target
                # clause this redline's text was actually generated/spliced
                # against (always, even when it's just `clause` itself).
                # Neither is a `persist_redline` parameter (this task owns
                # generate.py, not the rationale-assembly steps in
                # persist.py), so both are appended here and reflushed
                # instead, same pattern as `ladder_notices` already used.
                redline.target_clause_id = target.id
                extra_rationale: dict = {"target_clause_id": str(target.id)}
                if selection is not None and selection.hold_reason is not None:
                    extra_rationale["ladder_notices"] = {"hold_reason": selection.hold_reason}
                redline.rationale = {
                    **(getattr(redline, "rationale", None) or {}),
                    **extra_rationale,
                }
                await session.flush()
        except IntegrityError:
            skipped.append({"flag_id": str(flag.id), "reason": "concurrent_insert"})
            continue
        redlines.append(redline)

    # Task 3.10 / P2-E, phase 2: every queued LLM item runs concurrently,
    # off the session, bounded to 3 in flight at once. return_exceptions=True
    # means one item's LLMError (or render failure) never cancels the rest
    # of the batch -- gather preserves `llm_prepared`'s order in its result
    # list regardless of completion order, which phase 3 below relies on.
    semaphore = asyncio.Semaphore(3)

    async def _run_one(item: _LLMPrepared) -> Any:
        async with semaphore:
            return await asyncio.to_thread(
                _generate_render_and_open,
                item.clause_text,
                item.flag,
                item.preferred_language,
                item.nms_context,
                stance_mode,
                item.fallback_positions,
                item.hold_reason,
                item.rule,
                contract.context,
                item.clause_char_start,
                field_values=field_values,
                party_role=party_role,
                own_role_label=own_role_label,
                counterparty_role_label=counterparty_role_label,
                secondary_flags=item.secondary_flags,
                target_text=item.target_text,
                target_char_start=item.target_char_start,
                target_char_end=item.target_char_end,
                strict_render=strict_render,
                opening_position=item.selection.opening if item.selection is not None else None,
                clause_heading_text=item.clause_heading_text,
            )

    llm_results: list[Any] = (
        await asyncio.gather(*(_run_one(item) for item in llm_prepared), return_exceptions=True)
        if llm_prepared
        else []
    )

    # Phase 3: persist successes sequentially, in the same order they were
    # queued; record failures instead of raising, so one bad item never
    # loses the rest of the batch's already-paid-for work.
    for item, outcome in zip(llm_prepared, llm_results, strict=True):
        if isinstance(outcome, BaseException):
            if not isinstance(outcome, Exception):
                raise outcome  # e.g. CancelledError -- never swallow this
            failed.append(
                {
                    "flag_id": str(item.flag.id),
                    "error_class": type(outcome).__name__,
                    "error": str(outcome),
                }
            )
            continue
        redline_out, render_result, validation_warnings, effective_opening, alt_sources = outcome
        # Task 5.2 / P2-D: a row carrying a hard-fail code must never read
        # as "unchanged" on a later call -- an unknown/absent input_hash
        # always falls through to regeneration (persist.py's own
        # docstring), so this is the fail-safe way to make sure a
        # hard-failed redline is retried on the very next generation call
        # rather than frozen in place by task 3.12's input_hash skip until
        # someone passes `force`.
        has_hard_fail = any(
            w.get("code") == validators.HARD_FAIL_IDENTICAL for w in validation_warnings
        )

        # Task 6.3 / N15, R7, D8: residual risk per addressed rule, computed
        # against this redline's own final `replacement_text` -- one entry
        # per distinct rule_key among the primary flag and every secondary
        # flag this same redline also addresses (task 5.6's
        # `addressed_flag_ids`/`addressed_rules` machinery; see
        # `persist._rule_provenance_entries` for the analogous dedup this
        # mirrors). The primary rule's own rung is `effective_opening` when
        # D4's swap actually happened, else `item.preferred_position` --
        # exactly the position `persist.persist_redline` itself will record
        # as `effective_position` below. A secondary rule never had a
        # ladder selection run for it at all, so its own rung is just the
        # flag's own already-matched `position_id`, looked up against that
        # rule's own `positions` list (already loaded; no extra query).
        residuals: dict[str, dict] = {}
        primary_position = effective_opening or item.preferred_position
        primary_quote = llm_call.verified_quote(item.clause.text, item.flag, item.clause_char_start)
        primary_residual = residual.compute_residual(
            item.rule,
            primary_position,
            item.flag,
            redline_out.replacement_text,
            flagged_quote=primary_quote,
        )
        if (
            item.rule is not None
            and item.rule.rule_key is not None
            and primary_residual is not None
        ):
            residuals[item.rule.rule_key] = primary_residual
        for sec_flag in item.secondary_flags:
            sec_rule = rules_by_key.get(sec_flag.rule_key) if sec_flag.rule_key else None
            if sec_rule is None or sec_rule.rule_key is None or sec_rule.rule_key in residuals:
                continue
            sec_position = next(
                (p for p in (sec_rule.positions or []) if p.id == sec_flag.position_id), None
            )
            sec_quote = llm_call.verified_quote(item.clause.text, sec_flag, item.clause_char_start)
            sec_residual = residual.compute_residual(
                sec_rule,
                sec_position,
                sec_flag,
                redline_out.replacement_text,
                flagged_quote=sec_quote,
            )
            if sec_residual is not None:
                residuals[sec_rule.rule_key] = sec_residual

        try:
            async with session.begin_nested():
                await redline_repo.delete_proposed_for_clause_in_run(
                    session, contract.id, analysis_run_id, item.clause.id
                )
                redline, _ = await persist.persist_redline(
                    session,
                    contract.id,
                    counterparty_id,
                    item.clause.clause_type,
                    item.flag,
                    redline_out,
                    render_result,
                    stance_mode,
                    item.preferred_language,
                    review_run_id=review_run_id,
                    analysis_run_id=analysis_run_id,
                    rule=item.rule,
                    preferred_position=item.preferred_position,
                    matched_objection=item.matched_objection,
                    red_line=None,
                    contract_version_id=contract.current_version_id,
                    clause_key=item.flag.clause_key,
                    input_hash=None if has_hard_fail else item.input_hash,
                    withheld_rungs=item.withheld_rungs,
                    # Task 6.1 follow-up / D4: `effective_opening` -- from
                    # `_generate_and_render`'s own return, never
                    # `item.selection.opening` directly -- is `None` unless
                    # that function actually swapped `replacement_text` to
                    # match it (see its docstring). This is what makes D4
                    # affect persistence byte-for-byte only when the text
                    # really does describe that rung.
                    opening_position=effective_opening,
                    secondary_flags=[
                        (f, rules_by_key.get(f.rule_key) if f.rule_key else None)
                        for f in item.secondary_flags
                    ],
                    residual=residuals or None,
                )
                # Task 5.8 / N10: recorded unconditionally (unlike the two
                # purely-optional keys below), always even when the target
                # is `item.clause` itself -- same reasoning as the
                # deterministic red-line branch above.
                redline.target_clause_id = item.target_clause_id
                extra_rationale: dict = {"target_clause_id": str(item.target_clause_id)}
                if item.selection is not None and item.selection.hold_reason is not None:
                    extra_rationale["ladder_notices"] = {"hold_reason": item.selection.hold_reason}
                if validation_warnings:
                    extra_rationale["validation_warnings"] = validation_warnings
                # Task 5.10 step 3: `is True`, not a truthy check -- see
                # `_generate_and_render`'s own matching guard for why (bare
                # `MagicMock()` test doubles for `redline_out`).
                if getattr(redline_out, "full_rewrite", None) is True:
                    extra_rationale["full_rewrite"] = True
                # Task 6.4 / N16 (part 2): `{rung: "template"|"llm"|
                # "verbatim"}` provenance for each fallback rung this
                # redline resolved via something other than the plain
                # batched LLM draft -- a rung absent from this dict used
                # the ordinary LLM path, same as before this task.
                if alt_sources:
                    extra_rationale["alt_source"] = alt_sources
                redline.rationale = {
                    **(getattr(redline, "rationale", None) or {}),
                    **extra_rationale,
                }
                await session.flush()
        except IntegrityError:
            skipped.append({"flag_id": str(item.flag.id), "reason": "concurrent_insert"})
            continue
        redlines.append(redline)

    return GenerateResult(
        redlines=redlines,
        skipped=skipped,
        failed=failed,
        assumptions=assumptions,
        pinned_version_ids=resolved.pinned_version_ids,
        context_notices=resolved.context_notices,
    )
