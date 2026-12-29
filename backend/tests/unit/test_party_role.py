"""Tests for party-role derivation — task 5.4 / C11."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.db.models.playbook import Playbook
from app.services.contract_analysis.party_role import (
    derive_party_role_detail,
    own_org_not_found_assumption,
    party_role_assumption,
)
from app.services.playbook.routing import _select_applicable_playbooks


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


class _FakeRoleLabelSession:
    """Unlike ``_FakeSession``, returns a different value for the own-party
    query than for the counterparty query, by inspecting which ``role``
    value the statement's WHERE clause compares against -- needed once
    ``derive_party_role_detail`` can look up either side."""

    def __init__(self, own_role_label: str | None, counterparty_role_label: str | None) -> None:
        self._own = own_role_label
        self._counterparty = counterparty_role_label
        self.executed: list = []

    async def execute(self, stmt):
        self.executed.append(stmt)
        compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        if "'own'" in compiled:
            return _FakeResult(self._own)
        if "'counterparty'" in compiled:
            return _FakeResult(self._counterparty)
        raise AssertionError(f"unexpected statement: {compiled}")


def _contract(party_role: str | None = None, contract_type: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), party_role=party_role, contract_type=contract_type)


@pytest.mark.asyncio
async def test_derive_party_role_uses_explicit_value_when_set() -> None:
    session = _FakeSession(role_label="Supplier")
    role, guessed, _basis = await derive_party_role_detail(session, _contract(party_role="customer"))
    assert role == "customer"
    assert guessed is False
    assert session.executed == []


@pytest.mark.asyncio
async def test_derive_party_role_from_supplier_label() -> None:
    session = _FakeSession(role_label="Supplier")
    role, guessed, _basis = await derive_party_role_detail(session, _contract())
    assert role == "vendor"
    assert guessed is True


@pytest.mark.asyncio
async def test_derive_party_role_from_client_label() -> None:
    session = _FakeSession(role_label="Client")
    role, guessed, _basis = await derive_party_role_detail(session, _contract())
    assert role == "customer"
    assert guessed is True


@pytest.mark.asyncio
async def test_derive_party_role_case_and_whitespace_insensitive() -> None:
    session = _FakeSession(role_label="  VENDOR  ")
    role, guessed, _basis = await derive_party_role_detail(session, _contract())
    assert role == "vendor"
    assert guessed is True


@pytest.mark.asyncio
async def test_derive_party_role_unknown_label_is_mutual() -> None:
    session = _FakeSession(role_label="Guarantor")
    role, guessed, _basis = await derive_party_role_detail(session, _contract())
    assert role == "mutual"
    assert guessed is True


@pytest.mark.asyncio
async def test_derive_party_role_no_own_party_row_is_mutual_not_vendor() -> None:
    session = _FakeSession(role_label=None)
    role, guessed, _basis = await derive_party_role_detail(session, _contract())
    assert role == "mutual"
    assert guessed is True


# ---------------------------------------------------------------------------
# Task 1.4 / R4 fix item 4: processor/business associate/controller/covered
# entity role words, inverting the counterparty's label, and contract_type
# defaults.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_derive_party_role_detail_processor_label_maps_to_vendor() -> None:
    session = _FakeRoleLabelSession(
        own_role_label="Processor", counterparty_role_label="Controller"
    )
    role, guessed, basis = await derive_party_role_detail(session, _contract())
    assert role == "vendor"
    assert guessed is True
    assert "role_label 'processor'" in basis


@pytest.mark.asyncio
async def test_derive_party_role_detail_business_associate_maps_to_vendor() -> None:
    session = _FakeRoleLabelSession(
        own_role_label="Business Associate", counterparty_role_label="Covered Entity"
    )
    role, guessed, _basis = await derive_party_role_detail(session, _contract())
    assert role == "vendor"
    assert guessed is True


@pytest.mark.asyncio
async def test_derive_party_role_detail_controller_label_maps_to_customer() -> None:
    session = _FakeRoleLabelSession(
        own_role_label="Controller", counterparty_role_label="Processor"
    )
    role, guessed, _basis = await derive_party_role_detail(session, _contract())
    assert role == "customer"
    assert guessed is True


@pytest.mark.asyncio
async def test_derive_party_role_detail_covered_entity_maps_to_customer() -> None:
    session = _FakeRoleLabelSession(
        own_role_label="Covered Entity", counterparty_role_label="Business Associate"
    )
    role, guessed, _basis = await derive_party_role_detail(session, _contract())
    assert role == "customer"
    assert guessed is True


@pytest.mark.asyncio
async def test_derive_party_role_detail_inverts_counterparty_customer_label() -> None:
    """Own label is a name ("Halcyon"), not a role word; the counterparty is
    labelled "Customer", so the own side inverts to vendor."""
    session = _FakeRoleLabelSession(own_role_label="Halcyon", counterparty_role_label="Customer")
    role, guessed, basis = await derive_party_role_detail(session, _contract())
    assert role == "vendor"
    assert guessed is True
    assert "inverting the counterparty's role_label 'customer'" in basis


@pytest.mark.asyncio
async def test_derive_party_role_detail_inverts_counterparty_vendor_label() -> None:
    """Own label is a name; the counterparty is labelled "Vendor", so the
    own side inverts to customer (R4 fix item 4's own example)."""
    session = _FakeRoleLabelSession(own_role_label="Halcyon", counterparty_role_label="Vendor")
    role, guessed, basis = await derive_party_role_detail(session, _contract())
    assert role == "customer"
    assert guessed is True
    assert "inverting the counterparty's role_label 'vendor'" in basis


@pytest.mark.asyncio
async def test_derive_party_role_detail_inverts_counterparty_controller_label_to_vendor() -> None:
    """Counterparty labelled "Controller" (customer-shaped) inverts the own
    side to vendor -- the explicit example in R4 fix item 4."""
    session = _FakeRoleLabelSession(
        own_role_label="Omnivault", counterparty_role_label="Controller"
    )
    role, guessed, _basis = await derive_party_role_detail(session, _contract())
    assert role == "vendor"
    assert guessed is True


@pytest.mark.asyncio
async def test_derive_party_role_detail_nda_default_is_mutual() -> None:
    """Neither side's label is a role word (two names); the contract_type
    default for ``nda`` is mutual."""
    session = _FakeRoleLabelSession(own_role_label="Halcyon", counterparty_role_label="Omnivault")
    role, guessed, basis = await derive_party_role_detail(session, _contract(contract_type="nda"))
    assert role == "mutual"
    assert guessed is True
    assert "contract_type 'nda' default" in basis


@pytest.mark.asyncio
async def test_derive_party_role_detail_no_signal_falls_back_to_mutual() -> None:
    session = _FakeRoleLabelSession(own_role_label="Halcyon", counterparty_role_label="Omnivault")
    role, guessed, basis = await derive_party_role_detail(session, _contract())
    assert role == "mutual"
    assert guessed is True
    assert "neither party's role_label nor the contract_type" in basis


# ---------------------------------------------------------------------------
# Task 1.4: `assumptions` surfacing -- pure helpers, exercised directly
# rather than through service.analyze()'s full DB-backed pipeline.
# ---------------------------------------------------------------------------


def test_own_org_not_found_assumption_present() -> None:
    assert own_org_not_found_assumption(["low_anchor_rate", "own_org_not_found"]) == (
        own_org_not_found_assumption(["own_org_not_found"])
    )
    assert own_org_not_found_assumption(["own_org_not_found"]) is not None


def test_own_org_not_found_assumption_absent() -> None:
    assert own_org_not_found_assumption(["low_anchor_rate"]) is None
    assert own_org_not_found_assumption([]) is None
    assert own_org_not_found_assumption(None) is None


def test_party_role_assumption_names_the_basis() -> None:
    text = party_role_assumption("vendor", "inverting the counterparty's role_label 'customer'")
    assert "vendor" in text
    assert "inverting the counterparty's role_label 'customer'" in text


# ---------------------------------------------------------------------------
# Task 1.4 tests: table test over the 12 Halcyon seed contracts, and a
# mock-routing check that an inferred vendor role resolves the
# `saas_msa_vendor` agreement playbook instead of being dropped as `mutual`.
# ---------------------------------------------------------------------------

# Vendored, not read live from `seed/` -- tests/unit/test_seed_isolation.py
# forbids anything under `tests/` from reading a file under the seed
# folder (it must be deletable without changing behavior). This fixture is
# a static copy of the relevant fields from
# backend/seed/contracts/data/halcyon/{fields_expected.yaml,expected.yaml},
# joined on `id`; regenerate it by hand if the seed corpus changes.
_LABEL_PAIRS_FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "fixtures"
    / "party_role"
    / "halcyon_seed_role_labels.json"
)


