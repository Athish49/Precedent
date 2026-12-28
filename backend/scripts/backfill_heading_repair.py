#!/usr/bin/env python3
"""Standalone, dry-run-first maintenance script: find ``status='proposed'``
redlines whose stored ``replacement_text`` was generated before the
heading-repair fix in ``app/services/redline/targeting.py`` landed, and
which may therefore have silently dropped the clause's own top-level
heading/number -- and, in a separate explicit write mode, repair them.

THIS SCRIPT NEVER RUNS AGAINST THE REAL DATABASE AS PART OF BUILDING IT.
Running it against production is the operator's own decision, made later,
with their own ``DATABASE_URL``.

Why this exists
----------------
``targeting.repair_heading``/``heading_dropped`` are now correct, but a
redline generated or toggled/refined *before* that fix was deployed can
still carry a stored ``replacement_text`` (or ``alternatives[].text``) with
the bug already baked in: the clause's own heading/number silently missing
from the proposed text. This script finds exactly those rows for one
contract at a time, and -- only on request, only after a dry-run -- repairs
them the same way a fresh generation would have, using the exact same
``targeting.repair_heading``/``app.core.diff.differ.diff`` machinery the
rest of the pipeline already uses. It never invents a different diff or a
different heading-detection heuristic.

Modes
-----
Dry-run (default): read-only. Opens a READ ONLY transaction, calls
``assert_namespace``, computes a manifest of what WOULD change, and writes
it to ``--out``. Never flushes, never commits.

    python -m scripts.backfill_heading_repair --contract-id <uuid> --out <path>

Write mode (``--apply``): requires ``--manifest`` (a dry-run manifest file
generated above, for THIS SAME contract) and ``--log`` (a path OUTSIDE this
repository to write a durable before/after record of every row actually
touched -- the manifest/log *contain real contract text*, so they must never
live inside the repo or inside any shared scratch location the user did not
choose themselves). Re-verifies every safety condition under a row lock
immediately before writing; never trusts the manifest's own "after" blindly.

    python -m scripts.backfill_heading_repair --contract-id <uuid> --apply \\
        --manifest <path-to-dry-run-manifest> --log <path-outside-repo>

Eligibility (``status='proposed'`` rows)
-----------------------------------------
1. Must have ``clause_id`` set and the clause's own ``heading_text``
   non-null/non-blank -- otherwise ``ineligible`` (not reported as a row of
   interest at all; there is nothing this script's drift/repair logic can
   even evaluate).
2. The redline's own ``tracked_changes`` (its stored ``equal``/``delete``
   segments, ordered by ``old_start``, concatenated) must reconstruct a
   string that equals ``clause.text`` EXACTLY. If it cannot be reconstructed
   at all, or it does not match, the row is SKIPPED and reported -- never
   touched. This is the drift guard: a clause whose text has since changed
   (re-ingested, matched to a different row, edited) must never have a
   repair computed against stale context.
3. ``targeting.repair_heading`` is run against the reconstructed original,
   the clause's current ``heading_text``, and the stored
   ``replacement_text`` AND every ``alternatives[].text`` entry.
   - If restoring the heading classifies ANY of them (primary or any
     alternative) as ``"heading_changed"`` (a detected deliberate rename,
     not a drop) the WHOLE ROW is REPORT-ONLY -- never included as a write
     candidate. This needs a human, not an automated rewrite.
   - If NONE of them would change at all, the row is excluded entirely
     (``no_change`` -- nothing to repair).
   - Otherwise (something would change, and nothing came back
     ``"heading_changed"``), the validation gate below runs.
4. Validation gate: ``validators.check`` is run against the OLD text and the
   NEW (repaired) text, with the same supporting context
   (rule/parameter/context/flagged_quote/position_language/terms/
   alternative_zones) ``operations._reselect_objection_and_revalidate``
   gathers. If the resulting (hard_fail, warnings) signature differs at all
   -- including the restored heading making the new text identical to the
   original clause (``HARD_FAIL_IDENTICAL``) -- the row is SKIPPED and
   reported rather than silently changing its validation posture.
5. What survives all of the above is a CANDIDATE: included in the dry-run
   manifest, and eligible for write mode.

Decided rows (``accepted``/``auto_applied``/``escalated``) are NEVER
candidates and are NEVER written to by this script, in any mode. They are
only ever included in the manifest's ``report_only`` list, for visibility,
when ``targeting.heading_dropped`` detects a genuinely dropped heading in
their stored ``replacement_text`` -- because
``redline_repo.get_decided_redline_for_carry_forward`` carries a decided
redline's text forward, verbatim, to future contract versions.

What write mode writes
-----------------------
``replacement_text``, ``tracked_changes`` (recomputed with the exact same
``app.core.diff.differ.diff(..., mode="word")`` call
``operations._changes_to_json`` uses), and ``alternatives`` (each entry's
``text`` replaced, every other key -- ``label``, ``position_id``, ``rung``
-- preserved exactly) are always the three fields this script writes as
brand-new values (never mutated in place). It NEVER touches ``status``,
``objection_id``, or ``counterparty_comment``. It never calls
``operations._apply_rung_change`` or
``operations._reselect_objection_and_revalidate``: those re-select the
counterparty objection, re-run the interference/render check, and overwrite
``rationale`` wholesale -- side effects this backfill must not have. It
never creates a ``decision_event``.

``rationale`` itself is, by default, left completely untouched -- this is
where ``rationale["input_hash"]`` actually lives (it is not a separate
column), and every key there survives byte-for-byte. The ONE narrow
exception: if the repair actually changes the PRIMARY ``replacement_text``
(not just an ``alternatives[].text`` entry) and the row's stored
``rationale["interference_detected"]`` is exactly ``True``, this script
re-renders the OLD and the REPAIRED primary text through the same
``app.services.redline.render.render`` call ``operations.py``'s own
``_reselect_objection_and_revalidate`` already makes (same flag, same
``clause_char_start``, same ``anchors.sentence_bounds``-widened
``allowed_span`` -- never the wider full-target-span used for a rung-0
``full_rewrite`` at generation time, since widening can only ever make
clearing EASIER, and this check must stay conservative). The flag is
flipped ``True -> False`` -- and ONLY that one key, every other key in
``rationale`` left exactly as it was -- when ALL of:

- the row is already a write-eligible ``candidate`` by every check above;
- the primary ``replacement_text`` itself actually changed;
- ``rationale["interference_detected"]`` is exactly ``True`` (not missing,
  not some other truthy value);
- ``rationale["red_line"]`` is NOT set -- that key is stamped ONLY on an
  ungoverned-red-line redline (``generate.py``'s ``is_ungoverned_red_line``
  branch), whose own ``render.render`` call was anchored to
  ``red_line_path.match_span`` (a text-quote-matched sentence span), not to
  the flag's own ``char_start``/``char_end`` -- this script's own
  flag-span-based ``allowed_span`` is not proven to cover the same region
  those rows' True was actually set against, so they are excluded outright;
- the redline's own ``flag_id`` resolves to a real ``Flag`` row whose own
  ``clause_id`` matches the redline's ``clause_id`` (never attribute a flag
  to a different clause's interference check);
- that flag's ``char_start``/``char_end`` rebase cleanly onto the clause;
- re-rendering the OLD text with that span reproduces
  ``interference_detected=True, unanchored=False`` -- proving the stored
  flag is actually attributable to an interference finding against THIS
  flag/span, not some other reason the True could have been set for;
- re-rendering the REPAIRED text with the same span comes back
  ``interference_detected=False, unanchored=False`` -- a confirmed,
  anchored "no interference now", never an inconclusive
  couldn't-locate-the-span result.

This is re-verified at apply time exactly like every other field: the
dry-run manifest records whether the flag is clearable, write mode
re-derives it fresh from the locked row, and ONLY clears it when both
agree. It is never written False -> True, and a row whose flag is already
False/missing never even attempts the recompute.

Concurrency / apply-time safety
--------------------------------
Every row is loaded through ``redline_repo.get_redline_for_update`` --
``SELECT ... FOR UPDATE`` -- as the FIRST touch of that row in the write
session (never re-used from an earlier, unlocked load: SQLAlchemy's
identity map would otherwise hand back stale, already-cached attributes
instead of re-reading the locked row). Immediately under that lock:

- the row's own ``contract_id`` matches both the CLI's ``--contract-id`` and
  the manifest's own ``contract_id``;
- ``status`` is still exactly ``"proposed"``;
- ``replacement_text``, ``tracked_changes`` and ``alternatives`` still equal
  the manifest's recorded "before" values byte-for-byte (a toggle changes
  the text while leaving ``status == "proposed"``, so the status check alone
  is not enough);
- the clause is reloaded fresh and the WHOLE classification is re-run
  against it, and the freshly recomputed "after" must equal the manifest's
  own "after" exactly.

Only when every one of those holds does the row get written -- and what
gets written is the FRESHLY recomputed values, never the manifest's own
(stale) copy. Anything else is skipped and reported, never forced through.

Logging / reversibility
-------------------------
Every row actually written has its full before/after ``replacement_text``/
``tracked_changes``/``alternatives`` -- plus an
``interference_detected_cleared`` boolean recording whether this apply also
cleared a stale ``rationale["interference_detected"]`` (see "What write mode
writes" above) -- appended to ``--log`` (a JSON Lines file), flushed and
fsynced to disk BEFORE the transaction commits -- so an interrupted apply
still leaves a durable record of what was *about* to be written, with no
row left unaccounted for. One transaction per contract: on any exception,
the whole contract's transaction rolls back and nothing written so far for
it survives.

Revert path (design only; not implemented by this script): given a log
entry, a row could be safely restored to its "before" values only if it is
STILL ``status == 'proposed'`` AND its current text still equals the
log's own "after" exactly (go through ``get_redline_for_update`` first, same
as apply) -- otherwise a reviewer has since decided it (or toggled/refined
it again) and reverting would silently discard that. When
``interference_detected_cleared`` is ``True``, a correct revert must ALSO
restore ``rationale["interference_detected"]`` back to ``True`` (the
reverted text is the OLD, pre-repair text the flag was originally about);
restoring the text alone and leaving the cleared flag would leave the
reverted row's rationale lying about its own replacement_text. This script
does not implement that revert; it only leaves the log in a shape that
makes it possible.

Migration prerequisite
-------------------------
The ORM models this script loads through (``Redline``, ``Clause``, ``Flag``,
playbook rows) include columns added by migrations 020/030/031/038. If the
database behind ``DATABASE_URL`` is not at least at that migration (at the
time this script was written, the live database was still on migration
019), every query here will fail with an "undefined column" error. This
script detects that shape of failure and prints a clear message instead of
a raw traceback; it does NOT attempt to apply migrations itself, and never
should.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.config import get_settings
from app.core.diff.differ import diff
from app.core.namespace import NamespaceError, assert_namespace, begin_read_only
from app.db.base import get_session_factory, init_db
from app.db.models.analysis import Flag
from app.db.models.redline import Redline
from app.db.repositories import clause_repo, contract_repo, playbook_repo, redline_repo
from app.schemas.analysis import FlagDTO
from app.services.redline import anchors, glossary, llm_call, render, targeting, validators

DECIDED_STATUSES = ("accepted", "auto_applied", "escalated")

# scripts/backfill_heading_repair.py -> scripts/ -> backend/ -> repo root.
# The git root is TWO levels above backend/, not one -- a path like
# "<repo_root>/manifest.json" (outside backend/ but still inside the repo)
# must still be rejected.
REPO_ROOT = Path(__file__).resolve().parents[2]


class MigrationMismatchError(RuntimeError):
    """Raised when the live database is behind the migrations this script's
    ORM models require (see module docstring, "Migration prerequisite")."""


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def _changes_to_json(original: str, revised: str) -> list[dict]:
    """Identical to ``operations._changes_to_json`` -- same diff machinery,
    duplicated (not imported) so this script never depends on another
    module's private helper."""
    import dataclasses  # noqa: PLC0415

    return [dataclasses.asdict(c) for c in diff(original, revised, mode="word")]


