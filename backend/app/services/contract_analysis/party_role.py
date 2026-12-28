"""Derive ``party_role`` from the own party's ``role_label`` — task 5.4 / C11,
extended by task 1.4 / R4 fix item 4.

``service.py``, ``review_pipeline.py`` and ``redlines.py`` used to fall back
to a silent ``contract.party_role or "vendor"`` whenever a contract had no
explicit ``party_role`` set, flipping every direction-sensitive playbook
rule to the wrong side for a contract where our own party is actually the
customer. Document Processing now populates ``contract_party.role_label``
(the own party's free-text role, e.g. "Supplier", "Client"), which is
enough to derive the right side deterministically instead of guessing.

Measured against the 12 Halcyon seed contracts (R4 root-cause item 3): the
own party's ``role_label`` is often its *defined term* ("Halcyon",
"Processor", "Business Associate"), not a generic role word, so the
original mapping below returned ``mutual`` on 12 of 12 — and ``mutual``
drops every vendor/customer-scoped agreement playbook. The ladder below
tries, in order: (1) the own label as a role word, (2) the *counterparty's*
label as a role word, inverted, (3) a ``contract_type`` default, (4)
``mutual``, never silently.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.contract import Contract
from app.db.models.party_link import ContractParty

# supplier/vendor-shaped labels concede the vendor-side fallback ladder;
# customer/client-shaped labels concede the customer-side one. Anything
# else is "mutual", never a silent "vendor" guess. Processor/business
# associate and controller/covered entity (GDPR/HIPAA defined terms) join
# the vendor/customer groups respectively: the processor/business associate
# is the one performing a service for the controller/covered entity, the
# same shape as vendor-for-customer (R4 fix item 4, step 1).
_ROLE_LABEL_TO_PARTY_ROLE: dict[str, str] = {
    "supplier": "vendor",
    "vendor": "vendor",
    "provider": "vendor",
    "licensor": "vendor",
    "seller": "vendor",
    "processor": "vendor",
    "business associate": "vendor",
    "customer": "customer",
    "client": "customer",
    "buyer": "customer",
    "licensee": "customer",
    "purchaser": "customer",
    "controller": "customer",
    "covered entity": "customer",
}

_OPPOSITE_PARTY_ROLE: dict[str, str] = {"vendor": "customer", "customer": "vendor"}

# Last-resort defaults keyed by `contract_type`, tried only when neither
# party's role_label is a recognised role word. Kept deliberately narrow:
# an NDA's direction-sensitive rules are mutual by convention regardless of
# which side drafted it or what either party is called (seed contracts 9
# and 10 confirm this for both paper_origin values), but no other
# contract_type has comparably strong, org-agnostic evidence, so guessing
# vendor/customer for them would risk flipping direction-sensitive rules
# for an org whose paper_origin/contract_type correlation differs from
# Halcyon's -- `mutual` (never silently vendor/customer) is the fail-safe
# fallback below instead.
_CONTRACT_TYPE_DEFAULT_PARTY_ROLE: dict[str, str] = {
    "nda": "mutual",
}

# Surfaced by service.py as an `assumptions` entry (R4 fix item 3) whenever
# Document Processing's own `own_org_not_found` ingest warning fired --
# the own party couldn't be matched at all, so whatever `derive_party_role`
# decided above was derived (or defaulted to `mutual`) without that signal.
OWN_ORG_NOT_FOUND_ASSUMPTION = (
    "Document Processing could not identify the own party for this contract; "
    "party_role may be unreliable"
)


def own_org_not_found_assumption(ingest_warnings: list[str] | None) -> str | None:
    """``OWN_ORG_NOT_FOUND_ASSUMPTION`` if ``own_org_not_found`` is among
    ``ingest_warnings``, else ``None``. A pure function so service.py's
    wiring and this mapping can be tested independently."""
    return OWN_ORG_NOT_FOUND_ASSUMPTION if "own_org_not_found" in (ingest_warnings or []) else None


def party_role_assumption(party_role: str, basis: str) -> str:
    """The `assumptions` entry text for a guessed ``party_role`` (R4 fix
    item 4's "surface guessed into assumptions instead of discarding it"),
    naming the basis the ladder in ``derive_party_role_detail`` used."""
    return f"party_role '{party_role}' guessed ({basis})"


async def get_own_party_role_label(session: AsyncSession, contract_id: uuid.UUID) -> str | None:
    """The own party's free-text ``role_label`` (e.g. "Supplier", "Client"),
    or ``None`` if no ``contract_party`` row with ``role='own'`` exists yet.
    """
    result = await session.execute(
        select(ContractParty.role_label).where(
            ContractParty.contract_id == contract_id, ContractParty.role == "own"
        )
    )
    return result.scalars().first()


async def get_counterparty_role_label(session: AsyncSession, contract_id: uuid.UUID) -> str | None:
    """The counterparty's free-text ``role_label``, or ``None`` if no
    ``contract_party`` row with ``role='counterparty'`` exists yet."""
    result = await session.execute(
        select(ContractParty.role_label).where(
            ContractParty.contract_id == contract_id, ContractParty.role == "counterparty"
        )
    )
    return result.scalars().first()


async def derive_party_role_detail(
    session: AsyncSession, contract: Contract
) -> tuple[str, bool, str | None]:
    """``(party_role, guessed, basis)``. ``basis`` is ``None`` when
    ``guessed`` is ``False`` (an explicit ``contract.party_role`` won
    outright); otherwise a short human-readable description of which rung
    of the ladder decided, for ``party_role_assumption`` to report.
    """
    if contract.party_role:
        return contract.party_role, False, None

    own_label = ((await get_own_party_role_label(session, contract.id)) or "").strip().lower()
    mapped = _ROLE_LABEL_TO_PARTY_ROLE.get(own_label)
    if mapped:
        return mapped, True, f"the own party's role_label '{own_label}'"

    counterparty_label = (
        ((await get_counterparty_role_label(session, contract.id)) or "").strip().lower()
    )
    counterparty_mapped = _ROLE_LABEL_TO_PARTY_ROLE.get(counterparty_label)
    if counterparty_mapped:
        inverted = _OPPOSITE_PARTY_ROLE[counterparty_mapped]
        return (
            inverted,
            True,
            f"inverting the counterparty's role_label '{counterparty_label}'",
        )

    default = _CONTRACT_TYPE_DEFAULT_PARTY_ROLE.get((contract.contract_type or "").strip().lower())
    if default:
        return default, True, f"the contract_type '{contract.contract_type}' default"

    return (
        "mutual",
        True,
        "neither party's role_label nor the contract_type resolved a side",
    )


async def derive_party_role(session: AsyncSession, contract: Contract) -> tuple[str, bool]:
    """``(party_role, guessed)`` for resolving S6 rules -- the original,
    narrower signature kept for ``review_pipeline.py`` and
    ``redlines.py``'s existing call sites. See ``derive_party_role_detail``
    for the basis string ``service.py``'s ``assumptions`` entry uses.
    """
    party_role, guessed, _basis = await derive_party_role_detail(session, contract)
    return party_role, guessed
