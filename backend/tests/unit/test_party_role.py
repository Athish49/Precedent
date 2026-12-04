"""Tests for party-role derivation — task 5.4 / C11."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.services.contract_analysis.party_role import derive_party_role


class _FakeScalars:
    def __init__(self, value) -> None:
        self._value = value

    def first(self):
        return self._value


class _FakeResult:
    def __init__(self, value) -> None:
        self._value = value

    def scalars(self) -> _FakeScalars:
        return _FakeScalars(self._value)


class _FakeSession:
    def __init__(self, role_label: str | None) -> None:
        self._role_label = role_label
        self.executed: list = []

    async def execute(self, stmt):
        self.executed.append(stmt)
        return _FakeResult(self._role_label)


def _contract(party_role: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), party_role=party_role)


@pytest.mark.asyncio
async def test_derive_party_role_uses_explicit_value_when_set() -> None:
    session = _FakeSession(role_label="Supplier")
    role, guessed = await derive_party_role(session, _contract(party_role="customer"))
    assert role == "customer"
    assert guessed is False
    assert session.executed == []


@pytest.mark.asyncio
async def test_derive_party_role_from_supplier_label() -> None:
    session = _FakeSession(role_label="Supplier")
    role, guessed = await derive_party_role(session, _contract())
    assert role == "vendor"
    assert guessed is True


@pytest.mark.asyncio
async def test_derive_party_role_from_client_label() -> None:
    session = _FakeSession(role_label="Client")
    role, guessed = await derive_party_role(session, _contract())
    assert role == "customer"
    assert guessed is True


@pytest.mark.asyncio
async def test_derive_party_role_case_and_whitespace_insensitive() -> None:
    session = _FakeSession(role_label="  VENDOR  ")
    role, guessed = await derive_party_role(session, _contract())
    assert role == "vendor"
    assert guessed is True


@pytest.mark.asyncio
async def test_derive_party_role_unknown_label_is_mutual() -> None:
    session = _FakeSession(role_label="Guarantor")
    role, guessed = await derive_party_role(session, _contract())
    assert role == "mutual"
    assert guessed is True


@pytest.mark.asyncio
async def test_derive_party_role_no_own_party_row_is_mutual_not_vendor() -> None:
    session = _FakeSession(role_label=None)
    role, guessed = await derive_party_role(session, _contract())
    assert role == "mutual"
    assert guessed is True