def reconstruct_original_text(tracked_changes: Any) -> str | None:
    """Rebuild the text a redline's ``tracked_changes`` was generated
    against, by concatenating its ``equal``/``delete`` segments in
    ``old_start`` order. Returns ``None`` on anything malformed (not a
    list, missing/non-string ``text``, missing/non-int ``old_start``) --
    the caller treats that exactly like a mismatch (skip and report), never
    like a match.
    """
    if not isinstance(tracked_changes, list) or not tracked_changes:
        return None
    segments = []
    for change in tracked_changes:
        if not isinstance(change, dict):
            return None
        op = change.get("op")
        if op not in ("equal", "delete"):
            continue
        text = change.get("text")
        old_start = change.get("old_start")
        if not isinstance(text, str) or not isinstance(old_start, int):
            return None
        segments.append((old_start, text))
    segments.sort(key=lambda item: item[0])
    return "".join(text for _, text in segments)


def _alt_texts(alternatives: list[dict] | None) -> list[str | None]:
    return [entry.get("text") for entry in (alternatives or [])]


def _alt_zones(
    alternatives: list[dict] | None, zone_by_position_id: dict[uuid.UUID, str | None]
) -> list[str | None]:
    zones: list[str | None] = []
    for entry in alternatives or []:
        position_id = entry.get("position_id")
        if not position_id:
            zones.append(None)
            continue
        try:
            zones.append(zone_by_position_id.get(uuid.UUID(str(position_id))))
        except (ValueError, TypeError):
            zones.append(None)
    return zones


