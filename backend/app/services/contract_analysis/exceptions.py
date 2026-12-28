"""Exception reuse (opt-in) — ``contract_analysis_plan.md`` N16, task 6.4;
matching revised by task 8.9 / U11.

Behind ``settings.exception_reuse_enabled`` (default off). When a *yellow*
flag's ``rule_key`` has an approved, unexpired ``playbook_exception`` for
the same counterparty, the same rung, and the same deciding parameter
value, the flag is annotated ``pre_approved`` with the exception's id
instead of going through a fresh approval request.

Never applied to a red flag: a ``block`` red line and any non-negotiable
deviation already resolve to ``zone="red"`` (``evaluator.py``), so
excluding red here also excludes those without a separate check. A
rejected or expired exception gives no relief — only ``status="approved"``
rows with ``expires_at`` null or in the future are ever looked up.
Keyed on ``rule_key`` (text), not a numeric rule id, so an exception
granted against one playbook version still matches after a republish.

Task 8.9 / U11: matching used to compare ``position_id`` (the specific
``rule_position`` row the evaluator matched) instead of ``rung`` (the
stable small int ``rule_position.rung`` column task 8.2's migration 029
added). ``position_id`` is a foreign key to a row that belongs to one
resolved playbook *version* — ``playbook_repo.copy_version`` (called by
``versions.create_draft``, the only way a new draft/republish comes into
being) deep-copies every ``rule_position`` row onto the new version with a
*fresh id*, while copying ``rung`` verbatim. So a republish that re-resolves
against the new version can mint a fresh ``rule_position`` row for the
exact same ladder rung, with a new id, and the old exception's
``position_id`` silently stops matching the new flag's even though it is
the exact same business position. Comparing ``rung`` instead survives
that: ``rung`` is denormalised onto ``playbook_exception`` at grant time
(migration 029, both from both writers below, and backfilled from
``rule_position.rung`` for every pre-migration row) and is copied verbatim
from version to version, so "same rung" is stable across a republish where
the raw FK is not.

Verified against both call sites that write ``playbook_exception.rung``:
``workflows/gate.py`` (``_create_exception_requests``, ~line 141) reads
``rule_position.rung`` directly off the *flag's own* ``position_id``, and
agrees exactly with the "same rung" this module matches on. But
``services/redline/operations.py``'s ``_create_exception_for_acceptance``
(~line 324) writes ``rung = ladder.rung_from_position(redline.position)``
and ``position_id = position.id`` from the *redline's offered position*
(the rung a reviewer chose to concede to), not from the flag that earned
the redline in the first place. For a parameter-only breach (the flag
matched no fallback text at all — ``flag.position_id`` and its rung are
both ``None``) that still got redlined and accepted at some offered rung
N, the resulting exception carries ``rung=N``, not ``rung=None``.

**Known gap, not fixed by task 8.9:** on a later rerun that same
parameter-only flag again has ``position_id=None`` (nothing about its own
matching changed), so ``flag_rung`` is ``None`` while the accepted
exception's ``rung`` is N -- ``exc.rung != flag_rung`` skips it, and the
flag is never reused. This is true both before and after this task's
switch from ``position_id`` to ``rung`` (the old check compared
``position_id`` the same way: ``None`` vs. the redline's offered
``position.id``, which also never matched). The plan's "never matches a
parameter rule" complaint is real, but its root cause is this
accept-path row shape in ``operations.py`` (outside this module's Owns
list), not the position_id/rung choice made here -- see the task's final
report for the flagged-gap writeup. A rung-less fallback (matching a
``position_id=None`` flag against *any* exception for the same rule_key
with the same ``parameter_values``, ignoring ``exc.rung`` entirely) would
close it, but changes what "same position" means for this shape — a
reviewer approved the accepted *rung*, not necessarily "this parameter
value regardless of rung" — so it is not added here without that judgment
call being made explicitly.

**Gap fix (investigating the "modified" outcome feature, advisor-reviewed):**
matching on ``rung``/``parameter_values`` alone, never ``agreed_text``, was
already a known trade-off -- two LLM-generated proposals for the same rung
were never guaranteed byte-identical either. But a reviewer-edited
("modified") acceptance widens that gap materially: the edited text is a
free-form human rewrite, not a model proposal constrained to the rung's own
template, so "same rung, same parameter" is a much weaker proxy for "the
same text an approver actually signed off on." ``find_approved_exceptions``
now excludes any exception whose originating redline carries an edit
(``rationale["edit_history"]``) -- see that function's own docstring for the
exact mechanism.
"""

