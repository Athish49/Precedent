"""The exception approval state machine (task 8.3; ``redlining&suggestion_plan.md``
section R3, D6).

Implements the §R3 transition table over ``playbook_exception`` rows:

====================  ===================  ==================================
From                  Action               To
====================  ===================  ==================================
``unassigned``        reassign(role)       ``requested``
``requested``         reassign(role>=floor) ``requested`` (SLA recomputed)
``requested``         approve              ``approved``
``requested``         reject (note)        ``rejected``
``requested`` /       withdraw             ``withdrawn``
``unassigned``
``approved``          (read, past          reads/materialises as ``expired``
                       ``expires_at``)
====================  ===================  ==================================

Anything not listed above raises :class:`app.api.errors.AppError` with code
``invalid_transition`` (409), except approving an ``unassigned`` row, which
raises ``no_approver`` (409) instead -- §R3 calls that out as its own case.

Every transition loads its row with ``SELECT ... FOR UPDATE``
(``exception_repo.get_exception_for_update``) before touching it, so two
concurrent decisions on the same row serialise: the second transaction's
load blocks until the first commits, then sees the row already moved out of
``requested`` and gets ``invalid_transition``.

**Identity is self-asserted.** ``decided_by`` (free text) and, for approve
and reject, ``acting_role_key`` are taken from the caller's request body
as-is -- there is no auth layer behind them (``redlining&suggestion_plan.md``
§R3's "Identity" note; the PRD puts auth out of scope). They guard against
mistakes and leave an audit trail; they do not stop someone acting in bad
faith. A route built on this module must say so in its OpenAPI description.

**Role rules (per row, D6):**

- A row whose own flag is a ``block`` red line or a non-negotiable
  deviation has a *floor* of exactly ``general_counsel`` -- no other role,
  however senior, may decide it.
- Any other row (an ``escalate`` red line, or a plain yellow-zone
  deviation) may be decided by its assigned role, by ``general_counsel``
  (a universal override), or by a *different* role in the *same*
  ``function`` at a strictly higher ``level`` -- never by a higher-level
  role from a *different* function (D6: ``cfo``'s level-4 does not let it
  clear a privacy-function row; ``approver_role.level`` is not a total
  order, so "higher level" alone is never sufficient).

The floor is computed fresh for every decision from the row's *own*
``flag_id`` (via ``resolver.resolve_for_flag``), not copied from any other
row on the same contract or cached on the row at creation time -- two rows
on the same contract (one block, one yellow) must get independent floors.
A row with no flag to re-resolve (e.g. a ladder-acceptance row created by
``operations._create_exception_for_acceptance``, which only ever fires for
an already-yellow accepted position) falls back to its own stored
``approver_role_id``/``floor_role_key`` columns.

**Required info:** approving a row requires a ``provided_info`` mapping
with a non-empty answer for every item in the row's ``required_info``
list, else 422 ``missing_required_info``.

``required_info`` normalisation: the model column is a JSON *list*
(migration 029), but ``resolver.py``'s hard-override paths
(``block_red_line_override``, ``non_negotiable_override``) and its
position/red-line paths still build their result dict's
``"required_info"`` as ``{}`` (a dict), which is what
``app.workflows.gate``/``app.services.redline.operations`` persist onto a
*new* row's ``required_info`` column when one of those paths resolved it.
This task owns the workflow, not ``resolver.py`` or the two creators, so it
cannot fix the dict literal at its source; ``_required_info_items`` below
normalises on read instead, treating a dict's keys (or ``{}``) the same as
a list (or ``[]``). If a row is ever found with the dict shape carrying
real keys, the real fix still belongs in ``resolver.py``, changing those
four ``"required_info": {}`` literals to ``[]``.

**SLA and expiry:** ``overdue``/``overdue_by`` are computed on read with an
injectable clock, never persisted. An ``approved`` row past ``expires_at``
reads as ``expired`` (``effective_status``) and, on the next transition
attempt or list read, is actually flipped to ``expired`` under the row's
own lock (never on a plain single-row GET without one).

**Suspension (D8, task 6.3):** a row with ``suspended_at`` set keeps its
``status`` and can still be approved, rejected, reassigned or withdrawn;
each of those four clears ``suspended_at``/``suspended_reason`` on success.
"""

