"""Export module 3b: the approval gate.

Decides, for every redline `app.services.export.selection.load_candidates`
kept (accepted-and-placed, accepted-and-appendixed, AND rejected alike --
appendix text still ships in the final file, so it needs the same scrutiny
as placed text), whether it is safe to export as-is or whether it names a
deviation that still needs an *approved*, unsuspended, text-matching
``playbook_exception`` row before the contract can export at all.

Reuses `app.services.redline.zone_clearance` -- extracted from
``operations.record_decision``'s own final reconciliation sweep -- for
"does this flag currently read as clear", so this module's notion of
"clear" never drifts from what `record_decision` itself would do if asked
the same question right now.

**Critical distinction, found during review:** for an ACCEPTED redline, the
rung that actually governs the exported text is ``redline.position_id``
(the rung the decision was recorded against -- `record_decision` itself
resolves ``_lookup_rule_and_position(session, redline.position_id)``), never
``flag.position_id`` (the rung the flag originally *deviated from* at
review time -- read via `app.workflows.gate._create_approval_requests`,
which never changes once the decision moves the redline to a different,
often-safer rung). Reading the flag's own position here would both block a
contract forever on an already-withdrawn gate row (the common "yellow flag,
accepted at the green rung" case) and silently let an unapproved deviation
through (a flag matched green but toggled/jumped to -- or edited into -- a
yellow/red rung).

Three independent per-flag rules (primary flag, each secondary flag named
in ``rationale["addressed_flag_ids"][1:]`` or ``rationale["addressed_rules"]
[1:]``), gated separately for an ACCEPTED vs a REJECTED redline -- a
rejected redline's proposed rung is irrelevant (it never ships); a rejected
decision gates on each flag's own (pre-fix) zone against the clause's
ORIGINAL text.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.analysis import Flag
from app.db.models.clause import Clause
from app.db.models.exception import PlaybookException
from app.db.models.playbook import PlaybookRule, RulePosition
from app.db.models.redline import Redline
from app.db.repositories import exception_repo, playbook_repo
from app.services.approvals import resolver
from app.services.redline import zone_clearance

_NEEDS_APPROVAL_ZONES = ("yellow", "red")


@dataclass(frozen=True)
class Blocker:
    """Internal-detail-free: never rule_key, zone, approver identity, or
    rationale text -- this can end up in an API error response."""

    clause_label: str
    reason: str


@dataclass(frozen=True)
class ExportGateResult:
    blockers: list[Blocker]
    proposed_count: int
    no_redline_flag_count: int


@dataclass(frozen=True)
class _Need:
    """One pending approval requirement -- the dedup-key fields to look a
    row up by, whether an absent row is exempted (`pre_approved`), and the
    text that must match a row's own `agreed_text` for it to count as
    covering this requirement."""

    rule_key: str | None
    red_line_id: uuid.UUID | None
    flag_id: uuid.UUID | None
    clause_key: uuid.UUID | None
    pre_approved: bool
    exported_text: str


def _label_for_clause(clause: Clause | None, fallback_id: uuid.UUID) -> str:
    if clause is not None:
        if clause.section_number and clause.title:
            return f"{clause.section_number} {clause.title}"
        if clause.title:
            return clause.title
        if clause.section_number:
            return clause.section_number
    # Never "Redline {uuid}" here -- this reaches the 409 body and the
    # exported appendix alike; neither should ever surface an internal id.
    return "Unidentified clause"


async def _resolve_rule_and_position(
    session: AsyncSession, position_id: uuid.UUID | None
) -> tuple[PlaybookRule | None, RulePosition | None]:
    if position_id is None:
        return None, None
    position = await playbook_repo.get_rule_position(session, position_id)
    if position is None:
        return None, None
    rule = await playbook_repo.get_rule_with_children(session, position.rule_id)
    return rule, position


async def _resolve_clause(
    session: AsyncSession, redline: Redline, contract_version_id: uuid.UUID
) -> Clause | None:
    if redline.clause_id is not None:
        clause = await session.get(Clause, redline.clause_id)
        if clause is not None:
            return clause
    if redline.clause_key is not None:
        result = await session.execute(
            select(Clause).where(
                Clause.contract_version_id == contract_version_id,
                Clause.clause_key == redline.clause_key,
            )
        )
        return result.scalar_one_or_none()
    return None


def _pre_approved(flag: Flag | None) -> bool:
    if flag is None or not isinstance(flag.detail, dict):
        return False
    return bool(flag.detail.get("pre_approved"))


# ---------------------------------------------------------------------------
# Accepted: primary flag (governed by `redline.position_id`, NEVER
# `flag.position_id` -- see module docstring).
# ---------------------------------------------------------------------------


async def _accepted_primary_need(
    session: AsyncSession,
    redline: Redline,
    flag: Flag | None,
    rule: PlaybookRule | None,
    position: RulePosition | None,
    *,
    modified: bool,
) -> _Need | None:
    if rule is not None and position is not None:
        rationale = redline.rationale if isinstance(redline.rationale, dict) else {}
        residual_entries = rationale.get("residual") or {}
        residual_entry = (
            residual_entries.get(rule.rule_key)
            if isinstance(residual_entries, dict) and rule.rule_key is not None
            else None
        )
        residual_zone = residual_entry.get("zone") if isinstance(residual_entry, dict) else None
        _effective_zone, primary_effective_zone, _residual_zone = (
            zone_clearance.compute_primary_zone(position.zone, residual_zone, modified=modified)
        )
        if primary_effective_zone == "green":
            return None
        dedup_rule_key = (flag.rule_key if flag is not None and flag.rule_key else None) or (
            rule.rule_key
        )
        return _Need(
            rule_key=dedup_rule_key,
            red_line_id=flag.red_line_id if flag is not None else None,
            # `_create_exception_for_acceptance`'s own non-secondary branch:
            # `flag_id_for_row = redline.flag_id`, `clause_key = redline.
            # clause_key` -- ALWAYS, never `flag.clause_key` (that
            # preference is `secondary`-only, per that function's own
            # docstring: "clause_key prefers the secondary flag's own").
            # Using the flag's clause_key here would compute a different
            # dedup_key than the row this acceptance itself opens, so an
            # approved row would never be found and export would block
            # forever.
            flag_id=redline.flag_id,
            clause_key=redline.clause_key,
            # `_create_exception_for_acceptance` never honours `pre_approved`
            # -- a non-green effective zone here always gets a real row.
            # Exempting it here would let export through on a marker the
            # decision path itself ignores.
            pre_approved=False,
            exported_text=redline.replacement_text,
        )

    # Position-less primary: only the flag's own fields are left to gate
    # on, mirroring `record_decision`'s own ungoverned/red-line-only path.
    if flag is None:
        return None
    # `record_decision` only ever touches a row here (via `_create_
    # exception_for_acceptance`, non-secondary -> `clause_key=redline.
    # clause_key`/`flag_id=redline.flag_id`) when outcome=="modified" AND
    # `flag.red_line_id is not None` AND the fresh rescan still matches --
    # every OTHER position-less case (plain accept at any zone, or a
    # modified decision with no red line at all) never creates/updates
    # anything, so only the review-time row (keyed by the flag's OWN
    # fields -- `app.workflows.gate._create_approval_requests`'s
    # convention) could possibly exist.
    created_at_accept_time = False
    if flag.red_line_id is not None:
        would_have_opened = flag.zone in _NEEDS_APPROVAL_ZONES or modified
        if not would_have_opened:
            return None
        red_line = await playbook_repo.get_red_line(session, flag.red_line_id)
        clear = zone_clearance.red_line_clearance(red_line, redline.replacement_text)
        if clear:
            return None
        created_at_accept_time = modified
    elif flag.zone not in _NEEDS_APPROVAL_ZONES:
        return None

    if created_at_accept_time:
        return _Need(
            rule_key=flag.rule_key,
            red_line_id=flag.red_line_id,
            flag_id=redline.flag_id,
            clause_key=redline.clause_key,
            pre_approved=False,
            exported_text=redline.replacement_text,
        )
    return _Need(
        rule_key=flag.rule_key,
        red_line_id=flag.red_line_id,
        flag_id=flag.id,
        clause_key=flag.clause_key,
        pre_approved=_pre_approved(flag),
        exported_text=redline.replacement_text,
    )


async def _accepted_secondary_need(
    session: AsyncSession, sec_flag: Flag, redline: Redline
) -> _Need | None:
    if sec_flag.zone not in _NEEDS_APPROVAL_ZONES:
        return None

    clear = False
    if sec_flag.matched_rule_id is not None and sec_flag.position_id is not None:
        sec_rule = await playbook_repo.get_rule_with_children(session, sec_flag.matched_rule_id)
        sec_position = await playbook_repo.get_rule_position(session, sec_flag.position_id)
        if sec_rule is not None and sec_position is not None:
            clear, _zone = zone_clearance.residual_clearance(
                sec_rule, sec_position, redline.replacement_text
            )
    elif sec_flag.red_line_id is not None:
        red_line = await playbook_repo.get_red_line(session, sec_flag.red_line_id)
        clear = zone_clearance.red_line_clearance(red_line, redline.replacement_text)

    if clear:
        return None
    return _Need(
        rule_key=sec_flag.rule_key,
        red_line_id=sec_flag.red_line_id,
        flag_id=sec_flag.id,
        clause_key=sec_flag.clause_key,
        pre_approved=_pre_approved(sec_flag),
        exported_text=redline.replacement_text,
    )


# ---------------------------------------------------------------------------
# Rejected: every addressed flag (primary and secondary alike) gates on its
# own ORIGINAL zone against the clause's ORIGINAL text -- `redline.
# position_id`/`replacement_text` describe the discarded fix and are never
# read here.
# ---------------------------------------------------------------------------


async def _rejected_need(
    session: AsyncSession, flag: Flag, original_clause_text: str | None
) -> _Need | None:
    text = original_clause_text or ""
    has_original = original_clause_text is not None
    if flag.position_id is None and flag.red_line_id is not None and has_original:
        if flag.zone not in _NEEDS_APPROVAL_ZONES:
            return None
        red_line = await playbook_repo.get_red_line(session, flag.red_line_id)
        clear = zone_clearance.red_line_clearance(red_line, text)
        if clear:
            return None
    elif flag.zone not in _NEEDS_APPROVAL_ZONES:
        return None

    return _Need(
        rule_key=flag.rule_key,
        red_line_id=flag.red_line_id,
        flag_id=flag.id,
        clause_key=flag.clause_key,
        pre_approved=_pre_approved(flag),
        exported_text=text,
    )


def _covers(row: PlaybookException, exported_text: str) -> bool:
    if row.suspended_at is not None:
        return True
    if row.status != "approved":
        return False
    if row.agreed_text is None:
        return True
    return row.agreed_text == exported_text


async def _secondary_flags(session: AsyncSession, redline: Redline) -> list[Flag]:
    rationale = redline.rationale if isinstance(redline.rationale, dict) else {}
    addressed_flag_ids = rationale.get("addressed_flag_ids") or []
    flags: list[Flag] = []
    for raw_id in addressed_flag_ids[1:]:
        try:
            flag_id = uuid.UUID(str(raw_id))
        except (ValueError, TypeError):
            continue
        flag = await session.get(Flag, flag_id)
        if flag is not None:
            flags.append(flag)
    return flags


async def run_export_gate(
    session: AsyncSession,
    contract_id: uuid.UUID,
    contract_version_id: uuid.UUID,
    winners: list[Redline],
    *,
    proposed_count: int,
    no_redline_flag_count: int = 0,
) -> ExportGateResult:
    exceptions = await exception_repo.list_exceptions_for_contract(session, contract_id)
    latest_by_dedup_key: dict[str, PlaybookException] = {}
    for row in exceptions:
        latest_by_dedup_key[row.dedup_key] = row  # ascending created_at -> last write wins

    blockers: list[Blocker] = []
    seen_dedup_keys: set[str] = set()

    for redline in winners:
        accepted = redline.status == "accepted"
        if not accepted and redline.status != "rejected":
            continue  # undecided (proposed/escalated) never reaches here anyway

        clause = await _resolve_clause(session, redline, contract_version_id)
        original_clause_text = clause.text if clause is not None else None
        rationale = redline.rationale if isinstance(redline.rationale, dict) else {}
        insertion_rationale = rationale.get("insertion")
        if (
            clause is None
            and isinstance(insertion_rationale, dict)
            and insertion_rationale.get("family")
        ):
            # Matches `selection.py`'s own insertion label -- an insertion
            # redline never resolves a `clause`/`clause_key` at all, and
            # "Unidentified clause" would otherwise be the ONLY label an
            # approver ever sees for it in the 409 body.
            label = f"New clause: {insertion_rationale['family']}"
        else:
            label = _label_for_clause(clause, redline.id)

        primary_flag: Flag | None = None
        if redline.flag_id is not None:
            primary_flag = await session.get(Flag, redline.flag_id)

        needs: list[_Need] = []

        if accepted:
            modified = bool(rationale.get("edit_history"))
            primary_rule, primary_position = await _resolve_rule_and_position(
                session, redline.position_id
            )
            primary_rule_key_for_skip = primary_rule.rule_key if primary_rule is not None else None
            primary_has_position = primary_position is not None

            primary_need = await _accepted_primary_need(
                session, redline, primary_flag, primary_rule, primary_position, modified=modified
            )
            if primary_need is not None:
                needs.append(primary_need)

            seen_secondary_rule_keys: set[str] = set()
            flag_by_rule_key: dict[str, Flag] = {}
            for sec_flag in await _secondary_flags(session, redline):
                if sec_flag.rule_key:
                    flag_by_rule_key.setdefault(sec_flag.rule_key, sec_flag)
                if (
                    primary_has_position
                    and sec_flag.rule_key is not None
                    and sec_flag.rule_key == primary_rule_key_for_skip
                ):
                    # Same dedup_key as the primary's own verdict (keyed off
                    # the rule behind `redline.position_id`) -- the
                    # primary's own assessment above already covers it;
                    # mirrors `record_decision`'s own skip.
                    continue
                sec_need = await _accepted_secondary_need(session, sec_flag, redline)
                if sec_flag.rule_key and sec_flag.zone in _NEEDS_APPROVAL_ZONES:
                    # Only mark "seen" when this secondary was actually put
                    # through a clearance check above -- a green/None-zone
                    # flag was never checked at all (returned `None`
                    # immediately on the zone test), so the residual
                    # fallback below must still get a chance at its own
                    # `rule_key` if an EDIT pushed that same rule's residual
                    # to yellow/red (the flag's own stored zone predates
                    # the edit and would otherwise wrongly suppress it).
                    seen_secondary_rule_keys.add(sec_flag.rule_key)
                if sec_need is not None:
                    needs.append(sec_need)

            if modified:
                # Covers every non-primary rule_key with a stored residual
                # entry -- including a degraded secondary rule for which no
                # originating Flag could be recovered at decision time at
                # all (`operations._rescan_secondary_rules_for_modified`
                # still wrote its residual into `rationale["residual"]
                # [rule_key]` and, via `_create_exception_for_acceptance
                # (secondary=True, ...)`, opened a row keyed on `rule_key`+
                # `redline.clause_key` with no `flag_id`/`red_line_id` at
                # all) -- iterating the residual dict directly rather than
                # `rationale["addressed_rules"]` entries, since a malformed/
                # missing entry there must never silently skip a real
                # yellow/red residual.
                residual_entries = rationale.get("residual") or {}
                if isinstance(residual_entries, dict):
                    residual_items = residual_entries.items()
                else:
                    residual_items = ()
                for rk, entry_residual in residual_items:
                    if not rk or rk == primary_rule_key_for_skip or rk in seen_secondary_rule_keys:
                        continue
                    seen_secondary_rule_keys.add(rk)
                    entry_zone = (
                        entry_residual.get("zone") if isinstance(entry_residual, dict) else None
                    )
                    if entry_zone in _NEEDS_APPROVAL_ZONES:
                        # `_create_exception_for_acceptance(secondary=True,
                        # ...)`'s own formula: `flag_id_for_row = secondary_
                        # flag.id if secondary_flag is not None else None`,
                        # `clause_key = flag.clause_key if (secondary and
                        # flag is not None) else redline.clause_key` --
                        # BOTH fields come from the SAME recovered flag (or
                        # both fall back together when none was
                        # recovered), never a `clause_key` from one source
                        # and a null `flag_id` from another; a null
                        # `clause_key` with a null `flag_id` would compute
                        # a dedup_key tail of a random `exc:<uuid>` that
                        # can never match the real row, falsely blocking.
                        matched_sec_flag = flag_by_rule_key.get(rk)
                        needs.append(
                            _Need(
                                rule_key=rk,
                                red_line_id=None,
                                flag_id=(
                                    matched_sec_flag.id if matched_sec_flag is not None else None
                                ),
                                clause_key=(
                                    matched_sec_flag.clause_key
                                    if matched_sec_flag is not None
                                    else redline.clause_key
                                ),
                                pre_approved=False,
                                exported_text=redline.replacement_text,
                            )
                        )
        else:
            flags_for_rejection = []
            if primary_flag is not None:
                flags_for_rejection.append(primary_flag)
            flags_for_rejection.extend(await _secondary_flags(session, redline))
            for flag in flags_for_rejection:
                need = await _rejected_need(session, flag, original_clause_text)
                if need is not None:
                    needs.append(need)

        for need in needs:
            dedup_key_value = resolver.dedup_key(
                exception_id=uuid.uuid4(),
                rule_key=need.rule_key,
                red_line_id=need.red_line_id,
                flag_id=need.flag_id,
                clause_key=need.clause_key,
            )
            row = latest_by_dedup_key.get(dedup_key_value)
            if row is not None and _covers(row, need.exported_text):
                continue
            if row is None and need.pre_approved:
                continue
            if dedup_key_value in seen_dedup_keys:
                continue
            seen_dedup_keys.add(dedup_key_value)
            blockers.append(
                Blocker(
                    clause_label=label,
                    reason="Requires approval before this contract can export.",
                )
            )

    return ExportGateResult(
        blockers=blockers,
        proposed_count=proposed_count,
        no_redline_flag_count=no_redline_flag_count,
    )