def _warning_signature(hard_fail: str | None, warnings: list[dict]) -> str:
    """A stable, order-independent string for comparing two
    ``validators.check`` outcomes. Equal strings mean "the same validation
    posture" -- a hard fail change, a warning added, or a warning removed
    all produce a different string."""
    return json.dumps(
        {
            "hard_fail": hard_fail,
            "warnings": sorted(json.dumps(w, sort_keys=True) for w in warnings),
        },
        sort_keys=True,
    )


def repair_candidate(
    heading_text: str,
    original: str,
    replacement_text: str,
    alternatives: list[dict] | None,
) -> tuple[str, list[dict], bool, bool]:
    """Run ``targeting.repair_heading`` against the primary text and every
    alternative's own text. Returns ``(new_replacement_text,
    new_alternatives, any_heading_changed, any_text_changed)``.

    ``any_heading_changed`` is True the moment ANY of them (primary or any
    alternative) classifies as ``"heading_changed"`` -- the caller must
    treat the WHOLE row as report-only when this is True, never write a
    partial repair. ``any_text_changed`` is True when the primary or at
    least one alternative's text actually differs from before.
    """
    new_replacement, code = targeting.repair_heading(heading_text, original, replacement_text)
    # Any non-None warning code -- today only ever "heading_changed", but
    # never hardcoded to that one literal -- means a human needs to look,
    # never an automated rewrite. A successful silent restoration (case 4)
    # always returns code=None; see targeting.repair_heading's own
    # docstring.
    any_heading_changed = code is not None
    any_text_changed = new_replacement != replacement_text

    new_alternatives: list[dict] = []
    for entry in alternatives or []:
        entry_text = entry.get("text")
        if not isinstance(entry_text, str):
            new_alternatives.append(dict(entry))
            continue
        repaired_text, alt_code = targeting.repair_heading(heading_text, original, entry_text)
        if alt_code is not None:
            any_heading_changed = True
        if repaired_text != entry_text:
            any_text_changed = True
        new_alternatives.append({**entry, "text": repaired_text})

    return new_replacement, new_alternatives, any_heading_changed, any_text_changed


