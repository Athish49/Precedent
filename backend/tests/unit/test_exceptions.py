"""Tests for exception reuse (opt-in) — task 6.4 / N16, matching revised by
task 8.9 / U11 (rung, not position_id)."""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy.dialects import postgresql

from app.services.contract_analysis.exceptions import (
    apply_exception_reuse,
    exceptions_fingerprint,
    find_approved_exceptions,
    rungs_for_position_ids,
)
from app.services.contract_analysis.models import AnalysisFlag


class _FakeScalars:
    def __init__(self, items: list) -> None:
        self._items = items

    def __iter__(self):
        return iter(self._items)


class _FakeResult:
    def __init__(self, items: list) -> None:
        self._items = items

    def scalars(self) -> _FakeScalars:
        return _FakeScalars(self._items)

    def __iter__(self):
        return iter(self._items)


class _FakeSession:
    def __init__(self, items: list) -> None:
        self._items = items
        self.executed: list = []

    async def execute(self, stmt):
        self.executed.append(stmt)
        return _FakeResult(self._items)


def _exc(
    rule_key: str = "limitation_of_liability.cap_amount",
    position_id: uuid.UUID | None = None,
    rung: int | None = None,
    parameter_values: dict | None = None,
    status: str = "approved",
    expires_at: date | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        rule_key=rule_key,
        position_id=position_id,
        rung=rung,
        parameter_values=parameter_values or {},
        status=status,
        expires_at=expires_at,
    )


def _flag(
    rule_key: str = "limitation_of_liability.cap_amount",
    zone: str = "yellow",
    position_id: uuid.UUID | None = None,
    parameter_values: dict | None = None,
) -> AnalysisFlag:
    return AnalysisFlag(
        contract_id=uuid.uuid4(),
        flag_type="deviation",
        severity="medium",
        source="llm",
        clause_type="limitation_of_liability",
        rule_key=rule_key,
        zone=zone,
        position_id=position_id,
        parameter_values=parameter_values,
        detail={},
    )


# ---------------------------------------------------------------------------
# find_approved_exceptions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_find_approved_exceptions_none_when_no_counterparty() -> None:
    session = _FakeSession([_exc()])
    result = await find_approved_exceptions(session, None, {"a.b"})
    assert result == {}
    assert session.executed == []


@pytest.mark.asyncio
async def test_find_approved_exceptions_none_when_no_rule_keys() -> None:
    session = _FakeSession([_exc()])
    result = await find_approved_exceptions(session, uuid.uuid4(), set())
    assert result == {}
    assert session.executed == []


@pytest.mark.asyncio
async def test_find_approved_exceptions_groups_by_rule_key() -> None:
    e1 = _exc(rule_key="a.b")
    e2 = _exc(rule_key="a.b")
    e3 = _exc(rule_key="c.d")
    session = _FakeSession([e1, e2, e3])
    result = await find_approved_exceptions(session, uuid.uuid4(), {"a.b", "c.d"})
    assert result == {"a.b": [e1, e2], "c.d": [e3]}
    assert len(session.executed) == 1


@pytest.mark.asyncio
async def test_find_approved_exceptions_query_filters_status_and_expiry() -> None:
    session = _FakeSession([])
    await find_approved_exceptions(session, uuid.uuid4(), {"a.b"})
    compiled = str(session.executed[0].compile(compile_kwargs={"literal_binds": True}))
    assert "'approved'" in compiled
    assert "expires_at" in compiled


@pytest.mark.asyncio
async def test_find_approved_exceptions_query_filters_suspended() -> None:
    """Task 8.9 / U11: defensive filter -- an approved row ever marked
    suspended must not be handed back for reuse, even though nothing in
    the codebase sets that today. See find_approved_exceptions's own
    docstring."""
    session = _FakeSession([])
    await find_approved_exceptions(session, uuid.uuid4(), {"a.b"})
    compiled = str(session.executed[0].compile(compile_kwargs={"literal_binds": True}))
    assert "suspended_at IS NULL" in compiled


