"""Tests for exception reuse (opt-in) — task 6.4 / N16."""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace

import pytest

from app.services.contract_analysis.exceptions import (
    apply_exception_reuse,
    find_approved_exceptions,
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
    parameter_values: dict | None = None,
    status: str = "approved",
    expires_at: date | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        rule_key=rule_key,
        position_id=position_id,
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


# ---------------------------------------------------------------------------
# apply_exception_reuse
# ---------------------------------------------------------------------------


def test_apply_exception_reuse_annotates_matching_yellow_flag() -> None:
    pos = uuid.uuid4()
    exc = _exc(position_id=pos, parameter_values={"cap_multiple_months": 12})
    flag = _flag(zone="yellow", position_id=pos, parameter_values={"cap_multiple_months": 12})
    apply_exception_reuse([flag], {flag.rule_key: [exc]})
    assert flag.detail["pre_approved"] is True
    assert flag.detail["exception_id"] == str(exc.id)


def test_apply_exception_reuse_never_touches_red_flag() -> None:
    pos = uuid.uuid4()
    exc = _exc(position_id=pos, parameter_values={"x": 1})
    flag = _flag(zone="red", position_id=pos, parameter_values={"x": 1})
    apply_exception_reuse([flag], {flag.rule_key: [exc]})
    assert "pre_approved" not in flag.detail


def test_apply_exception_reuse_requires_same_position() -> None:
    exc = _exc(position_id=uuid.uuid4(), parameter_values={})
    flag = _flag(zone="yellow", position_id=uuid.uuid4(), parameter_values={})
    apply_exception_reuse([flag], {flag.rule_key: [exc]})
    assert "pre_approved" not in flag.detail


def test_apply_exception_reuse_requires_same_parameter_values() -> None:
    pos = uuid.uuid4()
    exc = _exc(position_id=pos, parameter_values={"cap_multiple_months": 12})
    flag = _flag(zone="yellow", position_id=pos, parameter_values={"cap_multiple_months": 18})
    apply_exception_reuse([flag], {flag.rule_key: [exc]})
    assert "pre_approved" not in flag.detail


def test_apply_exception_reuse_no_candidates_is_noop() -> None:
    flag = _flag(zone="yellow")
    apply_exception_reuse([flag], {})
    assert "pre_approved" not in flag.detail


def test_apply_exception_reuse_skips_flag_with_no_rule_key() -> None:
    flag = _flag(rule_key=None, zone="yellow")
    apply_exception_reuse([flag], {"a.b": [_exc(rule_key="a.b")]})
    assert "pre_approved" not in flag.detail