# ---------------------------------------------------------------------------
# Classification (async: reads supporting rows for the validation gate)
# ---------------------------------------------------------------------------


async def _validation_context(
    session: AsyncSession, redline: Redline, clause: Any
) -> tuple[dict[str, Any], dict[uuid.UUID, str | None]]:
    """Gather the same supporting context
    ``operations._reselect_objection_and_revalidate`` passes to
    ``validators.check`` (rule, parameter, context, flagged_quote,
    position_language, terms) -- read-only, never mutates anything. Returns
    the kwargs dict plus a ``{position_id: zone}`` map for alternative-zone
    lookups.
    """
    flag_row = await session.get(Flag, redline.flag_id) if redline.flag_id is not None else None
    flag_dto = FlagDTO.model_validate(flag_row) if flag_row is not None else None

    rule = None
    if redline.position_id is not None:
        position = await playbook_repo.get_rule_position(session, redline.position_id)
        if position is not None:
            rule = await playbook_repo.get_rule_with_children(session, position.rule_id)

    clause_char_start = getattr(clause, "char_start", None)
    flagged_quote = (
        llm_call.verified_quote(clause.text, flag_dto, clause_char_start)
        if flag_dto is not None and clause_char_start is not None
        else None
    )

    terms = glossary.defined_terms(clause.text)
    rationale = redline.rationale if isinstance(redline.rationale, dict) else {}
    position_language = rationale.get("playbook_position")

    context: dict[str, Any] = {}
    deciding_parameter = None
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

    zone_by_position_id = {p.id: p.zone for p in (rule.positions if rule is not None else [])}
    kwargs = {
        "terms": terms,
        "position_language": position_language,
        "flagged_quote": flagged_quote,
        "rule": rule,
        "parameter": deciding_parameter,
        "context": context,
    }
    return kwargs, zone_by_position_id