from __future__ import annotations

import uuid
from datetime import date

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.contract import Contract
from app.db.models.exception import PlaybookException
from app.db.models.playbook import RulePosition
from app.db.models.redline import Redline
from app.services.contract_analysis.models import AnalysisFlag


async def find_approved_exceptions(
    session: AsyncSession, counterparty_id: uuid.UUID | None, rule_keys: set[str]
) -> dict[str, list[PlaybookException]]:
    """Approved, unexpired, unsuspended exceptions for *counterparty_id*,
    grouped by ``rule_key``.

    Looks across every contract with that counterparty, not just the one
    being analysed now — an exception is a standing concession to a
    counterparty, not a per-contract one.

    ``suspended_at IS NULL`` (task 8.9 / U11 addition) is defensive, not a
    reaction to observed behaviour: nothing in the codebase today sets
    ``suspended_at`` to a non-``None`` value for an ``approved`` row (grepped
    across ``app/`` -- the only write is ``approvals/workflow.py``'s own
    ``_clear_suspension``, which only ever clears it back to ``None``; that
    module's docstring also only describes suspension in terms of a
    *pending* row still being decidable, not an already-approved one). If a
    future change does mark an approved row suspended, this filter means it
    is excluded from reuse rather than silently matched -- the cautious
    default (plan §0 item 10) -- without this module needing to change
    again to add it.

    Also excludes an exception whose own ``agreed_text`` came from a
    reviewer-edited ("modified") acceptance rather than the model's plain
    proposal (gap found investigating the "modified" outcome feature,
    advisor-reviewed). ``apply_exception_reuse`` below matches purely on
    ``rung``/``parameter_values`` -- it never looks at ``agreed_text`` --
    and ``operations._create_exception_for_acceptance`` derives both of
    those from the redline's offered rung and the *original* flag, not
    from the edited text itself (an edit never re-derives either). So an
    approver who signed off on one specific edited wording at rung N could
    otherwise have that approval silently reused to pre-approve ordinary
    canonical rung-N language on an unrelated flag -- something nobody
    with authority actually looked at. Detected via a ``NOT EXISTS``
    against ``redline`` rather than a new column: an accepted redline in
    the same contract, matched on ``clause_key`` OR ``flag_id`` (the
    latter alone would miss a secondary-rule exception, whose own
    ``flag_id`` is the secondary flag or ``None`` -- see
    ``_create_exception_for_acceptance``), whose own
    ``rationale["edit_history"]`` key is present (written once per edit by
    ``record_decision``, never removed) marks the exception this way.
    This can over-exclude a different, unedited exception that happens to
    share a clause_key/flag_id with an edited one on the same contract --
    accepted as the safe direction (plan §0 item 10): the worst outcome is
    a fresh approval request where a reuse would otherwise have fired, not
    a silent over-approval.
    """
    if counterparty_id is None or not rule_keys:
        return {}
    today = date.today()
    edited_redline_exists = (
        select(Redline.id)
        .where(
            Redline.contract_id == PlaybookException.contract_id,
            Redline.status == "accepted",
            Redline.rationale.has_key("edit_history"),
            or_(
                Redline.clause_key == PlaybookException.clause_key,
                Redline.flag_id == PlaybookException.flag_id,
            ),
        )
        .exists()
    )
    stmt = select(PlaybookException).where(
        PlaybookException.contract_id.in_(
            select(Contract.id).where(Contract.counterparty_id == counterparty_id)
        ),
        PlaybookException.rule_key.in_(rule_keys),
        PlaybookException.status == "approved",
        PlaybookException.suspended_at.is_(None),
        (PlaybookException.expires_at.is_(None)) | (PlaybookException.expires_at >= today),
        ~edited_redline_exists,
    )
    result = await session.execute(stmt)
    by_key: dict[str, list[PlaybookException]] = {}
    for exc in result.scalars():
        if exc.rule_key is not None:
            by_key.setdefault(exc.rule_key, []).append(exc)
    return by_key