def _load_seed_label_pairs() -> list[dict]:
    with _LABEL_PAIRS_FIXTURE.open() as f:
        return json.load(f)["contracts"]


_SEED_LABEL_PAIRS = _load_seed_label_pairs()


@pytest.mark.asyncio
@pytest.mark.parametrize("pair", _SEED_LABEL_PAIRS, ids=[p["file"] for p in _SEED_LABEL_PAIRS])
async def test_derive_party_role_detail_matches_all_12_seed_contracts(pair: dict) -> None:
    session = _FakeRoleLabelSession(
        own_role_label=pair["own_label"], counterparty_role_label=pair["counterparty_label"]
    )
    role, guessed, _basis = await derive_party_role_detail(
        session, _contract(contract_type=pair["contract_type"])
    )
    assert role == pair["expected_party_role"]
    assert guessed is True


def test_seed_label_pairs_cover_all_12_contracts() -> None:
    assert len(_SEED_LABEL_PAIRS) == 12


@pytest.mark.asyncio
async def test_inferred_vendor_role_resolves_saas_msa_vendor_playbook() -> None:
    """The seed contract 1 shape: own label "Halcyon" (a name), counterparty
    labelled "Customer" -> inverts to vendor -- which must then resolve the
    `saas_msa_vendor` agreement playbook, not be dropped as `mutual` would
    be (R4's measured finding: SaaS MSA 48 -> 12 rules on `mutual`)."""
    session = _FakeRoleLabelSession(own_role_label="Halcyon", counterparty_role_label="Customer")
    party_role, guessed, _basis = await derive_party_role_detail(
        session, _contract(contract_type="saas_msa")
    )
    assert party_role == "vendor"
    assert guessed is True

    vendor_playbook = Playbook(
        key="saas_msa_vendor",
        layer="agreement",
        practice_area="saas_msa",
        party_role="vendor",
        paper_scope="both",
        precedence=10,
        status="active",
    )
    customer_playbook = Playbook(
        key="saas_msa_customer",
        layer="agreement",
        practice_area="saas_msa",
        party_role="customer",
        paper_scope="both",
        precedence=10,
        status="active",
    )
    base_playbook = Playbook(
        key="baseline",
        layer="base",
        practice_area="saas_msa",
        party_role="mutual",
        paper_scope="both",
        precedence=0,
        status="active",
    )

    applicable = _select_applicable_playbooks(
        [vendor_playbook, customer_playbook, base_playbook],
        contract_type="saas_msa",
        party_role=party_role,
        paper_origin="own",
        context={},
    )
    applicable_keys = {pb.key for pb in applicable}
    assert "saas_msa_vendor" in applicable_keys
    assert "saas_msa_customer" not in applicable_keys

    # The old `mutual` result (what party-role derivation returned on all 12
    # seed contracts before this fix) would have dropped the agreement
    # playbook entirely -- demonstrating the regression this task fixes.
    mutual_applicable = _select_applicable_playbooks(
        [vendor_playbook, customer_playbook, base_playbook],
        contract_type="saas_msa",
        party_role="mutual",
        paper_origin="own",
        context={},
    )
    assert {pb.key for pb in mutual_applicable} == {"baseline"}
