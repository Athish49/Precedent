"""S3 rationale assembly and persistence (T-049).

Assembles the deterministic ``rationale`` dict, persists a ``Redline`` row,
and appends a ``DecisionEvent`` with outcome="pending".  No LLM calls here.

Task 5.6 / P2-C + C5: one redline can now address more than one flag (the
primary flag plus any secondary issues on the same clause --
``generate_for_flags``'s per-clause grouping). ``rationale`` records every
addressed flag id and, when more than one distinct rule is involved, each
rule's own provenance; one ``pending`` ``DecisionEvent`` is appended per
distinct addressed rule_key, not one event total.
"""

from __future__ import annotations

import dataclasses
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.llm.schemas.redline import RedlineOut
from app.db.models.nms import DecisionEvent
from app.db.models.redline import Redline
from app.db.repositories import authority_repo, nms_repo, redline_repo
from app.schemas.analysis import FlagDTO
from app.schemas.playbook import ResolvedRule, RuleObjectionResponse, RulePositionResponse
from app.services.redline import ladder
from app.services.redline.render import RenderResult


async def _approver_role_keys(
    session: AsyncSession, role_ids: set[uuid.UUID]
) -> dict[uuid.UUID, str]:
    """Task 5.7 / N8: resolve each distinct ``approver_role_id`` already
    stamped onto the preferred position / alternatives (deterministically,
    by ``ladder.reconcile_alternatives``) to that role's own string
    ``key`` -- the DB lookup ``ladder.py`` (pure, no session) can't make
    itself. One query per distinct id; *role_ids* is bounded by the
    ladder's own rung count (typically a handful), so this is never a
    real N+1 concern. An id that doesn't resolve (deleted role,
    inconsistent data) is simply absent from the result rather than
    raising -- callers treat a missing key the same as "no approver role
    set".
    """
    keys: dict[uuid.UUID, str] = {}
    for role_id in role_ids:
        role = await authority_repo.get_approver_role(session, role_id)
        if role is not None:
            keys[role_id] = role.key
    return keys


def related_moves(rule: ResolvedRule | None, current_position_id: uuid.UUID | None) -> list[dict]:
    """Objections recommending a position outside *rule*'s own ladder
    (task 5.5 / plan §8 "C4": "cross-rule recommendations go to
    rationale.related_moves").

    ``ladder.select_best_objection`` only ever matches an objection whose
    ``recommended_position_id`` equals *current_position_id* and belongs to
    *rule*'s own ladder. An objection recommending some other rule's
    position entirely is never a counterparty-comment match for this
    redline, but it is not nothing either -- it is a hint that conceding
    here is sometimes traded against a move elsewhere. Those are collected
    here, sorted by objection id for determinism, as a side channel rather
    than silently dropped. Excludes *current_position_id* itself (that is
    an in-ladder match, not a cross-rule one) and any objection recommending
    a position that *is* one of this rule's own (whether or not it was
    selected as the best match).
    """
    if rule is None:
        return []
    own_position_ids = {p.id for p in rule.positions}
    moves = [
        {
            "objection_id": str(objection.id),
            "recommended_position_id": str(objection.recommended_position_id),
        }
        for objection in rule.objections
        if objection.recommended_position_id is not None
        and objection.recommended_position_id != current_position_id
        and objection.recommended_position_id not in own_position_ids
    ]
    moves.sort(key=lambda m: m["objection_id"])
    return moves


