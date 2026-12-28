"""Tests for export module 3b: the approval gate.

Follows `tests/unit/test_operations.py`'s own mocking style: a bare
``AsyncMock`` session with `.get` wired to a small id->object map, and
`unittest.mock.patch.object` on the specific repo functions a given test
path touches. `playbook_repo.get_rule_position`/`get_rule_with_children`
are ALWAYS mocked by id here (never a single constant return value) --
`flag.position_id` and `redline.position_id` must resolve to genuinely
different rungs in these tests, since the gate itself must read the
SECOND one for an accepted redline's primary flag, never the first (see
`gate.py`'s own module docstring for why that distinction is the whole
point of this module).
"""

from __future__ import annotations

import re
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest

import app.services.export.gate as gate_module
from app.services.export.gate import run_export_gate


def _obj(**kwargs):
    class _O:
        pass

    o = _O()
    for k, v in kwargs.items():
        setattr(o, k, v)
    return o


def _session(get_map: dict) -> AsyncMock:
    session = AsyncMock()

    async def _get(_model, id_):
        return get_map.get(id_)

    session.get = AsyncMock(side_effect=_get)
    return session


def _position_lookup(by_id: dict) -> AsyncMock:
    async def _get(_session, pid):
        return by_id.get(pid)

    return AsyncMock(side_effect=_get)


def _rule_lookup(by_rule_id: dict) -> AsyncMock:
    async def _get(_session, rule_id):
        return by_rule_id.get(rule_id)

    return AsyncMock(side_effect=_get)


def _flag(
    *,
    rule_key: str | None = "liability_cap",
    zone: str = "yellow",
    position_id=None,
    red_line_id=None,
    clause_key=None,
    detail: dict | None = None,
) -> object:
    return _obj(
        id=uuid.uuid4(),
        rule_key=rule_key,
        zone=zone,
        position_id=position_id,
        red_line_id=red_line_id,
        matched_rule_id=None,
        clause_key=clause_key or uuid.uuid4(),
        detail=detail if detail is not None else {},
    )


def _redline(
    *,
    status: str,
    flag_id,
    clause_id=None,
    clause_key=None,
    position_id=None,
    replacement_text: str = "final text",
    rationale: dict | None = None,
) -> object:
    return _obj(
        id=uuid.uuid4(),
        status=status,
        flag_id=flag_id,
        clause_id=clause_id,
        clause_key=clause_key,
        position_id=position_id,
        replacement_text=replacement_text,
        rationale=rationale or {},
    )


def _clause(*, text: str = "original clause text") -> object:
    return _obj(id=uuid.uuid4(), text=text, section_number="1.2", title="Liability")


def _exception(
    *,
    dedup_key: str,
    status: str = "approved",
    agreed_text: str | None = None,
    suspended_at=None,
    created_at=None,
) -> object:
    return _obj(
        dedup_key=dedup_key,
        status=status,
        agreed_text=agreed_text,
        suspended_at=suspended_at,
        created_at=created_at or datetime.now(UTC),
    )


def _dedup_for_rule(rule_key: str, clause_key) -> str:
    return gate_module.resolver.dedup_key(
        exception_id=uuid.uuid4(),
        rule_key=rule_key,
        red_line_id=None,
        flag_id=None,
        clause_key=clause_key,
    )


def _dedup_for_flag(flag: object) -> str:
    return gate_module.resolver.dedup_key(
        exception_id=uuid.uuid4(),
        rule_key=flag.rule_key,
        red_line_id=flag.red_line_id,
        flag_id=flag.id,
        clause_key=flag.clause_key,
    )


def _dedup_for_accepted_primary(flag: object, redline: object, *, rule_key: str) -> str:
    """The ACTUAL dedup key `gate.py`'s position-having accepted-primary
    path computes (`_accepted_primary_need`) -- `redline.clause_key`/
    `redline.flag_id`, never `flag.clause_key`/`flag.id` (that distinction
    is the whole point of several tests below; see `gate.py`'s own
    `_accepted_primary_need` docstring comment for why)."""
    return gate_module.resolver.dedup_key(
        exception_id=uuid.uuid4(),
        rule_key=(flag.rule_key or rule_key),
        red_line_id=flag.red_line_id,
        flag_id=redline.flag_id,
        clause_key=redline.clause_key,
    )