from __future__ import annotations

import calendar
import uuid
from datetime import UTC, date, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError
from app.db.models.analysis import Flag
from app.db.models.authority import ApproverRole
from app.db.models.exception import PlaybookException
from app.db.repositories import authority_repo, exception_repo
from app.schemas.analysis import FlagDTO
from app.services.approvals import resolver
from app.services.approvals.resolver import GENERAL_COUNSEL_KEY, Approver

# §R3's recommended default, "approve sets expires_at = today + 12 months".
# Deliberately a plain module constant, not a ``config.py`` setting -- that
# file belongs to a different task chain (2.4 -> 3.11 -> 9.6).
DEFAULT_EXPIRY_MONTHS = 12

# States from which no transition is possible (§R3: "rejected, expired and
# withdrawn are terminal").
TERMINAL_STATUSES = frozenset({"rejected", "expired", "withdrawn"})


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _require_text(value: str | None, field: str) -> str:
    if value is None or not value.strip():
        raise AppError(422, "missing_field", f"'{field}' is required.")
    return value


def _add_months(day: date, months: int) -> date:
    """Calendar month add with end-of-month clamping, stdlib only --
    no new third-party date-math dependency added for this."""
    total = day.month - 1 + months
    year = day.year + total // 12
    month = total % 12 + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last_day))


def _required_info_items(row: PlaybookException) -> list[str]:
    """Normalise ``required_info`` to a list of item names.

    See the module docstring's "``required_info`` normalisation" note: the
    column is a JSON list, but a row created through one of
    ``resolver.py``'s non-matrix paths may carry the pre-8.2 dict shape
    (``{}``) instead. Treat a dict's keys the same as a list's items so a
    legacy/mismatched row still behaves correctly rather than crashing.
    """
    info = row.required_info
    if isinstance(info, dict):
        return list(info.keys())
    if isinstance(info, list):
        return list(info)
    return []


def _missing_required_info(row: PlaybookException, provided_info: dict | None) -> list[str]:
    provided = provided_info or {}
    missing = []
    for item in _required_info_items(row):
        answer = provided.get(item)
        if answer is None or (isinstance(answer, str) and not answer.strip()):
            missing.append(item)
    return missing


def _flag_dto(flag: Flag) -> FlagDTO:
    """Build a :class:`FlagDTO` explicitly rather than
    ``FlagDTO.model_validate(flag, from_attributes=True)`` -- a flag fetched
    here may not have been flushed with its server-default ``created_at``
    yet in a test double, so that one field falls back to "now" rather than
    failing validation; every other field is read straight off the ORM row.
    """
    return FlagDTO(
        id=flag.id,
        contract_id=flag.contract_id,
        clause_id=flag.clause_id,
        flag_type=flag.flag_type,
        severity=flag.severity,
        source=flag.source,
        char_start=flag.char_start,
        char_end=flag.char_end,
        detail=flag.detail or {},
        matched_rule_id=flag.matched_rule_id,
        created_at=flag.created_at or datetime.now(UTC),
        rule_key=flag.rule_key,
        zone=flag.zone,
        position_id=flag.position_id,
        red_line_id=flag.red_line_id,
        parameter_values=flag.parameter_values,
        non_negotiable=flag.non_negotiable,
        needs_review=flag.needs_review,
        needs_judgment=flag.needs_judgment,
        clause_key=flag.clause_key,
        clause_type=flag.clause_type,
        analysis_run_id=flag.analysis_run_id,
        playbook_version_id=flag.playbook_version_id,
    )