async def _interference_clearable(
    session: AsyncSession,
    redline: Redline,
    clause: Any,
    original: str,
    new_replacement_text: str,
) -> bool:
    """Decide whether the stale ``rationale["interference_detected"] =
    True`` set by the ORIGINAL (buggy) generation can be confirmed cleared
    on the REPAIRED primary text. See this module's own docstring, "What
    write mode writes", for the exact conditions and reasoning -- this is a
    pure decision function; the caller is the only place that ever mutates
    ``redline.rationale``, and only after ALSO checking the manifest's own
    recorded value agrees (apply-time re-verification, same pattern as
    every other field this script writes).

    Returns ``False`` (never clear) the moment any condition is unmet --
    including simply not applicable (flag already False/missing, or only
    an alternative was repaired) -- WITHOUT ever calling ``render.render``
    in that case, so a stale/missing flag costs nothing extra to leave
    alone.
    """
    rationale = redline.rationale if isinstance(redline.rationale, dict) else None
    if rationale is None or rationale.get("interference_detected") is not True:
        return False
    # The flag is about the PRIMARY text; if only an alternative changed,
    # it is not this script's place to touch rationale at all.
    if new_replacement_text == redline.replacement_text:
        return False
    # An ungoverned red-line redline (generate.py's `is_ungoverned_red_line`
    # branch) anchors render.render to `red_line_path.match_span` -- the
    # sentence containing `flag.detail["matched_text"]`, found by a
    # text-quote search, NOT derived from (and not proven to always
    # contain) the flag's own `char_start`/`char_end`. Recomputing with
    # THIS script's own flag-span-based `allowed_span` could therefore
    # check a different region than the one the original True was set
    # against. `persist.py` stamps `rationale["red_line"]` ONLY on this
    # exact path, so it reliably identifies these rows -- excluded rather
    # than risk clearing against an unverified span.
    if rationale.get("red_line") is not None:
        return False
    if redline.flag_id is None:
        return False

    flag_row = await session.get(Flag, redline.flag_id)
    if flag_row is None:
        return False
    # Never attribute a flag to a different clause's own interference
    # check. A ``None`` clause_id (the flag row's own clause was deleted,
    # ``ON DELETE SET NULL``) is "unknown", not "any clause" -- treated
    # exactly like a mismatch.
    if flag_row.clause_id != redline.clause_id:
        return False

    flag_dto = FlagDTO.model_validate(flag_row)
    clause_char_start = getattr(clause, "char_start", None)
    if clause_char_start is None:
        return False
    if flag_dto.char_start is None or flag_dto.char_end is None:
        return False

    rel_start = flag_dto.char_start - clause_char_start
    rel_end = flag_dto.char_end - clause_char_start
    if not (0 <= rel_start <= rel_end <= len(original)):
        return False
    allowed_span = anchors.sentence_bounds(original, rel_start, rel_end)

    # Re-render the OLD (still-buggy) text first: this is the attribution
    # check -- the stored True must actually be reproducible against THIS
    # flag/span, under the SAME conservative span used below, before it is
    # read as "caused by the dropped heading". If the old text doesn't
    # reproduce it, the stored True may be about something else entirely;
    # leave it alone.
    old_result = render.render(
        original,
        redline.replacement_text,
        flag_dto,
        clause_char_start=clause_char_start,
        allowed_span=allowed_span,
    )
    if not old_result.interference_detected or old_result.unanchored:
        return False

    new_result = render.render(
        original,
        new_replacement_text,
        flag_dto,
        clause_char_start=clause_char_start,
        allowed_span=allowed_span,
    )
    return new_result.interference_detected is False and new_result.unanchored is False


async def classify_proposed_redline(session: AsyncSession, redline: Redline) -> dict[str, Any]:
    """Classify one ``status='proposed'`` redline. Returns a plain dict
    manifest record with a ``"bucket"`` key: ``"ineligible"``, ``"skip"``,
    ``"report_only"``, ``"no_change"``, or ``"candidate"`` -- see this
    module's own docstring for exactly what each means and in what order
    they are checked.
    """
    record: dict[str, Any] = {"redline_id": str(redline.id), "status": redline.status}

    if redline.clause_id is None:
        return {**record, "bucket": "ineligible", "reason": "no_clause_id"}

    clause = await clause_repo.get_clause(session, redline.clause_id)
    if clause is None:
        return {**record, "bucket": "ineligible", "reason": "clause_not_found"}

    heading_text = clause.heading_text
    if not isinstance(heading_text, str) or not heading_text.strip():
        return {**record, "bucket": "ineligible", "reason": "no_heading_text"}

    original = reconstruct_original_text(redline.tracked_changes)
    if original is None:
        return {**record, "bucket": "skip", "reason": "unreconstructable_tracked_changes"}
    if original != clause.text:
        return {**record, "bucket": "skip", "reason": "drift"}

    old_alternatives = redline.alternatives or []
    new_replacement, new_alternatives, any_heading_changed, any_text_changed = repair_candidate(
        heading_text, original, redline.replacement_text, old_alternatives
    )

    if any_heading_changed:
        return {
            **record,
            "bucket": "report_only",
            "reason": "heading_changed",
            "clause_id": str(redline.clause_id),
        }

    if not any_text_changed:
        return {**record, "bucket": "no_change"}

    kwargs, zone_by_position_id = await _validation_context(session, redline, clause)
    old_alt_texts = _alt_texts(old_alternatives)
    new_alt_texts = _alt_texts(new_alternatives)
    old_zones = _alt_zones(old_alternatives, zone_by_position_id)
    new_zones = _alt_zones(new_alternatives, zone_by_position_id)

    old_hard_fail, old_warnings = validators.check(
        original,
        redline.replacement_text,
        alternatives=old_alt_texts,
        alternative_zones=old_zones,
        **kwargs,
    )
    new_hard_fail, new_warnings = validators.check(
        original,
        new_replacement,
        alternatives=new_alt_texts,
        alternative_zones=new_zones,
        **kwargs,
    )

    old_signature = _warning_signature(old_hard_fail, old_warnings)
    new_signature = _warning_signature(new_hard_fail, new_warnings)
    if old_signature != new_signature:
        return {
            **record,
            "bucket": "skip",
            "reason": "validation_differs",
            "detail": {
                "old_hard_fail": old_hard_fail,
                "new_hard_fail": new_hard_fail,
                "old_warnings": old_warnings,
                "new_warnings": new_warnings,
            },
        }

    interference_clearable = await _interference_clearable(
        session, redline, clause, original, new_replacement
    )

    return {
        **record,
        "bucket": "candidate",
        "clause_id": str(redline.clause_id),
        "heading_text": heading_text,
        # Kept as a SEPARATE top-level key (never inside "after") so the
        # apply-time "fresh['after'] != candidate['after']" re-verification
        # check is unaffected by it.
        "interference_clearable": interference_clearable,
        "before": {
            "replacement_text": redline.replacement_text,
            "tracked_changes": redline.tracked_changes,
            "alternatives": old_alternatives,
        },
        "after": {
            "replacement_text": new_replacement,
            "tracked_changes": _changes_to_json(original, new_replacement),
            "alternatives": new_alternatives,
        },
    }


