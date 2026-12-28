"""Contract type and context capture.

Three pieces of logic, all in one module because they share the same lookup
tables and the same tolerance for those tables being unpopulated
(``playbook_implementation.md`` section 4.1, item 6 — ``context_dimension``
is seed-or-user data and may have zero rows):

1. ``validate_contract_type`` / ``validate_party_role`` / ``validate_context``
   — used by the upload route and the repository PATCH route to turn a bad
   value into ``AppError(400, ...)`` before anything is persisted.
2. ``derive_regimes`` — deterministic keyword rules, no model call.
3. ``derive_deal_value_band`` — reads the band boundaries from the
   ``context_dimension`` row for ``deal_value_band`` when it exists and is
   well-formed, else falls back to the hardcoded defaults from
   ``playbook_implementation.md`` section 2.2.
4. ``derive_deal_value_band_from_total_value_amount`` / ``derive_data_sensitivity``
   — task 7.11 (U4, first two parts): fill ``deal_value_band`` from the
   extracted ``total_value_amount`` and ``data_sensitivity`` from ``regimes``
   when the user did not supply them. ``counterparty_tier`` is deliberately
   left alone here — choosing a source for it is an owner decision (see the
   implementation plan's task 7.11 and N9).

Contract type itself is no longer classified by a model call here: when the
uploader does not supply ``contract_type``, ``document_processing/ingest.py``
(tasks 3.1 and 3.4) takes it from Extract's own classification instead
(``document_processing_plan.md`` section 3.6). This module makes no LLM
gateway call and imports nothing from the Anthropic client package.
"""

from __future__ import annotations

import math
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError
from app.db.models.taxonomy import AgreementType, ContextDimension

# ---------------------------------------------------------------------------
# Party role — a small fixed set (``app/db/models/contract.py`` docstring),
# not backed by a lookup table, so it is validated with a plain constant.
# ---------------------------------------------------------------------------

VALID_PARTY_ROLES: frozenset[str] = frozenset({"vendor", "customer", "mutual"})


def validate_party_role(party_role: str) -> None:
    if party_role not in VALID_PARTY_ROLES:
        raise AppError(
            400,
            "invalid_party_role",
            f"party_role must be one of {sorted(VALID_PARTY_ROLES)!r}, got {party_role!r}",
        )


# ---------------------------------------------------------------------------
# agreement_type — validation and the candidate list fed to the classifier.
#
# ``agreement_type`` holds both real contract types (``kind='agreement'``:
# nda, saas_msa, dpa, vendor_msa) and two other kinds that are not something
# an uploaded *contract* is typed as: ``baseline`` (the company-wide
# default, never an individual contract) and ``regime`` (hipaa/gdpr, which
# attach as overlays via ``context.regimes``, not as ``contract_type``).
# Both ``contract_type`` validation and classification are scoped to
# ``kind='agreement'`` for this reason (judgment call — the task text says
# "validate against agreement_type keys" without naming the ``kind``
# filter).
# ---------------------------------------------------------------------------


async def list_classifiable_agreement_types(session: AsyncSession) -> list[AgreementType]:
    result = await session.execute(select(AgreementType).where(AgreementType.kind == "agreement"))
    return list(result.scalars().all())


async def validate_contract_type(session: AsyncSession, contract_type: str) -> None:
    candidates = await list_classifiable_agreement_types(session)
    valid_keys = {c.key for c in candidates}
    if contract_type not in valid_keys:
        raise AppError(
            400,
            "invalid_contract_type",
            f"contract_type must be one of {sorted(valid_keys)!r}, got {contract_type!r}",
        )


# ---------------------------------------------------------------------------
# context_dimension — validation. Table may be entirely empty (seed not
# loaded yet) or may be missing rows for some keys (user-supplied context
# keys the seed hasn't caught up with); both are treated leniently per
# item 6: with no dimensions defined at all, skip validation entirely; with
# some dimensions defined, only the keys that have a matching dimension row
# are checked, everything else passes through as given.
# ---------------------------------------------------------------------------


def _allowed_values(dimension: ContextDimension) -> set[str] | None:
    """Return the set of allowed value strings for *dimension*, or ``None``
    if ``dimension.values`` is not in a shape this code can interpret
    (lenient fallback — an unrecognised shape skips validation rather than
    raising).
    """
    values = dimension.values
    if isinstance(values, dict):
        return set(values.keys())
    if isinstance(values, list):
        allowed: set[str] = set()
        for item in values:
            if isinstance(item, str):
                allowed.add(item)
            elif isinstance(item, dict):
                key = item.get("value") or item.get("key")
                if isinstance(key, str):
                    allowed.add(key)
        return allowed
    return None