async def _resolve_floor(
    session: AsyncSession, row: PlaybookException
) -> tuple[str | None, ApproverRole | None]:
    """The per-row ``(floor_role_key, assigned_role)`` pair (§R3: "the floor
    is computed per row from that row's own flag or position").

    Re-resolves through ``resolver.resolve_for_flag`` using the row's own
    ``flag_id`` whenever one exists, so two rows on the same contract (one
    forced to ``general_counsel`` by a block red line, one a plain yellow
    deviation) get independent answers rather than one inheriting the
    other's floor. Falls back to the row's own stored
    ``approver_role_id``/``floor_role_key`` columns when there is no flag to
    re-resolve (a ladder-acceptance row, or a flag that's since been
    deleted -- ``flag_id`` is ``ON DELETE SET NULL``, so that case is really
    just "no flag_id").
    """
    if row.flag_id is not None:
        flag = await session.get(Flag, row.flag_id)
        if flag is not None:
            flag_dto = _flag_dto(flag)
            # Bug fix (companion to operations.py's own approver-routing
            # fix, this task): resolve against the exception ROW's own
            # persisted ``zone`` -- set, at creation/update time
            # (``operations._create_exception_for_acceptance``), from the
            # real, possibly-escalated effective zone, never the flag's
            # own generation-time zone -- when it differs from the flag's.
            # Without this, re-resolving the floor here from the flag's
            # stale zone could let whatever (lower) role the ORIGINAL,
            # pre-escalation zone would have resolved to still approve a
            # request that creation time already routed to a stricter
            # approver for the real (escalated) risk.
            routing_flag_dto = (
                flag_dto.model_copy(update={"zone": row.zone})
                if row.zone is not None and row.zone != flag_dto.zone
                else flag_dto
            )
            approver: Approver = await resolver.resolve_for_flag(session, routing_flag_dto, {})
            assigned_role: ApproverRole | None = None
            if approver.role_id is not None:
                assigned_role = await authority_repo.get_approver_role(session, approver.role_id)
            elif approver.role_key is not None:
                assigned_role = await authority_repo.get_approver_role_by_key(
                    session, approver.role_key
                )
            return approver.floor_role_key, assigned_role

    assigned_role = None
    if row.approver_role_id is not None:
        assigned_role = await authority_repo.get_approver_role(session, row.approver_role_id)
    return row.floor_role_key, assigned_role


def _role_allowed(
    role: ApproverRole, floor_role_key: str | None, assigned_role: ApproverRole | None
) -> bool:
    """D6's role rule for a single row, given its own floor/assigned role.

    A floor (set only for a block red line or a non-negotiable deviation)
    means exactly that role, full stop -- not even a higher-level role in
    the same function clears it, matching §R3's "must be exactly
    ``general_counsel``". With no floor: the assigned role itself, a
    strictly-higher-level role in that *same* function, or
    ``general_counsel`` as a universal override -- never a higher level in
    a *different* function, since ``approver_role.level`` is not a total
    order (D6).
    """
    if floor_role_key is not None:
        return role.key == floor_role_key
    if role.key == GENERAL_COUNSEL_KEY:
        return True
    if assigned_role is None:
        return False
    if role.id == assigned_role.id:
        return True
    return role.function == assigned_role.function and role.level > assigned_role.level


async def _require_role(
    session: AsyncSession,
    floor_role_key: str | None,
    assigned_role: ApproverRole | None,
    acting_role_key: str,
) -> ApproverRole:
    role = await authority_repo.get_approver_role_by_key(session, acting_role_key)
    if role is None or not _role_allowed(role, floor_role_key, assigned_role):
        raise AppError(
            403,
            "insufficient_authority",
            f"Role {acting_role_key!r} is not authorised to decide this exception.",
        )
    return role


async def _load_locked(session: AsyncSession, exception_id: uuid.UUID) -> PlaybookException:
    row = await exception_repo.get_exception_for_update(session, exception_id)
    if row is None:
        raise AppError(404, "not_found", f"Exception {exception_id} not found.")
    return row