async def _run(session, winners, exceptions, *, contract_version_id):
    with patch.object(
        gate_module.exception_repo,
        "list_exceptions_for_contract",
        new=AsyncMock(return_value=exceptions),
    ):
        return await run_export_gate(
            session,
            uuid.uuid4(),
            contract_version_id,
            winners,
            proposed_count=0,
        )


@contextmanager
def _patched_rule_lookups(position_by_id: dict, rule_by_rule_id: dict):
    """Resolves `playbook_repo.get_rule_position` by the SPECIFIC position
    id passed in (never a single stubbed return value), and `get_rule_
    with_children` by the position's own `rule_id` -- so a test can give
    `flag.position_id` and `redline.position_id` two different rungs on
    two different (or the same) rules and know exactly which one the gate
    actually read."""
    with (
        patch.object(
            gate_module.playbook_repo, "get_rule_position", new=_position_lookup(position_by_id)
        ),
        patch.object(
            gate_module.playbook_repo,
            "get_rule_with_children",
            new=_rule_lookup(rule_by_rule_id),
        ),
    ):
        yield


# ---------------------------------------------------------------------------
# The critical distinction: `redline.position_id`, never `flag.position_id`.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_yellow_flag_accepted_at_green_rung_with_withdrawn_row_passes():
    """The main happy path: a yellow flag's redline gets ACCEPTED at a
    different, green rung. `record_decision` would have withdrawn the
    gate's provisional row for the flag's own (yellow) position -- the
    export gate must read the ACCEPTED rung's zone, not the flag's own."""
    clause = _clause()
    flag_position_id = uuid.uuid4()
    redline_position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    flag = _flag(zone="yellow", position_id=flag_position_id)
    redline = _redline(
        status="accepted", flag_id=flag.id, clause_id=clause.id, position_id=redline_position_id
    )
    session = _session({flag.id: flag, clause.id: clause})

    flag_position = _obj(zone="yellow", rule_id=rule_id)
    redline_position = _obj(zone="green", rule_id=rule_id)
    rule = _obj(rule_key="liability_cap")
    withdrawn_row = _exception(dedup_key=_dedup_for_flag(flag), status="withdrawn")

    with _patched_rule_lookups(
        {flag_position_id: flag_position, redline_position_id: redline_position},
        {rule_id: rule},
    ):
        result = await _run(session, [redline], [withdrawn_row], contract_version_id=uuid.uuid4())

    assert result.blockers == []


@pytest.mark.asyncio
async def test_green_flag_accepted_at_yellow_rung_with_no_row_blocks():
    """The inverse: a GREEN flag toggled/jumped to a yellow rung at accept
    time. Reading `flag.position_id` (green) would wrongly pass this."""
    clause = _clause()
    flag_position_id = uuid.uuid4()
    redline_position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    flag = _flag(zone="green", position_id=flag_position_id)
    redline = _redline(
        status="accepted", flag_id=flag.id, clause_id=clause.id, position_id=redline_position_id
    )
    session = _session({flag.id: flag, clause.id: clause})

    flag_position = _obj(zone="green", rule_id=rule_id)
    redline_position = _obj(zone="yellow", rule_id=rule_id)
    rule = _obj(rule_key="liability_cap")

    with _patched_rule_lookups(
        {flag_position_id: flag_position, redline_position_id: redline_position},
        {rule_id: rule},
    ):
        result = await _run(session, [redline], [], contract_version_id=uuid.uuid4())

    assert len(result.blockers) == 1


@pytest.mark.asyncio
async def test_yellow_accept_with_approved_unexpired_matching_row_allowed():
    clause = _clause()
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    flag = _flag(zone="yellow", position_id=uuid.uuid4())
    redline = _redline(
        status="accepted",
        flag_id=flag.id,
        clause_id=clause.id,
        position_id=position_id,
        replacement_text="final text",
    )
    session = _session({flag.id: flag, clause.id: clause})
    position = _obj(zone="yellow", rule_id=rule_id)
    rule = _obj(rule_key="liability_cap")
    approved_row = _exception(
        dedup_key=_dedup_for_accepted_primary(flag, redline, rule_key="liability_cap"),
        status="approved",
        agreed_text=None,
    )

    with _patched_rule_lookups({position_id: position}, {rule_id: rule}):
        result = await _run(session, [redline], [approved_row], contract_version_id=uuid.uuid4())

    assert result.blockers == []


