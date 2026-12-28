"""N14 part 2 (task 9.3): storage, trigger, and closing suspended requests.

Wires task 9.2's pure classifier (``app.services.redline.response_detection
.classify``) into the live pipeline. Nothing calls this module yet except
the post-success hook in ``app.services.document_processing.ingest`` --
see ``detect_and_store_responses`` for the entry point ``ingest.py`` calls
after a successful ingest of a version that has a parent version.

What this does, for one (parent_version -> new_version) pair:

1. Finds every ``redline`` from ``parent_version_id`` that OUR reviewer
   accepted (``status='accepted'``) -- a rejected redline was never sent to
   the counterparty, so it is skipped entirely, never classified.
2. For each, resolves the same-``clause_key`` clause's text in both the
   parent version (``original``) and the new version (``next_text``,
   ``""`` when the clause is gone), and classifies the response with
   task 9.2's ``classify(original, our_final, next_text, key_map)``.
3. Writes one ``decision_event`` row with ``actor='counterparty'`` per
   redline, mapping the classifier's ``kind`` to an ``outcome``
   (``accepted`` -> ``accepted``; ``ignored`` -> ``rejected``; anything
   else -- ``accepted_with_changes``, ``partially_accepted``, ``countered``,
   ``removed`` -- -> ``countered``, per plan §0 item 10's fail-safe
   direction: prefer "countered" over silently dropping a nuance). The
   classifier's own fine-grained ``kind`` is preserved in
   ``response_detail["kind"]`` alongside its ``detail`` dict.
4. Is idempotent: a row already present for this ``(redline_id,
   response_version_id)`` pair (migration 036's partial unique index)
   is skipped before any insert is attempted, so re-running the hook on
   the same version pair creates no duplicates. The unique index is the
   real backstop (a concurrent re-run would otherwise be a race); this
   module's own pre-check just avoids a wasted classify+insert attempt
   in the common sequential case.
5. When the classifier's ``kind`` is ``accepted`` *and* the redline's own
   ``playbook_exception`` is currently suspended (task 6.3's green-residual
   accept-time suspension, ``operations._suspend_exception_for_acceptance``
   -- ``suspended_at``/``suspended_reason`` set, ``status`` left as-is),
   that exception is moved to ``withdrawn`` by calling task 8.3's
   ``workflow.withdraw_exception`` (this module calls it; it does not edit
   ``app/services/approvals/workflow.py`` or ``app/db/repositories
   /exception_repo.py``, which belong to other tasks).

Finding "the same open exception" (``_suspended_exception_for_redline``
below) duplicates the dedup-key computation in
``operations._suspend_exception_for_acceptance`` rather than importing it:
that function is module-private (leading underscore) in a file this task
does not own, so the formula is reproduced here instead of imported. It
must stay byte-for-byte the same key derivation (flag's own ``rule_key``
preferred over the redline's resolved rule, ``flag.red_line_id``, then
``resolver.dedup_key``) or this step would silently never find the row
task 6.3 suspended.

``workflow.withdraw_exception`` only accepts ``decided_by``/
``acting_role_key``/``now`` -- there is no ``reason`` parameter, and this
task is not allowed to add one (``workflow.py`` is owned by task 8.3). The
reason the spec asks for (``counterparty_accepted_green_residual``) is
instead recorded two ways: (a) the triggering ``decision_event`` row itself
already carries ``response_detail`` explaining why, and (b) this module
sets the exception's own ``decision_note`` directly, in the same session,
before calling ``withdraw_exception`` -- a field that function never
touches, so the note survives its flush. ``decided_by`` is set to a fixed
system identifier so the audit trail shows this was an automated
transition, not a person's decision. Flagged as a deviation from the
literal "withdraw ... with reason ..." wording for the owner to confirm.

Also fail-safe (plan §0 item 10): if the suspended row is not in a status
``withdraw_exception`` accepts (``unassigned``/``requested`` -- an
``approved`` suspended row is possible per task 6.3's own docstring), the
resulting ``AppError(..., "invalid_transition", ...)`` is swallowed rather
than raised -- the exception stays suspended, which is the safe direction
(never force a transition the owning module itself refuses), and this is
surfaced in this task's report as a gap for the owner.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.errors import AppError
from app.db.models.analysis import Flag
from app.db.models.clause import Clause
from app.db.models.contract import Contract
from app.db.models.exception import PlaybookException
from app.db.models.nms import DecisionEvent
from app.db.models.playbook import PlaybookRule, RulePosition
from app.db.models.redline import Redline
from app.db.repositories import exception_repo, nms_repo
from app.services.approvals import resolver, workflow
from app.services.redline.response_detection import classify

logger = logging.getLogger(__name__)

_DECIDED_BY_SYSTEM = "system:counterparty_accepted_green_residual"
_WITHDRAW_REASON = "counterparty_accepted_green_residual"

# Task 9.3 spec: accepted -> accepted, ignored -> rejected, everything else
# (accepted_with_changes, partially_accepted, countered, removed) ->
# countered -- the fail-safe default (plan §0 item 10).
_OUTCOME_FOR_KIND = {
    "accepted": "accepted",
    "ignored": "rejected",
}


def _outcome_for_kind(kind: str) -> str:
    return _OUTCOME_FOR_KIND.get(kind, "countered")


# ---------------------------------------------------------------------------
# Small, independently-mockable DB helpers (kept module-level so tests can
# monkeypatch each one directly instead of threading a fully-wired fake
# AsyncSession through every query shape used here).
# ---------------------------------------------------------------------------


async def _get_accepted_redlines(
    session: AsyncSession, parent_version_id: uuid.UUID
) -> list[Redline]:
    """Redlines from *parent_version_id* OUR reviewer accepted. A rejected
    redline was never sent to the counterparty, so it is excluded at the
    query itself -- never fetched, never classified, never stored."""
    result = await session.execute(
        select(Redline).where(
            Redline.contract_version_id == parent_version_id,
            Redline.status == "accepted",
        )
    )
    return list(result.scalars().all())


async def _clause_row(
    session: AsyncSession, version_id: uuid.UUID, clause_key: uuid.UUID
) -> Clause | None:
    result = await session.execute(
        select(Clause).where(
            Clause.contract_version_id == version_id, Clause.clause_key == clause_key
        )
    )
    return result.scalar_one_or_none()


async def _build_key_map(
    session: AsyncSession, parent_version_id: uuid.UUID, new_version_id: uuid.UUID
) -> dict[str, str]:
    """Old section_number -> new section_number, for every clause_key that
    exists in both versions with a non-empty section_number on the parent
    side. Entries where the number didn't change are harmless no-ops for
    ``classify``'s cross-reference rewriter (it skips ``new == old``), so
    they are not filtered out separately here.
    """
    parent_rows = await session.execute(
        select(Clause.clause_key, Clause.section_number).where(
            Clause.contract_version_id == parent_version_id
        )
    )
    new_by_key = dict(
        (
            await session.execute(
                select(Clause.clause_key, Clause.section_number).where(
                    Clause.contract_version_id == new_version_id
                )
            )
        ).all()
    )
    key_map: dict[str, str] = {}
    for clause_key, old_section in parent_rows.all():
        if not old_section:
            continue
        new_section = new_by_key.get(clause_key)
        if new_section:
            key_map[old_section] = new_section
    return key_map


async def _event_exists(
    session: AsyncSession, redline_id: uuid.UUID, response_version_id: uuid.UUID
) -> bool:
    result = await session.execute(
        select(DecisionEvent.id).where(
            DecisionEvent.redline_id == redline_id,
            DecisionEvent.response_version_id == response_version_id,
        )
    )
    return result.first() is not None


async def _contract_counterparty_id(
    session: AsyncSession, contract_id: uuid.UUID
) -> uuid.UUID | None:
    result = await session.execute(
        select(Contract.counterparty_id).where(Contract.id == contract_id)
    )
    row = result.first()
    return row[0] if row else None


async def _resolve_rule_key_and_playbook_version(
    session: AsyncSession, position_id: uuid.UUID | None
) -> tuple[str | None, uuid.UUID | None]:
    """Mirrors ``operations._lookup_rule_and_position`` closely enough for
    this module's own needs (just ``rule_key``/``playbook_version_id``) --
    reimplemented rather than imported since that helper is private to a
    file this task does not own."""
    if position_id is None:
        return None, None
    position = await session.get(RulePosition, position_id)
    if position is None:
        return None, None
    rule = await session.get(PlaybookRule, position.rule_id)
    if rule is None:
        return None, None
    return rule.rule_key, rule.playbook_version_id


async def _suspended_exception_for_redline(
    session: AsyncSession, redline: Redline, resolved_rule_key: str | None
) -> PlaybookException | None:
    """The open ``playbook_exception`` task 6.3 suspended for this redline's
    acceptance, if any -- same dedup-key derivation as
    ``operations._suspend_exception_for_acceptance`` (duplicated, see this
    module's docstring). Returns ``None`` when there is no open row for the
    key, or the row exists but isn't currently suspended.
    """
    flag: Flag | None = None
    if redline.flag_id is not None:
        flag = await session.get(Flag, redline.flag_id)

    rule_key = None
    if flag is not None and flag.rule_key:
        rule_key = flag.rule_key
    elif resolved_rule_key:
        rule_key = resolved_rule_key

    red_line_id = flag.red_line_id if flag is not None else None
    key = resolver.dedup_key(
        exception_id=uuid.uuid4(),
        rule_key=rule_key,
        red_line_id=red_line_id,
        flag_id=redline.flag_id,
        clause_key=redline.clause_key,
    )
    existing = await exception_repo.get_open_exception_by_dedup_key(
        session, redline.contract_id, key
    )
    if existing is None or existing.suspended_at is None:
        return None
    return existing


async def _close_suspended_exception(session: AsyncSession, exception: PlaybookException) -> None:
    """Withdraw a suspended exception via task 8.3's
    ``workflow.withdraw_exception`` -- see this module's docstring for why
    ``decision_note`` (not a ``reason`` kwarg, which that function has no
    parameter for) carries the close reason, and why an
    ``invalid_transition`` AppError (a suspended row whose ``status`` is
    ``approved``, which ``withdraw_exception`` refuses) is swallowed rather
    than raised.
    """
    exception.decision_note = _WITHDRAW_REASON
    await session.flush()
    try:
        await workflow.withdraw_exception(
            session,
            exception.id,
            decided_by=_DECIDED_BY_SYSTEM,
        )
    except AppError as exc:
        if exc.code != "invalid_transition":
            raise
        logger.warning(
            "counterparty accepted a green-residual redline whose suspended "
            "exception %s is in status %r, which workflow.withdraw_exception "
            "refuses to transition from -- left suspended (fail-safe).",
            exception.id,
            exception.status,
        )


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


async def detect_and_store_responses(
    session: AsyncSession,
    *,
    contract_id: uuid.UUID,
    parent_version_id: uuid.UUID,
    new_version_id: uuid.UUID,
) -> int:
    """Classify the counterparty's response to every redline OUR reviewer
    accepted on *parent_version_id*, against the matching clause in
    *new_version_id*, storing one ``decision_event`` (``actor=
    'counterparty'``) per redline. Idempotent: re-calling with the same
    *parent_version_id*/*new_version_id* pair creates no duplicate events.

    Returns the number of new events written (0 on a pure re-run).
    """
    redlines = await _get_accepted_redlines(session, parent_version_id)
    if not redlines:
        return 0

    key_map = await _build_key_map(session, parent_version_id, new_version_id)
    counterparty_id = await _contract_counterparty_id(session, contract_id)

    created = 0
    for redline in redlines:
        if redline.clause_key is None:
            # No stable clause identity to look the clause up by in the new
            # version -- nothing safe to classify against. Skip, never
            # guess.
            continue
        if await _event_exists(session, redline.id, new_version_id):
            continue

        parent_clause = await _clause_row(session, parent_version_id, redline.clause_key)
        original = parent_clause.text if parent_clause is not None else ""
        new_clause = await _clause_row(session, new_version_id, redline.clause_key)
        next_text = new_clause.text if new_clause is not None else ""
        our_final = redline.replacement_text or ""

        kind, detail = classify(original, our_final, next_text, key_map)
        outcome = _outcome_for_kind(kind)

        rule_key, playbook_version_id = await _resolve_rule_key_and_playbook_version(
            session, redline.position_id
        )
        clause_type = parent_clause.clause_type if parent_clause is not None else "unknown"

        # D3 gap fix (advisor-reviewed): `our_final` above already reads
        # `redline.replacement_text`, which `operations.record_decision`
        # overwrites with the reviewer's edited text on a "modified"
        # decision -- so `classify` always compares the counterparty's
        # response against what we actually sent, edited or not, and
        # `position_offered`/`outcome` below are correct as far as they go.
        # But `position_offered` only ever names the RUNG (`redline.
        # position`, a label an edit never changes), never the wording --
        # so a clean counterparty acceptance of an edited redline is
        # stored identically to one of an unedited rung-0 proposal, and
        # `nms_repo.counterparty_accepted_rung0` (D3's own "has this
        # counterparty ever accepted our rung-0 position before" check)
        # cannot tell the two apart. That matters because the edited text
        # may differ materially from the rung's own canonical language, so
        # an edited acceptance should not, by itself, count as evidence
        # the counterparty already agreed to the rung's *canonical*
        # wording. The one caller, `eligibility.firm_stance_green_skip`'s
        # D3 exception (`generate.py`), reads a True return as "there is
        # still negotiating value in re-asserting this position" and
        # generates a redline instead of skipping -- so letting an edited
        # acceptance count here means an unnecessary LLM call/redline for a
        # green flag that had nothing better to offer, not a bypassed
        # approval; low severity, but still wrong evidence for the check to
        # act on. Recording this marker (only when the redline carries at
        # least one edit -- `rationale["edit_history"]`, written by
        # `record_decision`) lets that check exclude these rows without
        # changing `outcome`/`position_offered` themselves, which stay
        # accurate accounts of what was actually sent and what the
        # counterparty actually did with it.
        rationale = redline.rationale if isinstance(redline.rationale, dict) else {}
        our_text_edited = bool(rationale.get("edit_history"))

        event = DecisionEvent(
            id=uuid.uuid4(),
            contract_id=contract_id,
            counterparty_id=counterparty_id,
            clause_type=clause_type,
            position_offered=redline.position,
            recommended_stance=redline.stance_mode,
            outcome=outcome,
            final_text=next_text or None,
            rule_key=rule_key,
            position_id=redline.position_id,
            playbook_version_id=playbook_version_id,
            actor="counterparty",
            response_detail={
                **detail,
                "kind": kind,
                **({"our_text_edited": True} if our_text_edited else {}),
            },
            redline_id=redline.id,
            response_version_id=new_version_id,
        )
        await nms_repo.create_decision_event(session, event)
        created += 1

        if kind == "accepted":
            suspended = await _suspended_exception_for_redline(session, redline, rule_key)
            if suspended is not None:
                await _close_suspended_exception(session, suspended)

    return created


async def run_post_ingest_hook(
    session_factory: async_sessionmaker[AsyncSession] | Callable[[], AsyncSession],
    *,
    contract_id: uuid.UUID,
    new_version_id: uuid.UUID,
    parent_version_id: uuid.UUID | None,
) -> None:
    """The minimal call-out ``ingest.py``'s post-success hook makes. A no-op
    when *parent_version_id* is ``None`` (a v1 upload has no prior version
    to compare against). Opens and commits its own session -- never the
    caller's -- and never raises: an error here must never fail an ingest
    that has already succeeded (same fail-safe direction as the embedding
    step right next to this hook in ``ingest.py``).
    """
    if parent_version_id is None:
        return
    try:
        async with session_factory() as session:
            await detect_and_store_responses(
                session,
                contract_id=contract_id,
                parent_version_id=parent_version_id,
                new_version_id=new_version_id,
            )
            await session.commit()
    except Exception:  # noqa: BLE001 — never fail an already-succeeded ingest
        logger.exception(
            "counterparty-response detection failed for contract %s, "
            "version %s (parent %s) -- ingest already succeeded, so this "
            "is logged and swallowed, not raised.",
            contract_id,
            new_version_id,
            parent_version_id,
        )