def _rule_provenance_entries(
    flag: FlagDTO,
    rule: ResolvedRule | None,
    preferred_position: RulePositionResponse | None,
    secondary_flags: list[tuple[FlagDTO, ResolvedRule | None]],
) -> list[dict]:
    """Task 5.6 / P2-C + C5: one provenance entry per *distinct* rule_key
    this redline addresses -- the primary rule first (even when it is
    ``None``, the ungoverned/free-form case, exactly as before this task),
    then one more entry for every secondary flag whose own rule_key hasn't
    already been seen.

    Each entry is plain JSON-serialisable data (string ids, never UUID
    objects) because it is stored verbatim in ``rationale["addressed_rules"]``
    and read back later by ``operations.record_decision`` -- a toggle/
    refine between generation and decision must never disturb a secondary
    rule's own provenance the way it legitimately moves the primary rule's
    rung, so this is a frozen snapshot from generation time, not something
    re-resolved against the database at decision time.

    A secondary flag's own ``position_id`` (never the primary's rung, and
    never searched for membership in the secondary rule's own ``positions``
    -- ``flag.position_id`` is already a direct foreign key to the exact
    ``rule_position`` row the flag matched against) stands in for "that
    rule's own rung" since no ladder selection ever ran for it.

    A secondary flag whose own rule never resolved (``sec_rule is None`` --
    no ``rule_key`` at all, or that key isn't in this run's pinned playbook
    versions, mirroring the C6 check already applied to the primary flag
    before this ever runs) gets **no** provenance entry and so no
    decision_event of its own -- it is never a fallback to the flag's own
    ``rule_key`` string, which would otherwise manufacture an event with no
    real ``rule_id``/``playbook_version_id`` behind it.
    """
    primary_rule_key = rule.rule_key if rule is not None else None
    entries: list[dict] = [
        {
            "rule_key": primary_rule_key,
            "rule_id": str(rule.id) if rule is not None else None,
            "position_id": str(preferred_position.id) if preferred_position is not None else None,
            "playbook_version_id": (str(rule.playbook_version_id) if rule is not None else None),
        }
    ]
    seen = {primary_rule_key}
    for sec_flag, sec_rule in secondary_flags:
        if sec_rule is None:
            continue
        sec_rule_key = sec_rule.rule_key
        if sec_rule_key is None or sec_rule_key in seen:
            continue
        seen.add(sec_rule_key)
        entries.append(
            {
                "rule_key": sec_rule_key,
                "rule_id": str(sec_rule.id) if sec_rule is not None else None,
                "position_id": (
                    str(sec_flag.position_id) if sec_flag.position_id is not None else None
                ),
                "playbook_version_id": (
                    str(sec_rule.playbook_version_id) if sec_rule is not None else None
                ),
            }
        )
    return entries