@pytest.mark.asyncio
async def test_yellow_accept_with_no_row_at_all_blocks():
    clause = _clause()
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    flag = _flag(zone="yellow", position_id=uuid.uuid4())
    redline = _redline(
        status="accepted", flag_id=flag.id, clause_id=clause.id, position_id=position_id
    )
    session = _session({flag.id: flag, clause.id: clause})
    position = _obj(zone="yellow", rule_id=rule_id)
    rule = _obj(rule_key="liability_cap")

    with _patched_rule_lookups({position_id: position}, {rule_id: rule}):
        result = await _run(session, [redline], [], contract_version_id=uuid.uuid4())

    assert len(result.blockers) == 1


@pytest.mark.asyncio
async def test_yellow_accept_with_rejected_row_blocks():
    clause = _clause()
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    flag = _flag(zone="yellow", position_id=uuid.uuid4())
    redline = _redline(
        status="accepted", flag_id=flag.id, clause_id=clause.id, position_id=position_id
    )
    session = _session({flag.id: flag, clause.id: clause})
    position = _obj(zone="yellow", rule_id=rule_id)
    rule = _obj(rule_key="liability_cap")
    rejected_row = _exception(
        dedup_key=_dedup_for_accepted_primary(flag, redline, rule_key="liability_cap"),
        status="rejected",
    )

    with _patched_rule_lookups({position_id: position}, {rule_id: rule}):
        result = await _run(session, [redline], [rejected_row], contract_version_id=uuid.uuid4())

    assert len(result.blockers) == 1


@pytest.mark.asyncio
async def test_suspended_requested_row_does_not_block():
    clause = _clause()
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    flag = _flag(zone="yellow", position_id=uuid.uuid4())
    redline = _redline(
        status="accepted", flag_id=flag.id, clause_id=clause.id, position_id=position_id
    )
    session = _session({flag.id: flag, clause.id: clause})
    position = _obj(zone="yellow", rule_id=rule_id)
    rule = _obj(rule_key="liability_cap")
    suspended_row = _exception(
        dedup_key=_dedup_for_accepted_primary(flag, redline, rule_key="liability_cap"),
        status="requested",
        suspended_at=datetime.now(UTC),
    )

    with _patched_rule_lookups({position_id: position}, {rule_id: rule}):
        result = await _run(session, [redline], [suspended_row], contract_version_id=uuid.uuid4())

    assert result.blockers == []


@pytest.mark.asyncio
async def test_expired_approved_row_blocks():
    """`exception_repo.list_exceptions_for_contract` materializes expiry
    before this module ever sees the rows -- an already-flipped `expired`
    row is what the gate itself must treat as not-covering."""
    clause = _clause()
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    flag = _flag(zone="yellow", position_id=uuid.uuid4())
    redline = _redline(
        status="accepted", flag_id=flag.id, clause_id=clause.id, position_id=position_id
    )
    session = _session({flag.id: flag, clause.id: clause})
    position = _obj(zone="yellow", rule_id=rule_id)
    rule = _obj(rule_key="liability_cap")
    expired_row = _exception(
        dedup_key=_dedup_for_accepted_primary(flag, redline, rule_key="liability_cap"),
        status="expired",
    )

    with _patched_rule_lookups({position_id: position}, {rule_id: rule}):
        result = await _run(session, [redline], [expired_row], contract_version_id=uuid.uuid4())

    assert len(result.blockers) == 1