async def classify_decided_redline(
    session: AsyncSession, redline: Redline
) -> dict[str, Any] | None:
    """Report-only check for a decided row (``accepted``/``auto_applied``/
    ``escalated``). Returns a manifest record when ``targeting.
    heading_dropped`` detects a genuine drop against the reconstructed
    original, else ``None`` (nothing worth reporting -- including when the
    row can't be safely reconstructed at all, since there is nothing
    actionable to report about a row that will never be written to either
    way).
    """
    if redline.clause_id is None:
        return None
    clause = await clause_repo.get_clause(session, redline.clause_id)
    if clause is None:
        return None
    heading_text = clause.heading_text
    if not isinstance(heading_text, str) or not heading_text.strip():
        return None
    original = reconstruct_original_text(redline.tracked_changes)
    if original is None or original != clause.text:
        return None
    if targeting.heading_dropped(heading_text, original, redline.replacement_text):
        return {
            "redline_id": str(redline.id),
            "status": redline.status,
            "clause_id": str(redline.clause_id),
            "bucket": "report_only",
            "reason": "decided_heading_dropped",
        }
    return None


async def build_manifest(session: AsyncSession, contract_id: uuid.UUID) -> dict[str, Any]:
    """Classify every redline for one contract into the manifest shape
    written to ``--out``/read back by ``--apply``. Read-only."""
    redlines = await redline_repo.get_redlines_for_contract(session, contract_id)

    candidates: list[dict] = []
    skipped: list[dict] = []
    report_only: list[dict] = []
    no_change: list[dict] = []
    ineligible: list[dict] = []

    for redline in redlines:
        if redline.status == "proposed":
            result = await classify_proposed_redline(session, redline)
            bucket = result["bucket"]
            if bucket == "candidate":
                candidates.append(result)
            elif bucket == "skip":
                skipped.append(result)
            elif bucket == "report_only":
                report_only.append(result)
            elif bucket == "no_change":
                no_change.append(result)
            else:
                ineligible.append(result)
        elif redline.status in DECIDED_STATUSES:
            decided = await classify_decided_redline(session, redline)
            if decided is not None:
                report_only.append(decided)

    return {
        "contract_id": str(contract_id),
        "generated_at": datetime.now(UTC).isoformat(),
        "candidates": candidates,
        "skipped": skipped,
        "report_only": report_only,
        "no_change_excluded": no_change,
        "ineligible": ineligible,
    }