async def persist_redline(
    session: AsyncSession,
    contract_id: uuid.UUID,
    counterparty_id: uuid.UUID | None,
    clause_type: str,
    flag: FlagDTO,
    redline_out: RedlineOut,
    render_result: RenderResult,
    stance_mode: str,
    preferred_language: str | None,
    review_run_id: uuid.UUID | None = None,
    analysis_run_id: uuid.UUID | None = None,
    rule: ResolvedRule | None = None,
    preferred_position: RulePositionResponse | None = None,
    matched_objection: RuleObjectionResponse | None = None,
    red_line: dict | None = None,
    contract_version_id: uuid.UUID | None = None,
    clause_key: uuid.UUID | None = None,
    input_hash: str | None = None,
    secondary_flags: list[tuple[FlagDTO, ResolvedRule | None]] | None = None,
    withheld_rungs: list[dict] | None = None,
    opening_position: RulePositionResponse | None = None,
    residual: dict | None = None,
) -> tuple[Redline, DecisionEvent]:
    """Assemble rationale, persist Redline + DecisionEvent, return both.

    Args:
        session: Active async DB session (caller manages transaction).
        contract_id: UUID of the contract being redlined.
        counterparty_id: UUID of the counterparty (for DecisionEvent), or
            None when the counterparty is not known (task 4.6 item 6 — this
            used to be papered over with a zero/nil UUID; the column is now
            nullable instead).
        clause_type: Clause type label (for DecisionEvent).
        flag: The FlagDTO that triggered this redline.
        redline_out: LLM output from T-047, with ``alternatives`` already
            reconciled against the offered fallback ladder by
            ``llm_call.generate_redline``.
        render_result: Tracked-changes render result from T-048.
        stance_mode: One of 'light', 'balanced', 'firm'.
        preferred_language: Playbook preferred (rung 0) language for this
            clause, or None.
        review_run_id: Optional review run UUID (no FK yet).
        analysis_run_id: The analysis_run this redline's flag was raised
            against (task 4.1's ``redline.analysis_run_id`` column; task 4.4
            wires it through so a redline is traceable to the exact run,
            not just the contract).
        rule: The resolved playbook rule this redline was generated from, or
            None if no rule matched (task 4.6 item 4: supplies
            ``rule_id``/``rule_key``/``playbook_version_id`` for the
            DecisionEvent).
        preferred_position: The rule's rung-0 ``RulePosition``, or None.
            Recorded as ``redline.position_id`` and
            ``decision_event.position_id`` (task 4.6 items 1 and 4) — this
            redline opens at the preferred rung, so that is the position
            being offered until a toggle moves it.
        matched_objection: The best-matching ``RuleObjection`` for this rule
            (``ladder.select_best_objection``), or None. When present, its
            ``response`` replaces the model's free-form
            ``counterparty_comment`` (task 4.6 item 2) and its id is
            recorded as ``redline.objection_id``.
        red_line: ``{"key": ..., "action": ...}`` when *flag* is a red-line
            flag (``app.services.redline.red_line_path``'s deterministic
            path), or None otherwise. Recorded verbatim as
            ``rationale["red_line"]`` (task 3.4 / C10) so a red-line
            redline's provenance survives even though it has no rule.
        contract_version_id: The analysis run's ``contract_version_id``
            (task 3.7's column; task 3.8 wires it through). Written to
            ``redline.contract_version_id`` directly now rather than
            left off entirely.
        clause_key: The flag's own ``clause_key`` (task 3.7's column;
            task 3.8). Written to ``redline.clause_key`` directly.
        input_hash: The per-clause input fingerprint (task 3.12 / P2-F,
            N12) ``generate_for_flags`` computed before making this
            redline's LLM call, or None for a redline with no such hash
            (the deterministic red-line path, or a carried-forward copy --
            neither goes through this parameter). Stored verbatim as
            ``rationale["input_hash"]`` so the next call for this same
            clause can compare against it and skip the LLM call entirely
            when nothing relevant changed.
        secondary_flags: Task 5.6 / P2-C + C5: every other flag this one
            redline also addresses -- the other eligible flags on *flag*'s
            clause that lost the primary pick, plus every `dependency`
            flag on it -- each paired with its own resolved rule (or
            ``None``). Folded into ``rationale["addressed_flag_ids"]``
            (every addressed flag id, primary first) and, when there is
            more than one distinct rule_key among them,
            ``rationale["addressed_rules"]`` (one provenance entry per
            distinct rule_key -- see ``_rule_provenance_entries``). One
            ``pending`` ``DecisionEvent`` is created per distinct rule_key,
            not one per call: a secondary flag whose own rule_key matches
            the primary's (or another secondary's, already seen) gets no
            extra event of its own.
        withheld_rungs: Task 5.7 / N9 -- ``ladder.withheld_rungs``'s own
            output (fallback rungs ``routing.offerable_positions`` kept
            but flagged with missing context keys, and that never made it
            into the offered ladder). Stored verbatim as
            ``rationale["withheld_rungs"]`` when non-empty; omitted
            entirely otherwise, matching the other optional rationale keys
            (``red_line``, ``input_hash``, ``related_moves``).
        opening_position: Task 6.1 follow-up / D4 -- the rung this redline
            was actually persisted as opening at (``generate.py``'s
            ``effective_opening``: ``LadderSelection.opening`` once
            ``_generate_render_and_open`` has actually swapped
            ``redline_out.replacement_text``/``alternatives`` to match it),
            or ``None``. ``None`` (the default -- every existing call site,
            the ungoverned red-line path, and any call predating this
            parameter) and a value that is value-identical to
            *preferred_position* (by ``id``) are BOTH treated as "no
            change": ``redline.position``/``position_offered`` stay the
            literal ``ladder.PREFERRED_POSITION``, and every other
            position-derived field below (``position_id``,
            ``rationale["active_rung"]``, ``related_moves``'s
            ``current_position_id``, the primary ``addressed_rules``/
            ``DecisionEvent`` provenance) keeps reading off
            *preferred_position*, byte-for-byte as before this parameter
            existed. Only when *opening_position* names a genuinely
            different position (by id) does this function read all of the
            above off *opening_position* instead -- including
            ``deterministic_explanation``, on the judgement call that a
            human reading ``rationale.explanation`` should be reading
            about the text they are actually shown, not always rung 0's.
            Secondary flags' own events (below) are never affected --
            they belong to other rules and never went through this flag's
            ladder selection at all.
        residual: Task 6.3 / N15, R7, D8 -- ``{rule_key: {zone, basis,
            checks}}``, one entry per addressed rule
            (``generate.py``'s ``residual.compute_residual``, one call per
            distinct rule_key among the primary flag and its secondary
            flags). Stored verbatim as ``rationale["residual"]`` when
            non-empty, omitted entirely otherwise -- same optional-key
            pattern as ``red_line``/``input_hash``/``withheld_rungs``. Read
            back at request time by ``GET /redlines/{contract_id}/projection``
            -- never recomputed by a later toggle/refine (out of this
            task's scope; see that route's own module docstring).

    Returns:
        A (Redline, DecisionEvent) tuple. The second element is the
        *primary* rule's own decision event -- callers that only need "the"
        event for this redline (every production call site does) keep
        working unchanged. Any further events, one per other addressed
        rule_key, are still created and flushed to the session; they are
        reachable afterwards via ``redline.rationale["addressed_rules"]``
        (frozen provenance) rather than through this return value, and
        ``operations.record_decision`` reads that same rationale to create
        its own matching events at decision time (task 5.6 / C5).
    """
    # 0. Task 6.1 follow-up / D4: which position is actually "active" for
    #    every field below. `opens_at_fallback` is False -- and
    #    `effective_position`/`position_label` are exactly
    #    `preferred_position`/`ladder.PREFERRED_POSITION`, this function's
    #    behaviour before this parameter existed -- whenever
    #    `opening_position` is None, or names the same position as
    #    *preferred_position* (by id; D4 gives Balanced/Firm and a
    #    no-offerable-green-rung Light redline `selection.opening ==
    #    selection.preferred`, so this is the common case). Compared by
    #    id, never pydantic `==`: several existing tests pass bare
    #    `SimpleNamespace` doubles for either argument. A `None`
    #    *preferred_position* with a real *opening_position* still counts
    #    as "differs" (there is nothing to be equal to).
    opens_at_fallback = opening_position is not None and (
        preferred_position is None
        or getattr(opening_position, "id", None) != getattr(preferred_position, "id", None)
    )
    effective_position = opening_position if opens_at_fallback else preferred_position
    position_label = (
        ladder.position_label(getattr(opening_position, "rung", None))
        if opens_at_fallback
        else ladder.PREFERRED_POSITION
    )

    # 1. The counterparty comment: the matching objection's response wins
    #    over whatever the model wrote (task 4.6 item 2).
    counterparty_comment = (
        matched_objection.response
        if matched_objection is not None
        else redline_out.counterparty_comment
    )

    # 1b. Task 5.7 / N7: when a playbook rule actually matched, the
    #     explanation is built deterministically from the position/rule
    #     rather than trusted from the model -- the free-form path (no
    #     rule matched) keeps whatever the model produced, exactly as
    #     before this task. Task 6.1 follow-up / D4: built from
    #     *effective_position*, not always *preferred_position* -- a human
    #     reading `rationale.explanation` should be reading about the text
    #     they are actually shown, which for a Light redline opening at a
    #     fallback rung is that rung's own text, not rung 0's.
    explanation = (
        ladder.deterministic_explanation(rule, effective_position)
        if rule is not None
        else redline_out.explanation
    )

    # 1c. Task 5.7 / N8: resolve every distinct approver_role_id already
    #     stamped (deterministically, by ladder.reconcile_alternatives) on
    #     the active position / alternatives to that role's own string
    #     key -- a DB lookup only persist.py (which has the session) can
    #     make. Mutates each alternative in place (same pattern
    #     generate.py already uses for `alternative.text`), so the
    #     resolved key reaches `alternatives_serialised` below. ``getattr``
    #     on *effective_position*: several existing tests (and any future
    #     duck-typed caller) pass a bare ``SimpleNamespace`` with only
    #     ``id``/``rung`` set -- absent must read as "no approver role",
    #     not raise.
    active_role_id = (
        getattr(effective_position, "approver_role_id", None)
        if effective_position is not None
        else None
    )
    role_ids = {
        a.approver_role_id for a in redline_out.alternatives if a.approver_role_id is not None
    }
    if active_role_id is not None:
        role_ids.add(active_role_id)
    role_keys = await _approver_role_keys(session, role_ids) if role_ids else {}
    for alternative in redline_out.alternatives:
        if alternative.approver_role_id is not None:
            alternative.approver_role_key = role_keys.get(alternative.approver_role_id)

    # 2. Assemble deterministic rationale dict (no LLM).
    rationale: dict = {
        "playbook_position": preferred_language,
        "flag_type": flag.flag_type,
        "flag_severity": flag.severity,
        "explanation": explanation,
        "stance_mode": stance_mode,
        "interference_detected": render_result.interference_detected,
    }
    if red_line is not None:
        rationale["red_line"] = red_line
    if input_hash is not None:
        rationale["input_hash"] = input_hash
    moves = related_moves(rule, effective_position.id if effective_position is not None else None)
    if moves:
        rationale["related_moves"] = moves
    if withheld_rungs:
        rationale["withheld_rungs"] = withheld_rungs
    if residual:
        rationale["residual"] = residual

    # Task 5.7 / N8: the currently active rung's own metadata (zone,
    # approver role key, give_get, summary, internal_note) -- same fields
    # as each alternative, read off the active position row (task 6.1
    # follow-up / D4: *effective_position*, not always rung 0 -- see step 0
    # above). A later toggle
    # moves the redline's own `position`/`position_id` columns, not this
    # frozen generation-time snapshot. `internal_note` here reaches only
    # this rationale dict / the user-facing RedlineDTO that reads it back
    # -- never the LLM prompt (llm_call.py never receives it) and never
    # `counterparty_comment` (assembled separately below, from the
    # objection's `response` or the model's own text, neither of which
    # touches internal_note).
    if effective_position is not None:
        rationale["active_rung"] = {
            "position_id": str(effective_position.id),
            "rung": getattr(effective_position, "rung", None),
            "zone": getattr(effective_position, "zone", None),
            "approver_role_key": role_keys.get(active_role_id),
            "give_get": getattr(effective_position, "give_get", None),
            "summary": getattr(effective_position, "summary", None),
            "internal_note": getattr(effective_position, "internal_note", None),
        }

    # Task 5.6 / P2-C + C5: the full list of flag ids this one redline is
    # meant to resolve (primary first, then every secondary flag), and --
    # only when there is more than the primary rule to account for -- the
    # frozen per-rule provenance `record_decision` reads back later.
    # Task 6.1 follow-up / D4: *effective_position*, not always
    # *preferred_position* -- the primary provenance entry's `position_id`
    # (and so the primary DecisionEvent's own `position_id` below) must
    # name the rung this redline actually opened at.
    secondary_flags = secondary_flags or []
    rationale["addressed_flag_ids"] = [str(flag.id)] + [str(f.id) for f, _ in secondary_flags]
    provenance_entries = _rule_provenance_entries(flag, rule, effective_position, secondary_flags)
    if len(provenance_entries) > 1:
        rationale["addressed_rules"] = provenance_entries

    # 3. Serialise tracked_changes (list of Change dataclasses → list of dicts).
    tracked_changes_serialised = [dataclasses.asdict(c) for c in render_result.tracked_changes]

    # 4. Serialise alternatives (list of AlternativeProposal pydantic models → list of dicts).
    alternatives_serialised = [a.model_dump(mode="json") for a in redline_out.alternatives]

    # 5. Create and flush a Redline row. Every redline opens at the
    #    preferred (rung 0) position -- unless *opening_position* names a
    #    real fallback rung (task 6.1 follow-up / D4), in which case it
    #    opens there instead (`position_label`/`effective_position`, step
    #    0 above); `toggle_fallback` steps it further down the ladder from
    #    wherever it actually opened.
    redline = Redline(
        contract_id=contract_id,
        clause_id=flag.clause_id,
        flag_id=flag.id,
        review_run_id=review_run_id,
        analysis_run_id=analysis_run_id,
        contract_version_id=contract_version_id,
        clause_key=clause_key,
        # Task 3.8 / plan §B4: the real column, replacing the stand-in
        # written into rationale["playbook_version_id"] by task 3.5 (no
        # reader of that rationale key was found, so it is dropped rather
        # than kept redundantly).
        playbook_version_id=rule.playbook_version_id if rule is not None else None,
        position_id=effective_position.id if effective_position is not None else None,
        objection_id=matched_objection.id if matched_objection is not None else None,
        stance_mode=stance_mode,
        position=position_label,
        replacement_text=redline_out.replacement_text,
        tracked_changes=tracked_changes_serialised,
        alternatives=alternatives_serialised,
        explanation=explanation,
        counterparty_comment=counterparty_comment,
        rationale=rationale,
        status="proposed",
    )
    redline = await redline_repo.create_redline(session, redline)

    # 6. Create and flush a DecisionEvent row with outcome="pending" per
    #    distinct addressed rule_key (task 4.6 item 4's rule_id/rule_key/
    #    position_id/playbook_version_id provenance; task 5.6 / C5 extends
    #    this to one event per rule_key rather than one event total).
    #    `provenance_entries[0]` is always the primary rule (possibly
    #    rule_key=None, the ungoverned/free-form case, exactly as before
    #    this task); any further entries are secondary flags' own rules.
    #    Task 6.1 follow-up / D4: the primary event's own `position_offered`
    #    is *position_label* (the opening rung, when D4 applies), not
    #    always the literal "preferred" -- the secondary events below are
    #    untouched, they belong to other rules this flag's ladder selection
    #    never reached.
    primary_entry = provenance_entries[0]
    event = DecisionEvent(
        contract_id=contract_id,
        counterparty_id=counterparty_id,
        clause_type=clause_type,
        position_offered=position_label,
        recommended_stance=stance_mode,
        outcome="pending",
        final_text=None,
        rule_id=uuid.UUID(primary_entry["rule_id"]) if primary_entry["rule_id"] else None,
        rule_key=primary_entry["rule_key"],
        position_id=(
            uuid.UUID(primary_entry["position_id"]) if primary_entry["position_id"] else None
        ),
        playbook_version_id=(
            uuid.UUID(primary_entry["playbook_version_id"])
            if primary_entry["playbook_version_id"]
            else None
        ),
    )
    event = await nms_repo.create_decision_event(session, event)

    for entry in provenance_entries[1:]:
        secondary_event = DecisionEvent(
            contract_id=contract_id,
            counterparty_id=counterparty_id,
            clause_type=clause_type,
            position_offered=ladder.PREFERRED_POSITION,
            recommended_stance=stance_mode,
            outcome="pending",
            final_text=None,
            rule_id=uuid.UUID(entry["rule_id"]) if entry["rule_id"] else None,
            rule_key=entry["rule_key"],
            position_id=uuid.UUID(entry["position_id"]) if entry["position_id"] else None,
            playbook_version_id=(
                uuid.UUID(entry["playbook_version_id"]) if entry["playbook_version_id"] else None
            ),
        )
        await nms_repo.create_decision_event(session, secondary_event)

    # 7. Return the Redline and the primary rule's own event -- see the
    #    docstring above for how a caller reaches any further events.
    return redline, event