async def validate_context(session: AsyncSession, context: dict[str, Any]) -> None:
    result = await session.execute(select(ContextDimension))
    dimensions = {d.key: d for d in result.scalars().all()}
    if not dimensions:
        # No dimensions defined anywhere — accept the context as given.
        return

    for key, value in context.items():
        if key == "deal_value":
            # Raw numeric input used to derive deal_value_band; not itself
            # a context dimension.
            continue
        dimension = dimensions.get(key)
        if dimension is None:
            # This key isn't a known dimension yet — accept as given.
            continue
        allowed = _allowed_values(dimension)
        if allowed is None:
            continue
        candidates = value if isinstance(value, list) else [value]
        for candidate in candidates:
            if candidate not in allowed:
                raise AppError(
                    400,
                    "invalid_context_value",
                    f"{key} value {candidate!r} is not one of {sorted(allowed)!r}",
                )


# ---------------------------------------------------------------------------
# Regimes — deterministic keyword rules, no model call (task 4.1 item 3).
# ---------------------------------------------------------------------------

_HIPAA_PHRASES = (
    "protected health information",
    "business associate agreement",
    "business associate",
    "covered entity",
)
_HIPAA_WORD_RE = re.compile(r"\bphi\b", re.IGNORECASE)

_GDPR_CORE_RE = re.compile(r"\bgdpr\b|general data protection regulation", re.IGNORECASE)


def derive_regimes(text: str) -> list[str]:
    """Deterministic regulatory-regime detection from contract text.

    - ``hipaa``: the text mentions PHI (as a standalone word, not a
      substring of another word) or business-associate/covered-entity
      terms.
    - ``gdpr``: the text mentions GDPR *and* uses both controller and
      processor language. Requiring all three (judgment call — the task
      text, "gdpr if it mentions GDPR, controller and processor language",
      is read as one combined condition rather than three independent
      triggers) avoids flagging gdpr on a document that merely uses
      "processor" in an unrelated, e.g. hardware, sense.
    """
    lowered = text.lower()
    regimes: list[str] = []

    if _HIPAA_WORD_RE.search(lowered) or any(phrase in lowered for phrase in _HIPAA_PHRASES):
        regimes.append("hipaa")

    if (
        _GDPR_CORE_RE.search(lowered)
        and "controller" in lowered
        and "processor" in lowered
    ):
        regimes.append("gdpr")

    return regimes


# ---------------------------------------------------------------------------
# deal_value_band — read boundaries from context_dimension, else the
# documented defaults (task 4.1 item 4; playbook_implementation.md
# section 2.2).
# ---------------------------------------------------------------------------

# (band_key, lower_bound_inclusive_or_None, upper_bound_exclusive_or_None)
_DEFAULT_DEAL_VALUE_BANDS: tuple[tuple[str, float | None, float | None], ...] = (
    ("standard", None, 100_000.0),
    ("mid", 100_000.0, 500_000.0),
    ("enterprise", 500_000.0, 1_500_000.0),
    ("strategic", 1_500_000.0, None),
)


def _band_boundaries_from_dimension(
    dimension: ContextDimension | None,
) -> tuple[tuple[str, float | None, float | None], ...] | None:
    """Parse ``values`` on a ``deal_value_band`` ``context_dimension`` row
    into boundaries, expecting each entry to look like
    ``{"min": <number or null>, "max": <number or null>}``. Returns
    ``None`` (fall back to the hardcoded defaults) if the row is absent or
    not in this shape — the exact seeded shape is not fixed by
    ``playbook_plan.md`` section 3.11 ("Allowed values with definitions,
    e.g. band boundaries in dollars"), so this is a lenient, defensive
    parse rather than a hard schema.
    """
    if dimension is None or not isinstance(dimension.values, dict) or not dimension.values:
        return None

    boundaries: list[tuple[str, float | None, float | None]] = []
    for band_key, definition in dimension.values.items():
        if not isinstance(definition, dict):
            return None
        lo = definition.get("min")
        hi = definition.get("max")
        if lo is not None and not isinstance(lo, (int, float)):
            return None
        if hi is not None and not isinstance(hi, (int, float)):
            return None
        boundaries.append((band_key, lo, hi))

    if not boundaries:
        return None
    return tuple(boundaries)


def _band_for_value(
    value: float, boundaries: tuple[tuple[str, float | None, float | None], ...]
) -> str | None:
    for band_key, lo, hi in boundaries:
        if lo is not None and value < lo:
            continue
        if hi is not None and value >= hi:
            continue
        return band_key
    return None