def summarize_manifest(manifest: dict[str, Any]) -> str:
    """Console-safe summary: IDs, reasons, counts only -- never contract
    text (manifest['candidates'][*]['before'/'after'] hold real contract
    text and must only ever go to the manifest FILE, not the console)."""
    lines = [f"contract {manifest['contract_id']}:"]
    lines.append(f"  candidates:     {len(manifest['candidates'])}")
    for c in manifest["candidates"]:
        lines.append(f"    - {c['redline_id']}")
    lines.append(f"  skipped:        {len(manifest['skipped'])}")
    for s in manifest["skipped"]:
        lines.append(f"    - {s['redline_id']} ({s['reason']})")
    lines.append(f"  report_only:    {len(manifest['report_only'])}")
    for r in manifest["report_only"]:
        lines.append(f"    - {r['redline_id']} [{r['status']}] ({r['reason']})")
    lines.append(f"  no_change:      {len(manifest['no_change_excluded'])}")
    lines.append(f"  ineligible:     {len(manifest['ineligible'])}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Write mode
# ---------------------------------------------------------------------------


class ApplyOutcome:
    def __init__(self) -> None:
        self.applied: list[dict[str, Any]] = []
        self.rejected: list[dict[str, Any]] = []


def _fields_match(redline: Redline, before: dict[str, Any]) -> bool:
    return (
        redline.replacement_text == before["replacement_text"]
        and redline.tracked_changes == before["tracked_changes"]
        and redline.alternatives == before["alternatives"]
    )


async def apply_manifest(
    session: AsyncSession,
    contract_id: uuid.UUID,
    manifest: dict[str, Any],
    log_path: Path,
) -> ApplyOutcome:
    """Write mode's core loop. One transaction (the caller's *session*'s
    current transaction) for the whole contract. Every candidate is loaded
    through ``redline_repo.get_redline_for_update`` as the FIRST touch of
    that row in this session, then re-verified from scratch before
    anything is written. See the module docstring's "Concurrency /
    apply-time safety" section.
    """
    if manifest.get("contract_id") != str(contract_id):
        raise ValueError(
            f"Manifest is for contract {manifest.get('contract_id')!r}, "
            f"not the requested {contract_id!s}"
        )

    outcome = ApplyOutcome()
    log_entries: list[dict[str, Any]] = []

    for candidate in manifest.get("candidates", []):
        redline_id = uuid.UUID(candidate["redline_id"])
        before = candidate["before"]

        redline = await redline_repo.get_redline_for_update(session, redline_id)
        if redline is None:
            outcome.rejected.append({"redline_id": str(redline_id), "reason": "not_found"})
            continue
        if str(redline.contract_id) != str(contract_id):
            outcome.rejected.append(
                {"redline_id": str(redline_id), "reason": "wrong_contract"}
            )
            continue
        if redline.status != "proposed":
            outcome.rejected.append(
                {"redline_id": str(redline_id), "reason": "no_longer_proposed"}
            )
            continue
        if not _fields_match(redline, before):
            outcome.rejected.append(
                {"redline_id": str(redline_id), "reason": "changed_since_manifest"}
            )
            continue

        fresh = await classify_proposed_redline(session, redline)
        if fresh.get("bucket") != "candidate" or fresh.get("after") != candidate["after"]:
            outcome.rejected.append(
                {"redline_id": str(redline_id), "reason": "reclassification_mismatch"}
            )
            continue

        after = fresh["after"]
        # Only ever clear the stale interference flag when BOTH the
        # dry-run manifest and this freshly-recomputed classification
        # (re-derived under the lock, against the current clause/flag)
        # agree it is clearable -- same re-verify-before-write discipline
        # as every other field this script writes.
        clear_interference = bool(candidate.get("interference_clearable")) and bool(
            fresh.get("interference_clearable")
        )
        log_entries.append(
            {
                "redline_id": str(redline_id),
                "contract_id": str(contract_id),
                "applied_at": datetime.now(UTC).isoformat(),
                "before": before,
                "after": after,
                "interference_detected_cleared": clear_interference,
            }
        )
        redline.replacement_text = after["replacement_text"]
        redline.tracked_changes = after["tracked_changes"]
        redline.alternatives = after["alternatives"]
        if clear_interference:
            redline.rationale = {**redline.rationale, "interference_detected": False}
        outcome.applied.append({"redline_id": str(redline_id)})

    if log_entries:
        with log_path.open("a", encoding="utf-8") as handle:
            for entry in log_entries:
                handle.write(json.dumps(entry) + "\n")
            handle.flush()
            import os  # noqa: PLC0415

            os.fsync(handle.fileno())

    if outcome.applied:
        await session.flush()

    return outcome


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _reject_path_inside_repo(path: Path, *, label: str) -> None:
    resolved = path.resolve()
    try:
        resolved.relative_to(REPO_ROOT)
    except ValueError:
        return
    raise ValueError(
        f"--{label} ({path}) resolves inside the repository ({REPO_ROOT}); "
        "contract text must never be written there. Use a path outside the repo."
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Detect (dry-run, default) or repair (--apply) proposed redlines whose "
            "stored text may have dropped a clause's heading before the "
            "targeting.repair_heading fix. Scoped to one contract at a time."
        )
    )
    parser.add_argument("--contract-id", required=True, help="Contract UUID to scope to.")
    parser.add_argument(
        "--apply", action="store_true", help="Write mode. Requires --manifest and --log."
    )
    parser.add_argument(
        "--out", type=Path, help="Dry-run: path to write the manifest JSON to (outside the repo)."
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        help="Write mode: path to a dry-run manifest for this same contract.",
    )
    parser.add_argument(
        "--log",
        type=Path,
        help="Write mode: path to append the before/after JSON-lines log to (outside the repo).",
    )
    return parser