@pytest.mark.asyncio
async def test_find_approved_exceptions_excludes_edited_text_exceptions() -> None:
    """Gap fix found investigating the "modified" outcome feature
    (advisor-reviewed): an exception whose originating redline carries an
    edit (rationale["edit_history"]) must never be handed back for reuse
    -- apply_exception_reuse matches on rung/parameter_values alone, which
    an edit never re-derives, so reusing it could pre-approve ordinary
    canonical rung-N language nobody with authority actually looked at.
    Checked via the compiled SQL (a NOT EXISTS against redline, matched on
    clause_key OR flag_id, requiring the edit_history key) since the fake
    session here never executes real SQL."""
    session = _FakeSession([])
    await find_approved_exceptions(session, uuid.uuid4(), {"a.b"})
    compiled = str(
        session.executed[0].compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "NOT (EXISTS" in compiled or "NOT EXISTS" in compiled
    # `playbook_exception.clause_key`/`.flag_id` are also plain SELECT
    # columns on this statement, so asserting the bare column names alone
    # would pass even without the NOT EXISTS subquery -- these assert the
    # actual join predicates inside it, against `redline`'s own columns.
    # Schema-agnostic (no hard-coded "precedent." prefix): db_schema is
    # configurable (``app/core/config.py``), so the qualified table names
    # vary by environment.
    assert "redline.rationale ? 'edit_history'" in compiled
    assert "redline.clause_key = " in compiled and "playbook_exception.clause_key" in compiled
    assert "redline.flag_id = " in compiled and "playbook_exception.flag_id" in compiled
    assert "redline.status = 'accepted'" in compiled


# ---------------------------------------------------------------------------
# exceptions_fingerprint
# ---------------------------------------------------------------------------


def test_exceptions_fingerprint_empty_is_empty_string() -> None:
    assert exceptions_fingerprint({}) == ""


def test_exceptions_fingerprint_stable_under_dict_and_list_ordering() -> None:
    e1 = _exc(rule_key="a.b", rung=1, parameter_values={"x": 1})
    e2 = _exc(rule_key="c.d", rung=2, parameter_values={"y": 2})
    # Reusing the same exception objects, just inserted (and listed) in the
    # opposite order, must produce the identical fingerprint.
    fp_1 = exceptions_fingerprint({"a.b": [e1], "c.d": [e2]})
    fp_2 = exceptions_fingerprint({"c.d": [e2], "a.b": [e1]})
    assert fp_1 == fp_2 != ""


def test_exceptions_fingerprint_changes_with_added_or_removed_exception() -> None:
    e1 = _exc(rule_key="a.b", rung=1, parameter_values={"x": 1})
    e2 = _exc(rule_key="a.b", rung=2, parameter_values={"x": 2})
    base = exceptions_fingerprint({"a.b": [e1]})
    assert base != exceptions_fingerprint({"a.b": [e1, e2]})
    assert base != exceptions_fingerprint({})


def test_exceptions_fingerprint_changes_with_rung_parameter_values_or_expiry() -> None:
    base_exc = _exc(rule_key="a.b", rung=1, parameter_values={"x": 1})
    base = exceptions_fingerprint({"a.b": [base_exc]})

    different_rung = _exc(rule_key="a.b", rung=2, parameter_values={"x": 1})
    different_rung.id = base_exc.id
    assert base != exceptions_fingerprint({"a.b": [different_rung]})

    different_params = _exc(rule_key="a.b", rung=1, parameter_values={"x": 2})
    different_params.id = base_exc.id
    assert base != exceptions_fingerprint({"a.b": [different_params]})

    different_expiry = _exc(
        rule_key="a.b", rung=1, parameter_values={"x": 1}, expires_at=date(2099, 1, 1)
    )
    different_expiry.id = base_exc.id
    assert base != exceptions_fingerprint({"a.b": [different_expiry]})


# ---------------------------------------------------------------------------
# rungs_for_position_ids
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rungs_for_position_ids_empty_set_skips_query() -> None:
    session = _FakeSession([])
    result = await rungs_for_position_ids(session, set())
    assert result == {}
    assert session.executed == []


@pytest.mark.asyncio
async def test_rungs_for_position_ids_maps_id_to_rung() -> None:
    pos_a, pos_b = uuid.uuid4(), uuid.uuid4()
    session = _FakeSession(
        [SimpleNamespace(id=pos_a, rung=2), SimpleNamespace(id=pos_b, rung=None)]
    )
    result = await rungs_for_position_ids(session, {pos_a, pos_b})
    assert result == {pos_a: 2, pos_b: None}


# ---------------------------------------------------------------------------
# apply_exception_reuse
# ---------------------------------------------------------------------------


def test_apply_exception_reuse_annotates_matching_yellow_flag() -> None:
    pos = uuid.uuid4()
    exc = _exc(position_id=pos, rung=2, parameter_values={"cap_multiple_months": 12})
    flag = _flag(zone="yellow", position_id=pos, parameter_values={"cap_multiple_months": 12})
    apply_exception_reuse([flag], {flag.rule_key: [exc]}, {pos: 2})
    assert flag.detail["pre_approved"] is True
    assert flag.detail["exception_id"] == str(exc.id)


def test_apply_exception_reuse_never_touches_red_flag() -> None:
    pos = uuid.uuid4()
    exc = _exc(position_id=pos, rung=1, parameter_values={"x": 1})
    flag = _flag(zone="red", position_id=pos, parameter_values={"x": 1})
    apply_exception_reuse([flag], {flag.rule_key: [exc]}, {pos: 1})
    assert "pre_approved" not in flag.detail


def test_apply_exception_reuse_requires_same_rung() -> None:
    """A different rung never reuses an exception, even with the same
    parameter_values -- same spirit as the old position_id check, but on
    the stable rung column (task 8.9 / U11)."""
    pos_a, pos_b = uuid.uuid4(), uuid.uuid4()
    exc = _exc(position_id=pos_a, rung=1, parameter_values={})
    flag = _flag(zone="yellow", position_id=pos_b, parameter_values={})
    apply_exception_reuse([flag], {flag.rule_key: [exc]}, {pos_a: 1, pos_b: 2})
    assert "pre_approved" not in flag.detail


def test_apply_exception_reuse_survives_position_id_changing_but_rung_stable() -> None:
    """Task 8.9 / U11's core fix: a republish that mints a fresh
    rule_position row (new position_id) for the exact same ladder rung
    must still reuse the exception -- the whole reason to match on rung
    instead of the raw position_id FK."""
    old_pos, new_pos = uuid.uuid4(), uuid.uuid4()
    exc = _exc(position_id=old_pos, rung=2, parameter_values={"cap_multiple_months": 12})
    flag = _flag(zone="yellow", position_id=new_pos, parameter_values={"cap_multiple_months": 12})
    apply_exception_reuse([flag], {flag.rule_key: [exc]}, {new_pos: 2})
    assert flag.detail["pre_approved"] is True
    assert flag.detail["exception_id"] == str(exc.id)


def test_apply_exception_reuse_matches_pure_parameter_breach_with_no_rung() -> None:
    """A parameter-only breach (no matched fallback position: rung and
    position_id both None on both sides) must still be reusable. This is
    the shape of an exception the *gate* created for the deviation
    (gate.py reads rung off the flag's own position_id, which is None
    here too) -- see the module docstring's "Known gap" paragraph for the
    *other* shape (accepted via a redline) this does NOT cover."""
    exc = _exc(position_id=None, rung=None, parameter_values={"cap_amount": 500000})
    flag = _flag(zone="yellow", position_id=None, parameter_values={"cap_amount": 500000})
    apply_exception_reuse([flag], {flag.rule_key: [exc]}, {})
    assert flag.detail["pre_approved"] is True


def test_apply_exception_reuse_known_gap_accepted_parameter_breach_never_matches() -> None:
    """Pinned known-gap test (task 8.9 / U11, see the module docstring's
    "Known gap" paragraph): when a parameter-only breach (flag
    position_id=None) was redlined and the reviewer *accepted* an offered
    rung for it, `operations._create_exception_for_acceptance` records
    that offered rung's own `rung`/`position_id` on the exception --
    `rung=2` here, not `rung=None`. A later rerun of the same flag (still
    position_id=None, since its own matching never changes) is never
    reused: `exc.rung (2) != flag_rung (None)`. This is NOT fixed by task
    8.9 -- the fix belongs in `operations.py` (not owned by this task) or
    would require a deliberate rung-less fallback decided elsewhere (see
    the module docstring). This test exists to make a future fix visible
    as a behaviour change, not to assert the gap is acceptable."""
    exc = _exc(position_id=uuid.uuid4(), rung=2, parameter_values={"cap_amount": 500000})
    flag = _flag(zone="yellow", position_id=None, parameter_values={"cap_amount": 500000})
    apply_exception_reuse([flag], {flag.rule_key: [exc]}, {})
    assert "pre_approved" not in flag.detail


def test_apply_exception_reuse_requires_same_parameter_values() -> None:
    pos = uuid.uuid4()
    exc = _exc(position_id=pos, rung=1, parameter_values={"cap_multiple_months": 12})
    flag = _flag(zone="yellow", position_id=pos, parameter_values={"cap_multiple_months": 18})
    apply_exception_reuse([flag], {flag.rule_key: [exc]}, {pos: 1})
    assert "pre_approved" not in flag.detail


def test_apply_exception_reuse_no_candidates_is_noop() -> None:
    flag = _flag(zone="yellow")
    apply_exception_reuse([flag], {})
    assert "pre_approved" not in flag.detail


def test_apply_exception_reuse_skips_flag_with_no_rule_key() -> None:
    flag = _flag(rule_key=None, zone="yellow")
    apply_exception_reuse([flag], {"a.b": [_exc(rule_key="a.b")]})
    assert "pre_approved" not in flag.detail


def test_apply_exception_reuse_unresolved_rung_fails_closed() -> None:
    """A flag with a position_id (so it DID match a fallback rung) whose id
    is missing from *rungs_by_position_id* -- the lookup omitted it, or
    *rungs_by_position_id* was omitted/empty entirely -- must never be
    treated as rung=None and silently matched; an unresolved rung is
    "unknown", not "no rung" (ground rule 7: fail closed)."""
    pos = uuid.uuid4()
    exc = _exc(position_id=pos, rung=2, parameter_values={"x": 1})
    flag = _flag(zone="yellow", position_id=pos, parameter_values={"x": 1})
    # rungs_by_position_id omitted entirely -> {} -> pos not found in it.
    apply_exception_reuse([flag], {flag.rule_key: [exc]})
    assert "pre_approved" not in flag.detail


def test_apply_exception_reuse_rung_none_and_no_parameters_is_too_weak_to_reuse() -> None:
    """A flag with no matched position and no parameter_values at all (the
    unverified_missing/missing-clause shape) has nothing but rule_key to
    discriminate on -- too weak a basis to reuse an exception granted the
    same way, even though both sides' rung (None) technically agree."""
    exc = _exc(position_id=None, rung=None, parameter_values={})
    flag = _flag(zone="yellow", position_id=None, parameter_values=None)
    apply_exception_reuse([flag], {flag.rule_key: [exc]}, {})
    assert "pre_approved" not in flag.detail
