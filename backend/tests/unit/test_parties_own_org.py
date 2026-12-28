"""Unit tests for own-org matching in
``app/services/document_processing/parties.py`` (task 1.3, R4 fix item 2;
U8; D7's "never silently infer" rule).

No database, no network — ``assign_roles`` is pure.
"""

from __future__ import annotations

from app.services.document_processing.parties import assign_roles
from app.services.document_processing.types import PartyDraft


def _party(name: str) -> PartyDraft:
    return PartyDraft(name=name, role_label=None, entity_type=None, jurisdiction=None, address=None)


# ---------------------------------------------------------------------------
# Word-bounded matching: "Halcyon Capital" must not match "Halcyon".
# ---------------------------------------------------------------------------


def test_halcyon_capital_does_not_match_halcyon() -> None:
    parties = [_party("Halcyon Capital LLC"), _party("Northwind Retail Group LLC")]
    result, warnings = assign_roles(parties, ["Halcyon"])

    # No word-bounded match for "Halcyon Capital LLC" against "Halcyon" (the
    # pre-fix `startswith` test without a boundary space would wrongly match
    # this), so every party stays "other" and the contract is unresolved.
    assert all(p.role == "other" for p in result)
    assert "own_org_not_found" in warnings


def test_exact_name_match_assigns_own() -> None:
    parties = [_party("Halcyon"), _party("Northwind Retail Group LLC")]
    result, warnings = assign_roles(parties, ["Halcyon"])

    by_name = {p.name: p.role for p in result}
    assert by_name["Halcyon"] == "own"
    assert by_name["Northwind Retail Group LLC"] == "counterparty"
    assert "own_org_not_found" not in warnings


def test_word_bounded_prefix_match_assigns_own() -> None:
    parties = [_party("Halcyon Systems, Inc."), _party("Northwind Retail Group LLC")]
    result, warnings = assign_roles(parties, ["Halcyon Systems"])

    by_name = {p.name: p.role for p in result}
    assert by_name["Halcyon Systems, Inc."] == "own"
    assert by_name["Northwind Retail Group LLC"] == "counterparty"
    assert "own_org_not_found" not in warnings


# ---------------------------------------------------------------------------
# Aliases are accepted the same way as legal names (the caller — ingest.py
# via org_profile_repo.effective_own_names — flattens both into one list).
# ---------------------------------------------------------------------------


def test_alias_hit_assigns_own() -> None:
    parties = [_party("Halcyon Care Ireland Ltd"), _party("Northwind Retail Group LLC")]
    # "Halcyon Care Ireland Ltd" is an alias alongside the legal name.
    result, warnings = assign_roles(parties, ["Halcyon Systems", "Halcyon Care Ireland Ltd"])

    by_name = {p.name: p.role for p in result}
    assert by_name["Halcyon Care Ireland Ltd"] == "own"
    assert by_name["Northwind Retail Group LLC"] == "counterparty"
    assert "own_org_not_found" not in warnings


def test_alias_word_boundary_still_applies() -> None:
    # The alias "Halcyon" must not match "Halcyon Capital LLC", a different
    # entity that merely shares a first word.
    parties = [_party("Halcyon Capital LLC")]
    result, warnings = assign_roles(parties, ["Halcyon Systems", "Halcyon"])

    assert all(p.role == "other" for p in result)
    assert "own_org_not_found" in warnings


# ---------------------------------------------------------------------------
# No match -> unassigned + warning, never a silent guess (D7).
# ---------------------------------------------------------------------------


def test_no_match_leaves_everyone_other_and_warns_no_silent_assignment() -> None:
    parties = [_party("Acme Corp"), _party("Beta LLC")]
    result, warnings = assign_roles(parties, ["Halcyon Systems"])

    assert all(p.role == "other" for p in result)
    assert "own_org_not_found" in warnings
    # No role was silently inferred for either party.
    assert {p.role for p in result} == {"other"}


def test_empty_own_org_names_warns_not_configured_and_assigns_nothing() -> None:
    parties = [_party("Acme Corp"), _party("Beta LLC")]
    result, warnings = assign_roles(parties, [])

    assert all(p.role == "other" for p in result)
    assert warnings == ["own_org_not_configured"]


def test_close_but_not_matching_name_is_reported_not_assigned() -> None:
    # "Halcyon Systms" (typo, token_sort_ratio ~97 against "Halcyon Systems")
    # is a close fuzzy match but does not satisfy the word-bounded
    # exact/prefix test, so it must never be auto-assigned "own" -- only
    # reported as a candidate.
    parties = [_party("Halcyon Systms")]
    result, warnings = assign_roles(parties, ["Halcyon Systems"])

    assert all(p.role == "other" for p in result)
    assert "own_org_not_found" in warnings
    assert any(w.startswith("own_org_fuzzy_candidate:") for w in warnings)
    # Still never assigned, regardless of the fuzzy candidate being reported.
    assert all(p.role != "own" for p in result)


def test_unrelated_name_produces_no_fuzzy_candidate_noise() -> None:
    parties = [_party("Totally Different Entity Ltd")]
    _result, warnings = assign_roles(parties, ["Halcyon Systems"])

    assert not any(w.startswith("own_org_fuzzy_candidate:") for w in warnings)


# ---------------------------------------------------------------------------
# Only-own-org-parties -> no_counterparty warning (unchanged behaviour).
# ---------------------------------------------------------------------------


def test_only_own_org_party_warns_no_counterparty() -> None:
    parties = [_party("Halcyon Systems, Inc.")]
    result, warnings = assign_roles(parties, ["Halcyon Systems"])

    assert result[0].role == "own"
    assert "no_counterparty" in warnings