def validate_args(args: argparse.Namespace) -> uuid.UUID:
    """Validate CLI arguments, including path-outside-repo checks. Runs
    before any settings/DB access -- this must fail fast on a bad
    invocation without ever touching ``get_settings``/``init_db``."""
    try:
        contract_id = uuid.UUID(args.contract_id)
    except ValueError as exc:
        raise ValueError(f"--contract-id {args.contract_id!r} is not a valid UUID") from exc

    if args.apply:
        if args.manifest is None or args.log is None:
            raise ValueError("--apply requires both --manifest and --log")
        if not args.manifest.exists():
            raise ValueError(f"--manifest {args.manifest} does not exist")
        _reject_path_inside_repo(args.manifest, label="manifest")
        _reject_path_inside_repo(args.log, label="log")
    else:
        if args.out is None:
            raise ValueError("dry-run requires --out")
        _reject_path_inside_repo(args.out, label="out")

    return contract_id


class DatabaseOperationError(RuntimeError):
    """Raised for any ``DBAPIError`` other than a migration mismatch.
    Carries only the exception's TYPE NAME, never its message or args --
    a SQLAlchemy ``DBAPIError`` can include the literal SQL parameters
    (e.g. a failed UPDATE's own ``[parameters: ...]``), which for this
    script's own queries can BE real contract text. A connection error can
    also quote the host. Nothing from the original exception's string form
    is ever surfaced here."""


def _is_undefined_column_error(exc: BaseException) -> bool:
    message = str(exc).lower()
    return "column" in message and ("does not exist" in message or "undefined" in message)


def _reraise_dbapi_error(exc: DBAPIError) -> None:
    """Classify a ``DBAPIError`` into one of this script's own, message-safe
    exception types, and raise that instead -- never let the original
    exception (and its possibly-sensitive message/parameters) escape to a
    caller that might print it."""
    if _is_undefined_column_error(exc):
        raise MigrationMismatchError(
            "The database is missing columns this script's models expect "
            "(migrations 020/030/031/038 or later). Run migrations before "
            "using this script; it will not run them for you."
        ) from exc
    raise DatabaseOperationError(
        f"A database operation failed ({type(exc).__name__}); "
        "details withheld because they may include contract text."
    ) from exc


async def run_dry_run(contract_id: uuid.UUID, out_path: Path) -> int:
    settings = get_settings()
    # Mirrors scripts/check_partition.py's own read-only engine options.
    engine = create_async_engine(
        settings.database_url,
        connect_args={"prepare_threshold": None},
    )
    try:
        async with engine.connect() as conn:
            await begin_read_only(conn)
            session = AsyncSession(bind=conn, expire_on_commit=False)
            try:
                await assert_namespace(session)
                manifest = await build_manifest(session, contract_id)
            finally:
                await session.close()
            await conn.rollback()
    except DBAPIError as exc:
        _reraise_dbapi_error(exc)
    finally:
        await engine.dispose()

    out_path.write_text(json.dumps(manifest, indent=2))
    print(summarize_manifest(manifest))
    print(f"\nFull manifest (including contract text) written to {out_path}")
    return 0


async def run_apply(contract_id: uuid.UUID, manifest_path: Path, log_path: Path) -> int:
    manifest = json.loads(manifest_path.read_text())
    if manifest.get("contract_id") != str(contract_id):
        print(
            f"Manifest {manifest_path} is for contract {manifest.get('contract_id')!r}, "
            f"not --contract-id {contract_id!s}. Refusing to apply."
        )
        return 1

    settings = get_settings()
    init_db(settings.database_url)
    factory = get_session_factory()
    try:
        async with factory() as session:
            await assert_namespace(session)
            outcome = await apply_manifest(session, contract_id, manifest, log_path)
            await session.commit()
    except DBAPIError as exc:
        _reraise_dbapi_error(exc)

    print(
        f"contract {contract_id}: applied {len(outcome.applied)}, rejected {len(outcome.rejected)}"
    )
    for r in outcome.rejected:
        print(f"  rejected {r['redline_id']}: {r['reason']}")
    print(f"before/after log appended to {log_path}")
    return 0


async def _main_async(argv: list[str]) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        contract_id = validate_args(args)
    except ValueError as exc:
        print(f"error: {exc}")
        return 2

    try:
        if args.apply:
            return await run_apply(contract_id, args.manifest, args.log)
        return await run_dry_run(contract_id, args.out)
    except (MigrationMismatchError, NamespaceError, DatabaseOperationError) as exc:
        # Each of these three types' own __str__ is already message-safe
        # (see their docstrings) -- never print a raw DBAPIError/other
        # exception here, which could include contract text.
        print(f"error: {exc}")
        return 1


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_main_async(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    sys.exit(main())