def exceptions_fingerprint(exceptions_by_rule_key: dict[str, list[PlaybookException]]) -> str:
    """A deterministic string fingerprint of *exceptions_by_rule_key* (task
    8.9 / U11), folded into ``service._compute_input_hash``.

    ``find_approved_exceptions`` is looked up once per ``analyze()`` call
    (while reuse is enabled) *before* the cached-run check, specifically so
    a newly approved (or newly expired/withdrawn) exception changes
    ``input_hash`` and forces a fresh run instead of being served back a
    stale cache hit that predates the approval -- "approve, then
    re-analyse" only actually re-evaluates the flag against that exception
    if the hash moves. Sorted by rule_key then id so dict/set ordering
    never affects the fingerprint; includes everything
    ``apply_exception_reuse`` reads (``rung``, ``parameter_values``) plus
    ``expires_at`` (an exception approaching expiry must stop being reused
    the moment it actually expires, not keep serving a cached run from
    while it was still valid) and the exception's own id (so the fresh run
    this forces persists which exception decided it).
    """
    parts: list[str] = []
    for rule_key in sorted(exceptions_by_rule_key):
        for exc in sorted(exceptions_by_rule_key[rule_key], key=lambda e: str(e.id)):
            parts.append(
                f"{rule_key}:{exc.id}:{exc.rung}:{exc.parameter_values!r}:{exc.expires_at}"
            )
    return "|".join(parts)


async def rungs_for_position_ids(
    session: AsyncSession, position_ids: set[uuid.UUID]
) -> dict[uuid.UUID, int | None]:
    """``rule_position.rung`` for each id in *position_ids*, keyed by id.

    Task 8.9 / U11: looked up once per ``analyze()`` call for every
    ``position_id`` a yellow flag carries, so ``apply_exception_reuse``
    below can match on the stable ``rung`` column instead of the
    version-specific ``position_id`` foreign key (see the module
    docstring). A position row missing entirely from the result (e.g. a
    stale id from a rule revision that dropped it) is simply absent from
    the dict — callers treat that the same as "no rung", never raise.
    """
    if not position_ids:
        return {}
    stmt = select(RulePosition.id, RulePosition.rung).where(RulePosition.id.in_(position_ids))
    result = await session.execute(stmt)
    return {row.id: row.rung for row in result}


def apply_exception_reuse(
    flags: list[AnalysisFlag],
    exceptions_by_rule_key: dict[str, list[PlaybookException]],
    rungs_by_position_id: dict[uuid.UUID, int | None] | None = None,
) -> None:
    """Annotate matching yellow flags in place with a pre-approved exception.

    Task 8.9 / U11: "same rung" is now ``rule_position.rung`` (looked up via
    *rungs_by_position_id*, keyed by ``flag.position_id`` — see
    ``rungs_for_position_ids``), not the raw ``position_id`` foreign key,
    so an exception still matches after a republish re-resolves the same
    ladder rung onto a fresh ``rule_position`` row (see the module
    docstring). A flag with no matched position (a pure parameter breach)
    has ``rung=None``, matching only an exception that was itself granted
    with no rung. "Same deciding parameter" is an exact match on
    ``parameter_values`` (the one parameter that decided the zone, per
    ``EvaluationResult`` — not every value extracted). Both rung and
    parameter must match, so a looser or different concession never
    silently covers a stricter one.

    Two fail-safe guards (ground rule: never reuse unless genuinely
    confident it's the same position):

    - A flag that *did* match a position (``position_id`` set) but whose
      id is missing from *rungs_by_position_id* (a stale/deleted row) is
      skipped outright, not treated as ``rung=None`` -- an unresolved rung
      is "unknown", never silently folded into "no rung".
    - When neither side has a rung *and* neither side has any
      parameter_values, there is nothing left to discriminate on but
      ``rule_key`` alone -- too weak a basis to reuse an exception, so
      that combination is skipped too.
    """
    if not exceptions_by_rule_key:
        return
    rungs_by_position_id = rungs_by_position_id or {}
    for flag in flags:
        if flag.zone != "yellow" or not flag.rule_key:
            continue
        if flag.position_id is not None:
            if flag.position_id not in rungs_by_position_id:
                # Unknown rung for a matched position: fail closed.
                continue
            flag_rung = rungs_by_position_id[flag.position_id]
        else:
            flag_rung = None
        for exc in exceptions_by_rule_key.get(flag.rule_key, []):
            if exc.rung != flag_rung:
                continue
            if flag_rung is None and not (exc.parameter_values or flag.parameter_values):
                # No rung and no parameter on either side: rule_key alone
                # is too weak a basis to reuse (ground rule 7).
                continue
            if (exc.parameter_values or {}) != (flag.parameter_values or {}):
                continue
            flag.detail["pre_approved"] = True
            flag.detail["exception_id"] = str(exc.id)
            break