async def _materialize_if_expired(
    session: AsyncSession, row: PlaybookException, now: datetime
) -> None:
    """§R3: "materialised under lock on the next transition" -- ``row`` is
    already locked by the caller's ``get_exception_for_update``, so this
    just writes the flip through that same lock."""
    if row.status == "approved" and row.expires_at is not None and row.expires_at <= now.date():
        row.status = "expired"
        await session.flush()


def _clear_suspension(row: PlaybookException) -> None:
    row.suspended_at = None
    row.suspended_reason = None


# ---------------------------------------------------------------------------
# Read-only derivations (no mutation, no lock -- safe on a plain GET/list)
# ---------------------------------------------------------------------------


def effective_status(row: PlaybookException, now: datetime | None = None) -> str:
    """The row's status as it should read right now, without mutating it.

    An ``approved`` row past ``expires_at`` reads as ``expired`` here even
    though the column itself is only flipped under lock on the next
    transition or list read (``exception_repo.materialize_expired_exceptions``).
    """
    now = now or datetime.now(UTC)
    if row.status == "approved" and row.expires_at is not None and row.expires_at <= now.date():
        return "expired"
    return row.status


def is_suspended(row: PlaybookException) -> bool:
    return row.suspended_at is not None


def is_overdue(row: PlaybookException, now: datetime | None = None) -> bool:
    """Only an undecided row (``requested``/``unassigned``) can be overdue --
    passing the SLA never kills a request, and a decided/terminal row has
    nothing left to be late for."""
    if row.status not in ("requested", "unassigned"):
        return False
    if row.sla_due_at is None:
        return False
    now = now or datetime.now(UTC)
    return now > row.sla_due_at


def overdue_by(row: PlaybookException, now: datetime | None = None) -> timedelta | None:
    now = now or datetime.now(UTC)
    if not is_overdue(row, now):
        return None
    return now - row.sla_due_at


# ---------------------------------------------------------------------------
# Transitions
# ---------------------------------------------------------------------------


async def approve_exception(
    session: AsyncSession,
    exception_id: uuid.UUID,
    *,
    decided_by: str,
    acting_role_key: str,
    provided_info: dict[str, str] | None = None,
    expires_at: date | None = None,
    decision_note: str | None = None,
    now: datetime | None = None,
) -> PlaybookException:
    """``requested`` -> ``approved``. Sets ``expires_at`` to
    ``today + DEFAULT_EXPIRY_MONTHS`` unless the caller gives one.

    ``decided_by``/``acting_role_key`` are self-asserted (module docstring).
    """
    now = now or datetime.now(UTC)
    _require_text(decided_by, "decided_by")
    _require_text(acting_role_key, "acting_role_key")

    row = await _load_locked(session, exception_id)
    await _materialize_if_expired(session, row, now)

    if row.status == "unassigned":
        raise AppError(409, "no_approver", "This exception has no approver assigned.")
    if row.status != "requested":
        raise AppError(
            409, "invalid_transition", f"Cannot approve an exception in status {row.status!r}."
        )

    floor_role_key, assigned_role = await _resolve_floor(session, row)
    role = await _require_role(session, floor_role_key, assigned_role, acting_role_key)

    missing = _missing_required_info(row, provided_info)
    if missing:
        raise AppError(
            422,
            "missing_required_info",
            "Every required-info item needs a non-empty answer to approve.",
            detail={"missing": missing},
        )

    row.status = "approved"
    row.decided_by = decided_by
    row.decided_role_key = role.key
    row.decision_note = decision_note
    row.decided_at = now
    row.floor_role_key = floor_role_key
    row.expires_at = (
        expires_at if expires_at is not None else _add_months(now.date(), DEFAULT_EXPIRY_MONTHS)
    )
    _clear_suspension(row)
    await session.flush()
    return row


