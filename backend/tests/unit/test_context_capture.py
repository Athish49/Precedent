"""Unit tests for contract type and context capture.

Covers deterministic regime detection, deal_value_band derivation (from
context_dimension and from the hardcoded fallback), and validation of
contract_type / party_role / context against the agreement_type /
context_dimension lookup tables, including their graceful handling when
those tables are empty.

Contract-type classification by model call was removed in task 3.4 (it is
no longer part of this module); there is accordingly no test for it here
any more.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.errors import AppError
from app.services.document_processing import context_capture as cc

# ── Helpers ───────────────────────────────────────────────────────────────────


def _agreement_type_row(key: str, name: str = "", kind: str = "agreement") -> MagicMock:
    row = MagicMock()
    row.key = key
    row.name = name or key
    row.kind = kind
    return row


def _dimension_row(key: str, values: object, value_type: str = "enum") -> MagicMock:
    row = MagicMock()
    row.key = key
    row.value_type = value_type
    row.values = values
    return row


def _session_returning(*results: object) -> AsyncMock:
    """An AsyncMock session whose .execute() yields *results* in order."""
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=list(results))
    return session


def _scalars_result(rows: list) -> MagicMock:
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    return result


def _scalar_one_result(row: object | None) -> MagicMock:
    result = MagicMock()
    result.scalar_one_or_none.return_value = row
    return result


_AGREEMENT_TYPES = [
    _agreement_type_row("nda", "Mutual NDA"),
    _agreement_type_row("saas_msa", "SaaS MSA"),
    _agreement_type_row("dpa", "DPA"),
    _agreement_type_row("vendor_msa", "Vendor MSA"),
]


# ── no model call (task 3.4) ─────────────────────────────────────────────────


def test_classify_contract_type_removed() -> None:
    """Task 3.4 deleted the model-call classifier entirely: it must not be
    importable from this module, and the module must not import core.llm."""
    assert not hasattr(cc, "classify_contract_type")
    assert not hasattr(cc, "CONFIDENCE_THRESHOLD")
    assert not hasattr(cc, "gateway")
    assert "core.llm" not in (cc.__doc__ or "")


# ── derive_regimes ───────────────────────────────────────────────────────────


def test_derive_regimes_hipaa_via_phi_word() -> None:
    text = "Vendor may access PHI in connection with the Services."
    assert cc.derive_regimes(text) == ["hipaa"]


def test_derive_regimes_hipaa_phi_substring_not_matched() -> None:
    # "philosophy" contains "phi" as a substring but must not match \bphi\b.
    text = "This agreement reflects our shared philosophy on data handling."
    assert cc.derive_regimes(text) == []


def test_derive_regimes_hipaa_via_business_associate() -> None:
    text = "Vendor is a Business Associate of Customer under HIPAA."
    assert cc.derive_regimes(text) == ["hipaa"]


def test_derive_regimes_gdpr_requires_all_three_terms() -> None:
    text = "This Agreement is governed by GDPR."
    # Mentions GDPR but not controller/processor language.
    assert cc.derive_regimes(text) == []

    text_full = (
        "This Agreement is governed by GDPR. Customer acts as Controller and "
        "Vendor acts as Processor of Personal Data."
    )
    assert cc.derive_regimes(text_full) == ["gdpr"]


def test_derive_regimes_both_hipaa_and_gdpr() -> None:
    text = (
        "Vendor is a Business Associate handling PHI. This Agreement is also "
        "governed by GDPR, with Customer as Controller and Vendor as Processor."
    )
    assert cc.derive_regimes(text) == ["hipaa", "gdpr"]


def test_derive_regimes_neither() -> None:
    text = "This is a standard services agreement with no special data handling terms."
    assert cc.derive_regimes(text) == []


# ── derive_deal_value_band ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_deal_value_band_default_boundaries() -> None:
    session = _session_returning(_scalar_one_result(None))
    assert await cc.derive_deal_value_band(session, 50_000) == "standard"

    session = _session_returning(_scalar_one_result(None))
    assert await cc.derive_deal_value_band(session, 99_999) == "standard"

    session = _session_returning(_scalar_one_result(None))
    assert await cc.derive_deal_value_band(session, 100_000) == "mid"

    session = _session_returning(_scalar_one_result(None))
    assert await cc.derive_deal_value_band(session, 499_999) == "mid"

    session = _session_returning(_scalar_one_result(None))
    assert await cc.derive_deal_value_band(session, 500_000) == "enterprise"

    session = _session_returning(_scalar_one_result(None))
    assert await cc.derive_deal_value_band(session, 1_499_999) == "enterprise"

    session = _session_returning(_scalar_one_result(None))
    assert await cc.derive_deal_value_band(session, 1_500_000) == "strategic"

    session = _session_returning(_scalar_one_result(None))
    assert await cc.derive_deal_value_band(session, 5_000_000) == "strategic"


@pytest.mark.asyncio
async def test_deal_value_band_none_input_returns_none() -> None:
    session = AsyncMock()
    assert await cc.derive_deal_value_band(session, None) is None
    session.execute.assert_not_called()


@pytest.mark.asyncio
async def test_deal_value_band_reads_custom_boundaries_from_dimension() -> None:
    dimension = _dimension_row(
        "deal_value_band",
        {
            "standard": {"min": None, "max": 50_000},
            "mid": {"min": 50_000, "max": 200_000},
            "enterprise": {"min": 200_000, "max": None},
        },
    )
    session = _session_returning(_scalar_one_result(dimension))
    assert await cc.derive_deal_value_band(session, 60_000) == "mid"


@pytest.mark.asyncio
async def test_deal_value_band_malformed_dimension_falls_back_to_defaults() -> None:
    dimension = _dimension_row("deal_value_band", ["not", "a", "dict"])
    session = _session_returning(_scalar_one_result(dimension))
    assert await cc.derive_deal_value_band(session, 50_000) == "standard"


# ── derive_deal_value_band_from_total_value_amount ──────────────────────────


@pytest.mark.asyncio
async def test_derive_band_from_total_value_amount() -> None:
    session = _session_returning(_scalar_one_result(None))
    assert await cc.derive_deal_value_band_from_total_value_amount(session, {}, 250_000) == "mid"


@pytest.mark.asyncio
async def test_derive_band_from_total_value_amount_user_band_wins() -> None:
    # A user-typed deal_value_band must never be overridden.
    session = AsyncMock()
    context = {"deal_value_band": "strategic"}
    assert await cc.derive_deal_value_band_from_total_value_amount(session, context, 1_000) is None
    session.execute.assert_not_called()


@pytest.mark.asyncio
async def test_derive_band_from_total_value_amount_user_deal_value_wins() -> None:
    # A user-typed raw deal_value also takes priority over the extracted
    # total_value_amount — it has its own derivation path (ingest.py).
    session = AsyncMock()
    context = {"deal_value": 2_000_000}
    assert await cc.derive_deal_value_band_from_total_value_amount(session, context, 1_000) is None
    session.execute.assert_not_called()


@pytest.mark.asyncio
async def test_derive_band_from_total_value_amount_missing_amount_leaves_absent() -> None:
    session = AsyncMock()
    assert await cc.derive_deal_value_band_from_total_value_amount(session, {}, None) is None
    session.execute.assert_not_called()


@pytest.mark.asyncio
async def test_derive_band_from_total_value_amount_non_positive_ignored() -> None:
    session = AsyncMock()
    assert await cc.derive_deal_value_band_from_total_value_amount(session, {}, 0) is None
    assert await cc.derive_deal_value_band_from_total_value_amount(session, {}, -5) is None
    session.execute.assert_not_called()


# ── derive_data_sensitivity ──────────────────────────────────────────────────


def test_derive_data_sensitivity_hipaa_maps_to_phi() -> None:
    assert cc.derive_data_sensitivity({}, ["hipaa"]) == "phi"


def test_derive_data_sensitivity_gdpr_maps_to_personal_data() -> None:
    assert cc.derive_data_sensitivity({}, ["gdpr"]) == "personal_data"


def test_derive_data_sensitivity_both_regimes_phi_wins() -> None:
    assert cc.derive_data_sensitivity({}, ["hipaa", "gdpr"]) == "phi"


def test_derive_data_sensitivity_no_regimes_leaves_absent() -> None:
    assert cc.derive_data_sensitivity({}, []) is None
    assert cc.derive_data_sensitivity({}, None) is None


def test_derive_data_sensitivity_user_value_wins() -> None:
    context = {"data_sensitivity": "special_category"}
    assert cc.derive_data_sensitivity(context, ["hipaa"]) is None


def test_derive_data_sensitivity_never_sets_special_category() -> None:
    # special_category requires its own evidence; gdpr alone must not
    # escalate to it.
    assert cc.derive_data_sensitivity({}, ["gdpr"]) != "special_category"


# ── counterparty_tier is never touched ───────────────────────────────────


def test_counterparty_tier_has_no_derivation_function() -> None:
    # Owner decision (task 7.11 / N9) — this module must not invent a
    # source for counterparty_tier.
    assert not hasattr(cc, "derive_counterparty_tier")


# ── validate_contract_type ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_validate_contract_type_accepts_known_key() -> None:
    session = _session_returning(_scalars_result(_AGREEMENT_TYPES))
    await cc.validate_contract_type(session, "dpa")  # should not raise


@pytest.mark.asyncio
async def test_validate_contract_type_rejects_unknown_key() -> None:
    session = _session_returning(_scalars_result(_AGREEMENT_TYPES))
    with pytest.raises(AppError) as exc_info:
        await cc.validate_contract_type(session, "not_a_real_type")
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "invalid_contract_type"


@pytest.mark.asyncio
async def test_validate_contract_type_rejects_non_agreement_kind() -> None:
    # "hipaa" exists in agreement_type but as kind='regime', not a selectable
    # contract type.
    session = _session_returning(_scalars_result(_AGREEMENT_TYPES))
    with pytest.raises(AppError):
        await cc.validate_contract_type(session, "hipaa")


# ── validate_party_role ──────────────────────────────────────────────────────


def test_validate_party_role_accepts_known_values() -> None:
    for role in ("vendor", "customer", "mutual"):
        cc.validate_party_role(role)  # should not raise


def test_validate_party_role_rejects_unknown_value() -> None:
    with pytest.raises(AppError) as exc_info:
        cc.validate_party_role("partner")
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "invalid_party_role"


# ── validate_context ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_validate_context_skips_when_no_dimensions_defined() -> None:
    session = _session_returning(_scalars_result([]))
    # Garbage values should pass through untouched when the table is empty.
    await cc.validate_context(session, {"region": "mars", "counterparty_tier": "nope"})


@pytest.mark.asyncio
async def test_validate_context_accepts_known_value() -> None:
    dims = [_dimension_row("region", {"us": {}, "eu": {}, "uk": {}, "other": {}})]
    session = _session_returning(_scalars_result(dims))
    await cc.validate_context(session, {"region": "eu"})  # should not raise


@pytest.mark.asyncio
async def test_validate_context_rejects_unknown_value_for_known_dimension() -> None:
    dims = [_dimension_row("region", {"us": {}, "eu": {}, "uk": {}, "other": {}})]
    session = _session_returning(_scalars_result(dims))
    with pytest.raises(AppError) as exc_info:
        await cc.validate_context(session, {"region": "mars"})
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "invalid_context_value"


@pytest.mark.asyncio
async def test_validate_context_passes_through_unknown_keys_leniently() -> None:
    # "region" is defined, "counterparty_tier" is not (not yet seeded) — the
    # latter should pass through without validation per task item 6.
    dims = [_dimension_row("region", {"us": {}, "eu": {}})]
    session = _session_returning(_scalars_result(dims))
    await cc.validate_context(session, {"region": "us", "counterparty_tier": "anything"})


@pytest.mark.asyncio
async def test_validate_context_validates_multi_enum_list_values() -> None:
    dims = [_dimension_row("regimes", {"hipaa": {}, "gdpr": {}}, value_type="multi_enum")]
    session = _session_returning(_scalars_result(dims))
    await cc.validate_context(session, {"regimes": ["hipaa"]})  # should not raise

    session = _session_returning(_scalars_result(dims))
    with pytest.raises(AppError):
        await cc.validate_context(session, {"regimes": ["hipaa", "ccpa"]})


@pytest.mark.asyncio
async def test_validate_context_ignores_raw_deal_value_key() -> None:
    dims = [_dimension_row("region", {"us": {}})]
    session = _session_returning(_scalars_result(dims))
    # "deal_value" is a raw number, not a dimension — must never be checked
    # against an "allowed values" set.
    await cc.validate_context(session, {"deal_value": 250_000})