@pytest.mark.asyncio
async def test_agreed_text_mismatch_blocks_accepted():
    clause = _clause()
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    flag = _flag(zone="yellow", position_id=uuid.uuid4())
    redline = _redline(
        status="accepted",
        flag_id=flag.id,
        clause_id=clause.id,
        position_id=position_id,
        replacement_text="the actual exported text",
    )
    session = _session({flag.id: flag, clause.id: clause})
    position = _obj(zone="yellow", rule_id=rule_id)
    rule = _obj(rule_key="liability_cap")
    mismatched_row = _exception(
        dedup_key=_dedup_for_accepted_primary(flag, redline, rule_key="liability_cap"),
        status="approved",
        agreed_text="some other text entirely",
    )

    with _patched_rule_lookups({position_id: position}, {rule_id: rule}):
        result = await _run(session, [redline], [mismatched_row], contract_version_id=uuid.uuid4())

    assert len(result.blockers) == 1


@pytest.mark.asyncio
async def test_accepted_primary_row_lookup_uses_redline_clause_key_not_flag_clause_key():
    """When `flag.clause_key` and `redline.clause_key` genuinely differ
    (a re-ingest/re-match can do this), the row `_create_exception_for_
    acceptance` itself would have opened/updated is keyed on `redline.
    clause_key` -- a row built on the FLAG's own clause_key must be
    invisible to this lookup, and the correctly-keyed row must be found."""
    clause = _clause()
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    flag_clause_key = uuid.uuid4()
    redline_clause_key = uuid.uuid4()
    assert flag_clause_key != redline_clause_key
    flag = _flag(zone="yellow", position_id=uuid.uuid4(), clause_key=flag_clause_key)
    redline = _redline(
        status="accepted",
        flag_id=flag.id,
        clause_id=clause.id,
        clause_key=redline_clause_key,
        position_id=position_id,
    )
    session = _session({flag.id: flag, clause.id: clause})
    position = _obj(zone="yellow", rule_id=rule_id)
    rule = _obj(rule_key="liability_cap")

    wrong_key_row = _exception(dedup_key=_dedup_for_flag(flag), status="approved")
    right_key_row = _exception(
        dedup_key=_dedup_for_accepted_primary(flag, redline, rule_key="liability_cap"),
        status="approved",
        agreed_text=None,
    )

    with _patched_rule_lookups({position_id: position}, {rule_id: rule}):
        blocked = await _run(session, [redline], [wrong_key_row], contract_version_id=uuid.uuid4())
        allowed = await _run(session, [redline], [right_key_row], contract_version_id=uuid.uuid4())

    assert len(blocked.blockers) == 1
    assert allowed.blockers == []


@pytest.mark.asyncio
async def test_edit_pushes_green_secondary_to_yellow_and_blocks_via_residual_fallback():
    """A secondary flag that was GREEN at review time (never independently
    checked by `_accepted_secondary_need`'s own zone test) can still be
    pushed to yellow/red by the edit itself -- `operations._rescan_
    secondary_rules_for_modified` records that in `rationale["residual"]
    [rule_key]`, and the gate must catch it there even though the flag's
    own (stale) `zone` reads green."""
    clause = _clause()
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    flag = _flag(zone="green", position_id=uuid.uuid4(), rule_key="primary_rule")
    sec_flag = _flag(zone="green", rule_key="secondary_rule")
    redline = _redline(
        status="accepted",
        flag_id=flag.id,
        clause_id=clause.id,
        position_id=position_id,
        rationale={
            "edit_history": [{"note": "edited"}],
            "addressed_flag_ids": [str(flag.id), str(sec_flag.id)],
            "residual": {
                "primary_rule": {"zone": "green", "basis": "full"},
                "secondary_rule": {"zone": "yellow", "basis": "full"},
            },
        },
    )
    session = _session({flag.id: flag, sec_flag.id: sec_flag, clause.id: clause})
    position = _obj(zone="green", rule_id=rule_id)
    rule = _obj(rule_key="primary_rule")

    with _patched_rule_lookups({position_id: position}, {rule_id: rule}):
        result = await _run(session, [redline], [], contract_version_id=uuid.uuid4())

    assert len(result.blockers) == 1