async def reject_exception(
    session: AsyncSession,
    exception_id: uuid.UUID,
    *,
    decided_by: str,
    acting_role_key: str,
    decision_note: str,
    now: datetime | None = None,
) -> PlaybookException:
    """``requested`` -> ``rejected``. ``decision_note`` is required (§R3)."""
    now = now or datetime.now(UTC)
    _require_text(decided_by, "decided_by")
    _require_text(acting_role_key, "acting_role_key")
    if decision_note is None or not decision_note.strip():
        raise AppError(422, "note_required", "A decision note is required to reject.")

    row = await _load_locked(session, exception_id)
    await _materialize_if_expired(session, row, now)

    if row.status != "requested":
        raise AppError(
            409, "invalid_transition", f"Cannot reject an exception in status {row.status!r}."
        )

    floor_role_key, assigned_role = await _resolve_floor(session, row)
    role = await _require_role(session, floor_role_key, assigned_role, acting_role_key)

    row.status = "rejected"
    row.decided_by = decided_by
    row.decided_role_key = role.key
    row.decision_note = decision_note
    row.decided_at = now
    row.floor_role_key = floor_role_key
    _clear_suspension(row)
    await session.flush()
    return row


async def reassign_exception(
    session: AsyncSession,
    exception_id: uuid.UUID,
    *,
    role_key: str,
    decided_by: str,
    acting_role_key: str | None = None,
    now: datetime | None = None,
) -> PlaybookException:
    """``unassigned``/``requested`` -> ``requested`` with a new
    ``approver_role_id``. The new role must meet the row's own floor (§R3:
    "reassign(role >= floor)"); a role below it is 409 ``below_floor``,
    not 403 -- the caller isn't claiming decision authority of their own
    here, they're naming who should get to decide, so §R3 gives this one a
    distinct code. SLA is recomputed off the new role's
    ``default_sla_hours``.
    """
    now = now or datetime.now(UTC)
    _require_text(decided_by, "decided_by")
    _require_text(role_key, "role_key")

    row = await _load_locked(session, exception_id)
    await _materialize_if_expired(session, row, now)

    if row.status not in ("unassigned", "requested"):
        raise AppError(
            409, "invalid_transition", f"Cannot reassign an exception in status {row.status!r}."
        )

    floor_role_key, assigned_role = await _resolve_floor(session, row)
    role = await authority_repo.get_approver_role_by_key(session, role_key)
    if role is None:
        raise AppError(422, "unknown_role", f"Unknown approver role {role_key!r}.")
    # With no floor and nothing already assigned (an ungoverned deviation,
    # or a flag the escalation matrix never matched), there is no rule to
    # be "below" -- claiming a genuinely unassigned row is always allowed.
    unconfigured = floor_role_key is None and assigned_role is None
    if not _role_allowed(role, floor_role_key, assigned_role) and not unconfigured:
        raise AppError(
            409,
            "below_floor",
            f"Role {role_key!r} is below the required floor for this exception.",
        )

    row.approver_role_id = role.id
    row.floor_role_key = floor_role_key
    row.status = "requested"
    row.sla_due_at = (
        now + timedelta(hours=role.default_sla_hours) if role.default_sla_hours else None
    )
    row.decided_by = decided_by
    if acting_role_key:
        row.decided_role_key = acting_role_key
    _clear_suspension(row)
    await session.flush()
    return row


async def withdraw_exception(
    session: AsyncSession,
    exception_id: uuid.UUID,
    *,
    decided_by: str,
    acting_role_key: str | None = None,
    now: datetime | None = None,
) -> PlaybookException:
    """``unassigned``/``requested`` -> ``withdrawn``. No role-rule check: the
    plan's §R3 table attaches no floor to a withdrawal."""
    now = now or datetime.now(UTC)
    _require_text(decided_by, "decided_by")

    row = await _load_locked(session, exception_id)
    await _materialize_if_expired(session, row, now)

    if row.status not in ("unassigned", "requested"):
        raise AppError(
            409, "invalid_transition", f"Cannot withdraw an exception in status {row.status!r}."
        )

    row.status = "withdrawn"
    row.decided_by = decided_by
    if acting_role_key:
        row.decided_role_key = acting_role_key
    row.decided_at = now
    _clear_suspension(row)
    await session.flush()
    return row
