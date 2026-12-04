"""Derive ``party_role`` from the own party's ``role_label`` — task 5.4 / C11.

``service.py``, ``review_pipeline.py`` and ``redlines.py`` used to fall back
to a silent ``contract.party_role or "vendor"`` whenever a contract had no
explicit ``party_role`` set, flipping every direction-sensitive playbook
rule to the wrong side for a contract where our own party is actually the
customer. Document Processing now populates ``contract_party.role_label``
(the own party's free-text role, e.g. "Supplier", "Client"), which is
enough to derive the right side deterministically instead of guessing.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.contract import Contract
from app.db.models.party_link import ContractParty

# supplier/vendor-shaped labels concede the vendor-side fallback ladder;
# customer/client-shaped labels concede the customer-side one. Anything
# else is "mutual", never a silent "vendor" guess.
_ROLE_LABEL_TO_PARTY_ROLE: dict[str, str] = {
    "supplier": "vendor",
    "vendor": "vendor",
    "provider": "vendor",
    "licensor": "vendor",
    "seller": "vendor",
    "customer": "customer",
    "client": "customer",
    "buyer": "customer",
    "licensee": "customer",
    "purchaser": "customer",
}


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


async def derive_party_role(session: AsyncSession, contract: Contract) -> tuple[str, bool]:
    """``(party_role, guessed)`` for resolving S6 rules.

    A ``contract.party_role`` already set wins outright (``guessed=False``).
    Otherwise, derive from the own party's ``role_label``: a
    supplier/vendor-shaped label -> ``"vendor"``, a customer/client-shaped
    one -> ``"customer"``, anything else (including no own-party row at
    all) -> ``"mutual"``, never the old silent ``"vendor"`` default.
    ``guessed=True`` whenever this function, not the contract row, decided.
    """
    if contract.party_role:
        return contract.party_role, False
    role_label = await get_own_party_role_label(session, contract.id)
    mapped = _ROLE_LABEL_TO_PARTY_ROLE.get((role_label or "").strip().lower())
    return mapped or "mutual", True