@pytest.mark.asyncio
async def test_green_rung_with_partial_basis_residual_passes():
    """A plain, unedited accept at a green rung whose own stored residual
    entry reads `zone="green"`/`basis="partial"` (a semantic red line that
    was never positively re-verified) must NOT retroactively block -- a
    semantic red line is an `operations.py` quality signal
    (`acknowledge_warnings`), not an export-time approval requirement."""
    clause = _clause()
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    flag = _flag(zone="green", position_id=uuid.uuid4())
    redline = _redline(
        status="accepted",
        flag_id=flag.id,
        clause_id=clause.id,
        position_id=position_id,
        rationale={"residual": {"liability_cap": {"zone": "green", "basis": "partial"}}},
    )
    session = _session({flag.id: flag, clause.id: clause})
    position = _obj(zone="green", rule_id=rule_id)
    rule = _obj(rule_key="liability_cap")

    with _patched_rule_lookups({position_id: position}, {rule_id: rule}):
        result = await _run(session, [redline], [], contract_version_id=uuid.uuid4())

    assert result.blockers == []


# ---------------------------------------------------------------------------
# Secondary flags.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_green_secondary_flag_with_no_row_passes():
    clause = _clause()
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    flag = _flag(zone="green", position_id=uuid.uuid4())
    sec_flag = _flag(zone="green")
    redline = _redline(
        status="accepted",
        flag_id=flag.id,
        clause_id=clause.id,
        position_id=position_id,
        rationale={"addressed_flag_ids": [str(flag.id), str(sec_flag.id)]},
    )
    session = _session({flag.id: flag, sec_flag.id: sec_flag, clause.id: clause})
    position = _obj(zone="green", rule_id=rule_id)
    rule = _obj(rule_key="liability_cap")

    with _patched_rule_lookups({position_id: position}, {rule_id: rule}):
        result = await _run(session, [redline], [], contract_version_id=uuid.uuid4())

    assert result.blockers == []


@pytest.mark.asyncio
async def test_secondary_sharing_primary_rule_key_is_skipped_not_double_checked():
    clause = _clause()
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    flag = _flag(zone="green", position_id=uuid.uuid4(), rule_key="shared_rule")
    sec_flag = _flag(zone="red", rule_key="shared_rule")
    redline = _redline(
        status="accepted",
        flag_id=flag.id,
        clause_id=clause.id,
        position_id=position_id,
        rationale={"addressed_flag_ids": [str(flag.id), str(sec_flag.id)]},
    )
    session = _session({flag.id: flag, sec_flag.id: sec_flag, clause.id: clause})
    position = _obj(zone="green", rule_id=rule_id)
    rule = _obj(rule_key="shared_rule")

    with _patched_rule_lookups({position_id: position}, {rule_id: rule}):
        result = await _run(session, [redline], [], contract_version_id=uuid.uuid4())

    # The secondary shares the primary's own (accepted-at-green) rule_key,
    # so it is skipped outright -- never independently checked (and never
    # blocked purely on its own stale `zone="red"`).
    assert result.blockers == []


@pytest.mark.asyncio
async def test_red_secondary_with_basis_partial_residual_blocks():
    """`residual_clearance` (never bare `zone == "green"`) must gate a
    secondary flag too -- a `basis="partial"` residual is never a positive
    clearance even when its own zone happens to read "green"."""
    clause = _clause()
    position_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    sec_rule_id = uuid.uuid4()
    sec_position_id = uuid.uuid4()
    flag = _flag(zone="green", position_id=uuid.uuid4())
    sec_flag = _flag(zone="red", rule_key="other_rule", red_line_id=None)
    sec_flag.matched_rule_id = sec_rule_id
    sec_flag.position_id = sec_position_id
    redline = _redline(
        status="accepted",
        flag_id=flag.id,
        clause_id=clause.id,
        position_id=position_id,
        rationale={"addressed_flag_ids": [str(flag.id), str(sec_flag.id)]},
    )
    session = _session({flag.id: flag, sec_flag.id: sec_flag, clause.id: clause})
    position = _obj(zone="green", rule_id=rule_id)
    rule = _obj(rule_key="liability_cap")
    sec_rule = _obj(rule_key="other_rule", red_lines=[], parameters=[])
    sec_position = _obj(zone="green", rule_id=sec_rule_id)

    with (
        _patched_rule_lookups(
            {position_id: position, sec_position_id: sec_position},
            {rule_id: rule, sec_rule_id: sec_rule},
        ),
        patch.object(
            gate_module.zone_clearance,
            "residual_clearance",
            return_value=(False, "red"),
        ),
    ):
        result = await _run(session, [redline], [], contract_version_id=uuid.uuid4())

    assert len(result.blockers) == 1