async def derive_deal_value_band(session: AsyncSession, deal_value: float | int | None) -> str | None:
    """Derive the ``deal_value_band`` for a supplied deal value.

    Reads boundaries from the ``context_dimension`` row keyed
    ``deal_value_band`` when it exists and parses cleanly; otherwise falls
    back to the hardcoded defaults from ``playbook_implementation.md``
    section 2.2 (judgment call resolving an apparent tension between task
    4.1 items 4 and 6 — see the module report for the reasoning: item 4
    explicitly says to hardcode the documented defaults as a fallback
    "since the table may be empty", which is read as the concrete
    resolution for this one derivation, while item 6's general "skip band
    derivation" when no dimensions are defined is read as governing
    *validation*, not this fallback).
    """
    if deal_value is None:
        return None

    result = await session.execute(
        select(ContextDimension).where(ContextDimension.key == "deal_value_band")
    )
    dimension = result.scalar_one_or_none()
    boundaries = _band_boundaries_from_dimension(dimension) or _DEFAULT_DEAL_VALUE_BANDS
    return _band_for_value(float(deal_value), boundaries)


async def derive_deal_value_band_from_total_value_amount(
    session: AsyncSession,
    context: dict[str, Any],
    total_value_amount: float | int | None,
) -> str | None:
    """Derive ``deal_value_band`` from the extracted ``total_value_amount``
    when the user gave none (task 7.11, U4 first part).

    Returns the band key to add to *context*, or ``None`` when there is
    nothing to derive. This never overwrites a value the user already
    supplied: it returns ``None`` (leaving *context* untouched by the
    caller) whenever *context* already has ``deal_value_band`` or a raw
    ``deal_value`` — the latter already has its own, higher-priority
    derivation path via ``derive_deal_value_band`` directly (see
    ``document_processing/ingest.py``), which this must not race or
    override.

    The band thresholds are the ones ``derive_deal_value_band`` already
    reads (``context_dimension`` row for ``deal_value_band`` when it
    parses cleanly, else the hardcoded defaults) — the same thresholds
    documented against each band value in the seed authority file
    (``context_dimensions`` entry for ``deal_value_band``), so no new
    thresholds are invented here.

    Caution (not resolved here — see this module's 7.11 task report): the
    band thresholds are defined in terms of *annual* contract value, while
    ``total_value_amount`` is the contract's *total* value as extracted,
    which may span a multi-year term or a non-USD currency. This derives
    the band from the raw total as given, which can over-band a long-term
    or foreign-currency deal; annualising it is left to the owner.
    """
    if context.get("deal_value_band") is not None:
        return None
    if context.get("deal_value") is not None:
        return None
    if total_value_amount is None:
        return None
    try:
        amount = float(total_value_amount)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(amount) or amount <= 0:
        return None
    return await derive_deal_value_band(session, amount)


# ---------------------------------------------------------------------------
# data_sensitivity — explicit mapping from derive_regimes' output (task
# 7.11, U4 second part).
# ---------------------------------------------------------------------------

# Deliberately conservative (fail-safe direction, §0 item 10): a regime
# match only proves the data category the regime itself requires evidence
# of, never the more severe category one tier up. ``hipaa`` detection
# requires PHI/business-associate language, so it maps to ``phi``.
# ``gdpr`` detection requires controller/processor-of-personal-data
# language, which proves ``personal_data``, not ``special_category`` —
# special category (GDPR Article 9 sensitive data, e.g. health data of EU
# data subjects) needs its own evidence and is never inferred from the
# ``gdpr`` regime alone (seed playbook scenarios use ``data_sensitivity:
# special_category`` as a condition independent of, and strictly stronger
# than, plain ``regimes: [gdpr]``).
_REGIME_DATA_SENSITIVITY: dict[str, str] = {
    "hipaa": "phi",
    "gdpr": "personal_data",
}

# Severity order, most sensitive first, used to pick a single value when
# more than one regime maps to a data_sensitivity value.
_DATA_SENSITIVITY_SEVERITY: tuple[str, ...] = ("phi", "special_category", "personal_data", "none")


def derive_data_sensitivity(context: dict[str, Any], regimes: list[str] | None) -> str | None:
    """Derive ``data_sensitivity`` from *regimes* via the explicit mapping
    table above (task 7.11, U4 second part).

    Returns the value to add to *context*, or ``None`` when there is
    nothing to derive: a user-typed ``data_sensitivity`` always wins (this
    returns ``None`` when *context* already has one), and no regimes at
    all leaves the key absent rather than guessing ``none`` — a missing
    keyword hit is not evidence that no personal data is processed.
    """
    if context.get("data_sensitivity") is not None:
        return None
    if not regimes:
        return None

    mapped = {_REGIME_DATA_SENSITIVITY[r] for r in regimes if r in _REGIME_DATA_SENSITIVITY}
    if not mapped:
        return None
    for candidate in _DATA_SENSITIVITY_SEVERITY:
        if candidate in mapped:
            return candidate
    return None