# ---------------------------------------------------------------------------
# Rejected redlines (gate on the flag's own zone against the ORIGINAL
# clause text, never `redline.position_id`/`replacement_text`).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rejected_redline_on_still_red_flag_blocks():
    clause = _clause(text="original risky text")
    flag = _flag(zone="red", position_id=None, red_line_id=None)
    redline = _redline(
        status="rejected",
        flag_id=flag.id,
        clause_id=clause.id,
        replacement_text="the fix nobody accepted",
    )
    session = _session({flag.id: flag, clause.id: clause})

    result = await _run(session, [redline], [], contract_version_id=uuid.uuid4())

    assert len(result.blockers) == 1


@pytest.mark.asyncio
async def test_rejected_redline_with_green_proposed_rung_and_yellow_flag_blocks():
    """A rejected redline's own proposed rung is almost always green (it
    was a FIX) -- `redline.position_id` must never be consulted."""
    clause = _clause()
    redline_position_id = uuid.uuid4()
    flag = _flag(zone="yellow", position_id=None, red_line_id=None)
    redline = _redline(
        status="rejected",
        flag_id=flag.id,
        clause_id=clause.id,
        position_id=redline_position_id,
        replacement_text="a perfectly green fix nobody accepted",
    )
    session = _session({flag.id: flag, clause.id: clause})
    # Even if a lookup on `redline.position_id` somehow happened (it must
    # not), it would resolve to a green rung -- proving the "blocks"
    # outcome below comes from the flag's own zone, not from this.
    green_position = _obj(zone="green", rule_id=uuid.uuid4())

    with _patched_rule_lookups({redline_position_id: green_position}, {}):
        result = await _run(session, [redline], [], contract_version_id=uuid.uuid4())

    assert len(result.blockers) == 1


@pytest.mark.asyncio
async def test_rejected_redline_whose_flag_independently_verifies_clear_does_not_block():
    clause = _clause(text="clean original text")
    flag = _flag(zone="red", position_id=None, red_line_id=uuid.uuid4())
    redline = _redline(status="rejected", flag_id=flag.id, clause_id=clause.id)
    session = _session({flag.id: flag, clause.id: clause})

    with (
        patch.object(
            gate_module.playbook_repo, "get_red_line", new=AsyncMock(return_value=object())
        ),
        patch.object(gate_module.zone_clearance, "red_line_clearance", return_value=True),
    ):
        result = await _run(session, [redline], [], contract_version_id=uuid.uuid4())

    assert result.blockers == []


@pytest.mark.asyncio
async def test_rejected_green_flag_with_red_line_never_blocks():
    """The fix for the "returns not clear without checking zone" bug: a
    green/None-zone flag with a semantic (never-cleared) red line must
    not block a rejected redline -- nothing in the system would ever have
    opened a row for a green flag in the first place."""
    clause = _clause(text="text with a red line phrase in it")
    flag = _flag(zone="green", position_id=None, red_line_id=uuid.uuid4())
    redline = _redline(status="rejected", flag_id=flag.id, clause_id=clause.id)
    session = _session({flag.id: flag, clause.id: clause})

    with patch.object(gate_module.zone_clearance, "red_line_clearance", return_value=False):
        result = await _run(session, [redline], [], contract_version_id=uuid.uuid4())

    assert result.blockers == []


@pytest.mark.asyncio
async def test_agreed_text_mismatch_blocks_rejected():
    clause = _clause(text="the original text")
    flag = _flag(zone="red", position_id=None, red_line_id=None)
    redline = _redline(status="rejected", flag_id=flag.id, clause_id=clause.id)
    session = _session({flag.id: flag, clause.id: clause})
    mismatched_row = _exception(
        dedup_key=_dedup_for_flag(flag), status="approved", agreed_text="not the original text"
    )

    result = await _run(session, [redline], [mismatched_row], contract_version_id=uuid.uuid4())

    assert len(result.blockers) == 1


@pytest.mark.asyncio
async def test_green_zone_flag_with_no_redline_is_never_blocked():
    """A `green`/`None`-zone flag never got a row from the review gate in
    the first place -- the export gate must not invent a block for it."""
    clause = _clause()
    flag = _flag(zone="green", position_id=None, red_line_id=None)
    redline = _redline(status="accepted", flag_id=flag.id, clause_id=clause.id)
    session = _session({flag.id: flag, clause.id: clause})

    result = await _run(session, [redline], [], contract_version_id=uuid.uuid4())

    assert result.blockers == []


@pytest.mark.asyncio
async def test_pre_approved_flag_exempts_missing_row_when_position_less():
    clause = _clause()
    flag = _flag(zone="red", position_id=None, red_line_id=None, detail={"pre_approved": True})
    redline = _redline(status="accepted", flag_id=flag.id, clause_id=clause.id)
    session = _session({flag.id: flag, clause.id: clause})

    result = await _run(session, [redline], [], contract_version_id=uuid.uuid4())

    assert result.blockers == []


@pytest.mark.asyncio
async def test_blocker_never_leaks_internal_fields():
    """The `Blocker` the 409 body carries must never contain the flag's
    `rule_key`, its `zone`, an approver identity, or rationale text --
    `gate.py`'s own module docstring makes this an explicit requirement
    (`Blocker`'s docstring: "never rule_key, zone, approver identity, or
    rationale text"). Uses real sentinel values carried on a real Flag/
    Redline through the actual (non-mocked) `run_export_gate` /
    `_label_for_clause` path -- not a synthetic Blocker construction --
    so this proves the real code never plumbs them through, not just that
    the dataclass has no field for them."""
    sentinel_rule_key = "SENTINEL_RULE_KEY_internal_only_ZZZQQQ"
    sentinel_zone = "red"  # can't sentinel-ize a zone value itself; checked by word boundary below
    sentinel_approver_note = "SENTINEL_APPROVER_NOTE_internal_only_ZZZQQQ"

    clause = _clause(text="original clause text")
    flag = _flag(
        rule_key=sentinel_rule_key,
        zone=sentinel_zone,
        position_id=None,
        red_line_id=None,
        detail={"internal_note": sentinel_approver_note},
    )
    redline = _redline(status="rejected", flag_id=flag.id, clause_id=clause.id)
    session = _session({flag.id: flag, clause.id: clause})

    result = await _run(session, [redline], [], contract_version_id=uuid.uuid4())

    assert len(result.blockers) == 1
    blocker = result.blockers[0]
    body = f"{blocker.clause_label} {blocker.reason}"
    assert sentinel_rule_key not in body
    assert sentinel_approver_note not in body
    # Word-boundary check for the zone value: "red" must not appear as a
    # standalone word (it legitimately appears inside unrelated words like
    # "required").
    assert not re.search(r"\bred\b", body)
    assert not re.search(r"\byellow\b", body)


@pytest.mark.asyncio
async def test_appendix_bound_redline_still_blocks():
    """This module is called on `load_result.winners` BEFORE
    `selection.place_candidates` ever runs (`service.export_contract_
    version`'s own call order) -- it has no notion of "placed" vs
    "appendixed" at all, and must still block a redline whose clause
    can never be resolved (exactly `selection.py`'s own `unresolved=True`
    case, the shape that always lands in the appendix) when its flag's
    deviation is still open. `clause_id`/`clause_key` both `None` here so
    `_resolve_clause` returns `None` without even touching `session.
    execute` -- the same "orphaned redline, no clause at all" shape
    `selection.load_candidates` sends straight to the appendix."""
    flag = _flag(zone="red", position_id=None, red_line_id=None)
    redline = _redline(status="accepted", flag_id=flag.id, clause_id=None, clause_key=None)
    session = _session({flag.id: flag})

    result = await _run(session, [redline], [], contract_version_id=uuid.uuid4())

    assert len(result.blockers) == 1
