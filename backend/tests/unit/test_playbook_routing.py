"""Tests for the playbook resolution engine (task 4.2;
``playbook_plan.md`` section 5.1).

Covers: base + agreement + overlay merge, override by precedence,
``applies_when`` filtering, party-role selection, an unknown contract_type
still returning the baseline playbook (never zero rules), and deterministic
ordering.
"""

from __future__ import annotations

import contextlib
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.api.routes.playbooks import _get_session
from app.db.models.playbook import Playbook
from app.main import app
from app.schemas.playbook import ResolvedRule
from app.services.playbook.routing import (
    _match_with_missing_keys,
    _paper_scope_matches,
    _party_role_matches,
    matches,
    merge_rule_strictness,
    offerable_positions,
    resolve,
    resolve_pinned,
    rules_by_clause_type,
)

_ROUTING_MODULE = "app.services.playbook.routing"

# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


def _make_playbook(
    key: str,
    layer: str = "agreement",
    practice_area: str = "saas_msa",
    party_role: str = "vendor",
    paper_scope: str = "both",
    precedence: int = 20,
    status: str = "active",
    applies_when: dict | None = None,
    current_version_id: uuid.UUID | None = None,
    name: str | None = None,
) -> MagicMock:
    pb = MagicMock(spec=Playbook)
    pb.id = uuid.uuid4()
    pb.key = key
    pb.name = name or key
    pb.layer = layer
    pb.practice_area = practice_area
    pb.party_role = party_role
    pb.paper_scope = paper_scope
    pb.precedence = precedence
    pb.status = status
    pb.applies_when = applies_when
    pb.current_version_id = (
        current_version_id if current_version_id is not None else uuid.uuid4()
    )
    return pb


def _make_rule(
    rule_key: str,
    clause_type: str = "limitation_of_liability",
    playbook_id: uuid.UUID | None = None,
    playbook_version_id: uuid.UUID | None = None,
    risk_weight: float = 5.0,
    required: bool = False,
    applies_when: dict | None = None,
    preferred_text: str = "Standard language.",
) -> SimpleNamespace:
    """A plain object standing in for a ``PlaybookRule`` ORM instance with its
    six child lists already attached, as ``get_rules_with_children`` returns.

    *preferred_text* becomes the language of the rule's single rung-0
    ``preferred`` position. That is the only place a rule's preferred
    language lives since migration 015 dropped the legacy flat column.
    """
    rule_id = uuid.uuid4()
    return SimpleNamespace(
        id=rule_id,
        playbook_id=playbook_id or uuid.uuid4(),
        playbook_version_id=playbook_version_id or uuid.uuid4(),
        clause_type=clause_type,
        issue_id=None,
        rule_key=rule_key,
        title=rule_key,
        position_summary=None,
        risk_rationale=None,
        required=required,
        negotiable=True,
        risk_weight=risk_weight,
        default_zone="yellow",
        needs_human_judgment=False,
        judgment_note=None,
        applies_when=applies_when,
        detection_guidance=None,
        source_ref=None,
        authored_by=None,
        approved_by=None,
        last_reviewed_at=None,
        positions=[_make_preferred_position(rule_id, preferred_text)],
        parameters=[],
        red_lines=[],
        objections=[],
        dependencies=[],
        test_cases=[],
    )


def _make_preferred_position(rule_id: uuid.UUID, language: str) -> SimpleNamespace:
    now = datetime.now(UTC)
    return SimpleNamespace(
        id=uuid.uuid4(),
        rule_id=rule_id,
        kind="preferred",
        rung=0,
        label="Preferred",
        language=language,
        summary=None,
        zone="green",
        approver_role_id=None,
        conditions=None,
        give_get=None,
        internal_note=None,
        created_at=now,
        updated_at=now,
    )


def _make_version(version: str, playbook_id: uuid.UUID | None = None) -> SimpleNamespace:
    return SimpleNamespace(version=version, playbook_id=playbook_id)


class _RepoFixture:
    """Wires ``playbook_repo.list_playbooks`` / ``get_version`` /
    ``get_rules_with_children`` / ``get_playbook`` to a fixed scenario,
    keyed by playbook / version id, so ``resolve()`` and ``resolve_pinned()``
    can be exercised without a real session.
    """

    def __init__(self, playbooks: list[MagicMock]) -> None:
        self.playbooks = playbooks
        self.playbooks_by_id: dict[uuid.UUID, MagicMock] = {pb.id: pb for pb in playbooks}
        self.rules_by_version: dict[uuid.UUID, list[SimpleNamespace]] = {}
        self.version_by_id: dict[uuid.UUID, SimpleNamespace] = {}

    def add_rules(
        self,
        playbook: MagicMock,
        rules: list[SimpleNamespace],
        version: str,
        version_id: uuid.UUID | None = None,
    ) -> None:
        """Register *rules* under *version_id* (defaulting to the playbook's
        current version, as every pre-existing call site expects) so both
        ``get_rules_with_children`` and ``get_version`` can find them, and
        the version carries *playbook*'s id for ``resolve_pinned``'s lookup.
        """
        vid = version_id if version_id is not None else playbook.current_version_id
        self.rules_by_version[vid] = rules
        self.version_by_id[vid] = _make_version(version, playbook_id=playbook.id)

    async def _list_playbooks(self, _session: object) -> list[MagicMock]:
        return self.playbooks

    async def _get_version(self, _session: object, version_id: uuid.UUID) -> SimpleNamespace | None:
        return self.version_by_id.get(version_id)

    async def _get_playbook(self, _session: object, playbook_id: uuid.UUID) -> MagicMock | None:
        return self.playbooks_by_id.get(playbook_id)

    async def _get_rules_with_children(
        self, _session: object, version_id: uuid.UUID
    ) -> list[SimpleNamespace]:
        return self.rules_by_version.get(version_id, [])

    def __enter__(self) -> _RepoFixture:
        self._stack = contextlib.ExitStack()
        self._stack.enter_context(
            patch(f"{_ROUTING_MODULE}.playbook_repo.list_playbooks", new=self._list_playbooks)
        )
        self._stack.enter_context(
            patch(f"{_ROUTING_MODULE}.playbook_repo.get_version", new=self._get_version)
        )
        self._stack.enter_context(
            patch(f"{_ROUTING_MODULE}.playbook_repo.get_playbook", new=self._get_playbook)
        )
        self._stack.enter_context(
            patch(
                f"{_ROUTING_MODULE}.playbook_repo.get_rules_with_children",
                new=self._get_rules_with_children,
            )
        )
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._stack.close()


# ---------------------------------------------------------------------------
# matches() — pure predicate
# ---------------------------------------------------------------------------


def test_matches_none_condition_always_matches() -> None:
    assert matches(None, {}) is True
    assert matches(None, {"regimes": ["hipaa"]}) is True


def test_matches_empty_condition_always_matches() -> None:
    assert matches({}, {"anything": "value"}) is True


def test_matches_multi_value_context_intersects() -> None:
    assert matches({"regimes": ["hipaa"]}, {"regimes": ["hipaa", "gdpr"]}) is True
    assert matches({"regimes": ["hipaa"]}, {"regimes": ["gdpr"]}) is False


def test_matches_scalar_context_value() -> None:
    assert matches({"deal_value_band": ["mid", "enterprise"]}, {"deal_value_band": "mid"}) is True
    assert matches({"deal_value_band": ["mid"]}, {"deal_value_band": "standard"}) is False


def test_matches_missing_context_key_fails() -> None:
    assert matches({"deal_value_band": ["mid"]}, {}) is False


def test_matches_all_keys_must_match() -> None:
    condition = {"regimes": ["hipaa"], "region": ["us"]}
    assert matches(condition, {"regimes": ["hipaa"], "region": ["us"]}) is True
    assert matches(condition, {"regimes": ["hipaa"], "region": ["eu"]}) is False


def test_match_with_missing_keys_none_condition() -> None:
    assert _match_with_missing_keys(None, {}) == (True, [])


def test_match_with_missing_keys_present_and_matching() -> None:
    assert _match_with_missing_keys({"region": ["eu"]}, {"region": "eu"}) == (True, [])


def test_match_with_missing_keys_present_and_mismatched() -> None:
    assert _match_with_missing_keys({"region": ["eu"]}, {"region": "us"}) == (False, [])


def test_match_with_missing_keys_absent_key_keeps_match_true() -> None:
    ok, missing = _match_with_missing_keys({"region": ["eu"]}, {})
    assert ok is True
    assert missing == ["region"]


def test_match_with_missing_keys_null_value_counts_as_missing() -> None:
    ok, missing = _match_with_missing_keys({"region": ["eu"]}, {"region": None})
    assert ok is True
    assert missing == ["region"]


def test_match_with_missing_keys_mixed_missing_and_mismatched() -> None:
    """One key missing, another present-but-mismatched: the mismatch still
    drops the rule (ok=False), and the missing key is still reported."""
    condition = {"region": ["eu"], "deal_value_band": ["mid"]}
    ok, missing = _match_with_missing_keys(condition, {"deal_value_band": "high"})
    assert ok is False
    assert missing == ["region"]


def test_party_role_matches_wildcard_and_equality() -> None:
    assert _party_role_matches("mutual", "vendor") is True
    assert _party_role_matches("mutual", "customer") is True
    assert _party_role_matches("vendor", "vendor") is True
    assert _party_role_matches("vendor", "customer") is False


def test_paper_scope_matches_wildcard_and_equality() -> None:
    assert _paper_scope_matches("both", "own") is True
    assert _paper_scope_matches("both", "counterparty") is True
    assert _paper_scope_matches("own", "own") is True
    assert _paper_scope_matches("own", "counterparty") is False


# ---------------------------------------------------------------------------
# resolve() — base + agreement + overlay merge
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_merges_base_agreement_and_overlay() -> None:
    """Three distinct rule_keys, one per layer, all survive into the merge."""
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="baseline", precedence=10)
    agreement = _make_playbook(
        "halcyon-saas-msa-vendor", layer="agreement", practice_area="saas_msa", precedence=20
    )
    overlay = _make_playbook(
        "halcyon-hipaa-overlay",
        layer="overlay",
        practice_area="hipaa",
        precedence=30,
        applies_when={"regimes": ["hipaa"]},
    )

    fixture = _RepoFixture([base, agreement, overlay])
    fixture.add_rules(base, [_make_rule("notices.method", clause_type="notices")], "1.0")
    fixture.add_rules(
        agreement, [_make_rule("payment.payment_terms", clause_type="payment")], "1.0"
    )
    fixture.add_rules(
        overlay,
        [
            _make_rule(
                "breach_notification.notification_timeline",
                clause_type="breach_notification",
            )
        ],
        "1.0",
    )

    with fixture:
        result = await resolve(
            session=object(),
            contract_type="saas_msa",
            party_role="vendor",
            paper_origin="own",
            context={"regimes": ["hipaa"]},
        )

    rule_keys = {r.rule_key for r in result.rules}
    assert rule_keys == {
        "notices.method",
        "payment.payment_terms",
        "breach_notification.notification_timeline",
    }
    by_key = {r.rule_key: r for r in result.rules}
    assert by_key["notices.method"].source_playbook_name == "halcyon-baseline"
    assert by_key["payment.payment_terms"].source_playbook_name == "halcyon-saas-msa-vendor"
    assert by_key["breach_notification.notification_timeline"].source_version == "1.0"
    assert set(result.applied_playbook_keys) == {
        "halcyon-baseline",
        "halcyon-saas-msa-vendor",
        "halcyon-hipaa-overlay",
    }
    assert len(result.pinned_version_ids) == 3


# ---------------------------------------------------------------------------
# resolve() — override by precedence
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_overlay_overrides_agreement_overrides_base() -> None:
    """Same rule_key defined at all three layers — overlay (30) wins."""
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="baseline", precedence=10)
    agreement = _make_playbook(
        "halcyon-saas-msa-vendor", layer="agreement", practice_area="saas_msa", precedence=20
    )
    overlay = _make_playbook(
        "halcyon-hipaa-overlay",
        layer="overlay",
        practice_area="hipaa",
        precedence=30,
        applies_when={"regimes": ["hipaa"]},
    )

    fixture = _RepoFixture([base, agreement, overlay])
    fixture.add_rules(
        base,
        [_make_rule("breach_notification.notification_timeline", preferred_text="BASE")],
        "1.0",
    )
    fixture.add_rules(
        agreement,
        [_make_rule("breach_notification.notification_timeline", preferred_text="AGREEMENT")],
        "1.0",
    )
    fixture.add_rules(
        overlay,
        [_make_rule("breach_notification.notification_timeline", preferred_text="OVERLAY")],
        "1.0",
    )

    with fixture:
        result = await resolve(
            session=object(),
            contract_type="saas_msa",
            party_role="vendor",
            paper_origin="own",
            context={"regimes": ["hipaa"]},
        )

    assert len(result.rules) == 1
    assert result.rules[0].positions[0].language == "OVERLAY"
    assert result.rules[0].source_playbook_name == "halcyon-hipaa-overlay"


@pytest.mark.asyncio
async def test_resolve_agreement_overrides_base_without_overlay() -> None:
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="baseline", precedence=10)
    agreement = _make_playbook(
        "halcyon-saas-msa-vendor", layer="agreement", practice_area="saas_msa", precedence=20
    )

    fixture = _RepoFixture([base, agreement])
    fixture.add_rules(
        base, [_make_rule("governing_law.choice_of_law", preferred_text="BASE")], "1.0"
    )
    fixture.add_rules(
        agreement,
        [_make_rule("governing_law.choice_of_law", preferred_text="AGREEMENT")],
        "1.0",
    )

    with fixture:
        result = await resolve(
            session=object(),
            contract_type="saas_msa",
            party_role="vendor",
            paper_origin="own",
            context={},
        )

    assert len(result.rules) == 1
    assert result.rules[0].positions[0].language == "AGREEMENT"


# ---------------------------------------------------------------------------
# resolve() — applies_when filtering (rule level and overlay-selection level)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_drops_rule_whose_applies_when_does_not_match() -> None:
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="baseline", precedence=10)
    fixture = _RepoFixture([base])
    fixture.add_rules(
        base,
        [
            _make_rule("a.always", applies_when=None),
            _make_rule("a.eu_only", applies_when={"region": ["eu"]}),
        ],
        "1.0",
    )

    with fixture:
        result = await resolve(
            session=object(),
            contract_type="whatever",
            party_role="vendor",
            paper_origin="own",
            context={"region": "us"},
        )

    rule_keys = {r.rule_key for r in result.rules}
    assert rule_keys == {"a.always"}


@pytest.mark.asyncio
async def test_resolve_keeps_rule_and_notes_missing_context_key() -> None:
    """Task 2.1 / C9: a context key the rule names but the deal never
    supplied is unknown, not a mismatch — the rule must survive, with a
    ContextNotice recording exactly which key was missing."""
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="baseline", precedence=10)
    fixture = _RepoFixture([base])
    fixture.add_rules(
        base,
        [_make_rule("a.eu_only", applies_when={"region": ["eu"]})],
        "1.0",
    )

    with fixture:
        result = await resolve(
            session=object(),
            contract_type="whatever",
            party_role="vendor",
            paper_origin="own",
            context={},
        )

    rule_keys = {r.rule_key for r in result.rules}
    assert rule_keys == {"a.eu_only"}
    assert len(result.context_notices) == 1
    assert result.context_notices[0].rule_key == "a.eu_only"
    assert result.context_notices[0].missing_keys == ["region"]


@pytest.mark.asyncio
async def test_resolve_present_mismatched_key_still_drops_rule_no_notice() -> None:
    """A context key that IS present but does not satisfy the condition is a
    real mismatch, not an unknown — still drops the rule, and is not
    reported as a context notice (that's reserved for missing keys)."""
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="baseline", precedence=10)
    fixture = _RepoFixture([base])
    fixture.add_rules(
        base,
        [_make_rule("a.eu_only", applies_when={"region": ["eu"]})],
        "1.0",
    )

    with fixture:
        result = await resolve(
            session=object(),
            contract_type="whatever",
            party_role="vendor",
            paper_origin="own",
            context={"region": "us"},
        )

    rule_keys = {r.rule_key for r in result.rules}
    assert rule_keys == set()
    assert result.context_notices == []


@pytest.mark.asyncio
async def test_resolve_present_matching_key_no_notice() -> None:
    """A context key that is present and satisfies the condition matches
    normally, with no notice raised."""
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="baseline", precedence=10)
    fixture = _RepoFixture([base])
    fixture.add_rules(
        base,
        [_make_rule("a.eu_only", applies_when={"region": ["eu"]})],
        "1.0",
    )

    with fixture:
        result = await resolve(
            session=object(),
            contract_type="whatever",
            party_role="vendor",
            paper_origin="own",
            context={"region": "eu"},
        )

    rule_keys = {r.rule_key for r in result.rules}
    assert rule_keys == {"a.eu_only"}
    assert result.context_notices == []


@pytest.mark.asyncio
async def test_resolve_dropped_winner_is_not_backfilled_by_lower_precedence_rule() -> None:
    """Section 5.1: merge by rule_key (step 5) happens BEFORE the rule-level
    applies_when filter (step 6). When the highest-precedence playbook's rule
    for a key fails its applies_when, the key is dropped entirely — a
    lower-precedence playbook's rule with the same key must NOT fill the gap.
    """
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="baseline", precedence=10)
    agreement = _make_playbook(
        "halcyon-saas-msa-vendor", layer="agreement", practice_area="saas_msa", precedence=20
    )

    fixture = _RepoFixture([base, agreement])
    fixture.add_rules(
        base,
        [
            _make_rule("limitation_of_liability.cap", preferred_text="BASE"),
            _make_rule("notices.method", clause_type="notices", preferred_text="BASE NOTICES"),
        ],
        "1.0",
    )
    fixture.add_rules(
        agreement,
        [
            _make_rule(
                "limitation_of_liability.cap",
                preferred_text="AGREEMENT EU ONLY",
                applies_when={"region": ["eu"]},
            )
        ],
        "2.0",
    )

    with fixture:
        result = await resolve(
            session=object(),
            contract_type="saas_msa",
            party_role="vendor",
            paper_origin="own",
            context={"region": "us"},
        )

    rule_keys = {r.rule_key for r in result.rules}
    # No rule at all for the dropped key — specifically not the base version.
    assert "limitation_of_liability.cap" not in rule_keys
    assert all(r.positions[0].language != "BASE" for r in result.rules)
    # Unrelated base rules still come through.
    assert rule_keys == {"notices.method"}
    # Both playbooks were still selected and pinned.
    assert set(result.pinned_version_ids) == {
        base.current_version_id,
        agreement.current_version_id,
    }


@pytest.mark.asyncio
async def test_resolve_winner_with_matching_applies_when_still_overrides() -> None:
    """Control for the test above: same setup, but the context matches the
    higher-precedence rule's applies_when, so it wins normally."""
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="baseline", precedence=10)
    agreement = _make_playbook(
        "halcyon-saas-msa-vendor", layer="agreement", practice_area="saas_msa", precedence=20
    )

    fixture = _RepoFixture([base, agreement])
    fixture.add_rules(
        base, [_make_rule("limitation_of_liability.cap", preferred_text="BASE")], "1.0"
    )
    fixture.add_rules(
        agreement,
        [
            _make_rule(
                "limitation_of_liability.cap",
                preferred_text="AGREEMENT EU ONLY",
                applies_when={"region": ["eu"]},
            )
        ],
        "2.0",
    )

    with fixture:
        result = await resolve(
            session=object(),
            contract_type="saas_msa",
            party_role="vendor",
            paper_origin="own",
            context={"region": "eu"},
        )

    assert len(result.rules) == 1
    assert result.rules[0].positions[0].language == "AGREEMENT EU ONLY"
    assert result.rules[0].source_playbook_name == "halcyon-saas-msa-vendor"


@pytest.mark.asyncio
async def test_resolve_overlay_not_selected_when_applies_when_does_not_match() -> None:
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="baseline", precedence=10)
    overlay = _make_playbook(
        "halcyon-gdpr-overlay",
        layer="overlay",
        practice_area="gdpr",
        precedence=30,
        applies_when={"regimes": ["gdpr"]},
    )

    fixture = _RepoFixture([base, overlay])
    fixture.add_rules(base, [_make_rule("notices.method")], "1.0")
    fixture.add_rules(overlay, [_make_rule("data_transfers.transfer_mechanism")], "1.0")

    with fixture:
        result = await resolve(
            session=object(),
            contract_type="whatever",
            party_role="vendor",
            paper_origin="own",
            context={"regimes": ["hipaa"]},  # no gdpr
        )

    rule_keys = {r.rule_key for r in result.rules}
    assert rule_keys == {"notices.method"}
    assert "halcyon-gdpr-overlay" not in result.applied_playbook_keys


# ---------------------------------------------------------------------------
# resolve() — party-role selection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_agreement_playbook_filtered_by_party_role() -> None:
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="baseline", precedence=10)
    vendor_pb = _make_playbook(
        "halcyon-saas-msa-vendor",
        layer="agreement",
        practice_area="saas_msa",
        party_role="vendor",
        precedence=20,
    )
    customer_pb = _make_playbook(
        "halcyon-vendor-msa-customer",
        layer="agreement",
        practice_area="saas_msa",
        party_role="customer",
        precedence=20,
    )

    fixture = _RepoFixture([base, vendor_pb, customer_pb])
    fixture.add_rules(base, [], "1.0")
    fixture.add_rules(
        vendor_pb, [_make_rule("payment.payment_terms", preferred_text="VENDOR")], "1.0"
    )
    fixture.add_rules(
        customer_pb, [_make_rule("payment.payment_terms", preferred_text="CUSTOMER")], "1.0"
    )

    with fixture:
        result = await resolve(
            session=object(),
            contract_type="saas_msa",
            party_role="vendor",
            paper_origin="own",
            context={},
        )

    assert len(result.rules) == 1
    assert result.rules[0].positions[0].language == "VENDOR"
    assert "halcyon-vendor-msa-customer" not in result.applied_playbook_keys


@pytest.mark.asyncio
async def test_resolve_mutual_agreement_playbook_applies_to_any_party_role() -> None:
    mutual_pb = _make_playbook(
        "halcyon-mutual-nda",
        layer="agreement",
        practice_area="nda",
        party_role="mutual",
        precedence=20,
    )
    fixture = _RepoFixture([mutual_pb])
    fixture.add_rules(mutual_pb, [_make_rule("confidentiality.standard_of_care")], "1.0")

    with fixture:
        result_vendor = await resolve(object(), "nda", "vendor", "own", {})
        result_customer = await resolve(object(), "nda", "customer", "own", {})

    assert {r.rule_key for r in result_vendor.rules} == {"confidentiality.standard_of_care"}
    assert {r.rule_key for r in result_customer.rules} == {"confidentiality.standard_of_care"}


# ---------------------------------------------------------------------------
# resolve() — unknown contract_type still returns the baseline, not zero rules
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_unknown_contract_type_returns_baseline_only() -> None:
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="baseline", precedence=10)
    agreement = _make_playbook(
        "halcyon-saas-msa-vendor", layer="agreement", practice_area="saas_msa", precedence=20
    )

    fixture = _RepoFixture([base, agreement])
    fixture.add_rules(
        base,
        [_make_rule("notices.method"), _make_rule("amendment.written_amendment")],
        "1.0",
    )
    fixture.add_rules(agreement, [_make_rule("payment.payment_terms")], "1.0")

    with fixture:
        result = await resolve(
            session=object(),
            contract_type="some_unknown_type",
            party_role="vendor",
            paper_origin="own",
            context={},
        )

    assert len(result.rules) == 2
    rule_keys = {r.rule_key for r in result.rules}
    assert rule_keys == {"notices.method", "amendment.written_amendment"}
    assert result.applied_playbook_keys == ["halcyon-baseline"]


# ---------------------------------------------------------------------------
# resolve() — deterministic ordering
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_tie_break_by_playbook_key_not_insertion_order() -> None:
    """Two overlays share precedence; the alphabetically-first key wins,
    regardless of the order list_playbooks returns them in."""
    gdpr = _make_playbook(
        "halcyon-gdpr-overlay",
        layer="overlay",
        practice_area="gdpr",
        precedence=30,
        applies_when={"regimes": ["gdpr"]},
    )
    hipaa = _make_playbook(
        "halcyon-hipaa-overlay",
        layer="overlay",
        practice_area="hipaa",
        precedence=30,
        applies_when={"regimes": ["hipaa"]},
    )

    fixture = _RepoFixture([hipaa, gdpr])  # deliberately reversed vs. key order
    fixture.add_rules(
        hipaa,
        [_make_rule("breach_notification.notification_timeline", preferred_text="HIPAA")],
        "1.0",
    )
    fixture.add_rules(
        gdpr,
        [_make_rule("breach_notification.notification_timeline", preferred_text="GDPR")],
        "1.0",
    )

    with fixture:
        result = await resolve(
            object(), "whatever", "vendor", "own", {"regimes": ["hipaa", "gdpr"]}
        )

    # "halcyon-gdpr-overlay" < "halcyon-hipaa-overlay" alphabetically.
    assert result.rules[0].positions[0].language == "GDPR"


@pytest.mark.asyncio
async def test_resolve_output_order_independent_of_input_order() -> None:
    """Final rules list is sorted by rule_key, regardless of fetch order."""
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="baseline", precedence=10)
    fixture = _RepoFixture([base])
    fixture.add_rules(
        base,
        [
            _make_rule("z.last"),
            _make_rule("a.first"),
            _make_rule("m.middle"),
        ],
        "1.0",
    )

    with fixture:
        result = await resolve(object(), "whatever", "vendor", "own", {})

    assert [r.rule_key for r in result.rules] == ["a.first", "m.middle", "z.last"]


# ---------------------------------------------------------------------------
# rules_by_clause_type()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rules_by_clause_type_collapses_to_one_per_clause_type() -> None:
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="baseline", precedence=10)
    fixture = _RepoFixture([base])
    fixture.add_rules(
        base,
        [
            _make_rule("limitation_of_liability.cap_amount", clause_type="limitation_of_liability"),
            _make_rule(
                "limitation_of_liability.cap_carve_outs", clause_type="limitation_of_liability"
            ),
            _make_rule("payment.payment_terms", clause_type="payment"),
        ],
        "1.0",
    )

    with fixture:
        result = await resolve(object(), "whatever", "vendor", "own", {})

    by_clause_type = rules_by_clause_type(result)
    assert set(by_clause_type.keys()) == {"limitation_of_liability", "payment"}
    # Deterministic: the first rule_key alphabetically for the clause type.
    assert (
        by_clause_type["limitation_of_liability"].rule_key
        == "limitation_of_liability.cap_amount"
    )


# ---------------------------------------------------------------------------
# API-level /playbooks/resolve
# ---------------------------------------------------------------------------

mock_session = AsyncMock()


async def _routing_mock_session():
    yield mock_session


client = TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _patch_resolve_session():
    """Own the dependency override for the duration of each test in this file.

    Without this, test_playbooks_api.py's module-level override (same key)
    would shadow this file's mock_session, or vice versa.
    """
    prev = app.dependency_overrides.get(_get_session)
    app.dependency_overrides[_get_session] = _routing_mock_session
    yield
    if prev is None:
        app.dependency_overrides.pop(_get_session, None)
    else:
        app.dependency_overrides[_get_session] = prev


def test_resolve_route_passes_query_params_through() -> None:
    with patch(
        "app.api.routes.playbooks.resolve_playbooks",
        new=AsyncMock(return_value=_empty_resolve_response()),
    ) as mock_resolve:
        response = client.get(
            "/api/playbooks/resolve",
            params={
                "contract_type": "saas_msa",
                "party_role": "customer",
                "paper_origin": "counterparty",
                "context": json.dumps({"regimes": ["hipaa"]}),
            },
        )

    assert response.status_code == 200
    mock_resolve.assert_called_once_with(
        mock_session, "saas_msa", "customer", "counterparty", {"regimes": ["hipaa"]}
    )


def test_resolve_route_defaults_party_role_and_paper_origin() -> None:
    with patch(
        "app.api.routes.playbooks.resolve_playbooks",
        new=AsyncMock(return_value=_empty_resolve_response()),
    ) as mock_resolve:
        response = client.get("/api/playbooks/resolve", params={"contract_type": "nda"})

    assert response.status_code == 200
    mock_resolve.assert_called_once_with(mock_session, "nda", "vendor", "own", {})


def test_resolve_route_invalid_context_json_returns_400() -> None:
    response = client.get(
        "/api/playbooks/resolve",
        params={"contract_type": "nda", "context": "{not valid json"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_context"


def test_resolve_route_missing_contract_type_param() -> None:
    response = client.get("/api/playbooks/resolve")
    assert response.status_code == 422


def _empty_resolve_response():
    from app.schemas.playbook import ResolveResponse

    return ResolveResponse(
        contract_type="x",
        party_role="vendor",
        paper_origin="own",
        rules=[],
        pinned_version_ids=[],
        applied_playbook_keys=[],
    )


# ---------------------------------------------------------------------------
# Task 5.5: ResolvedRule is built from child tables only.
# ---------------------------------------------------------------------------


def test_resolved_rule_has_no_legacy_flat_fields() -> None:
    """``ResolvedRule`` (and ``RuleResponse``, which it extends) no longer
    expose the five legacy flat fields. Negotiating language is read from
    ``positions`` / ``red_lines``."""
    from app.schemas.playbook import ResolvedRule, RuleResponse

    for legacy in (
        "preferred_language",
        "acceptable_variations",
        "prohibited_terms",
        "fallback_language",
        "escalation_threshold",
    ):
        assert legacy not in ResolvedRule.model_fields
        assert legacy not in RuleResponse.model_fields
    assert issubclass(ResolvedRule, RuleResponse)
    for child in ("positions", "parameters", "red_lines", "objections", "dependencies",
                  "test_cases"):
        assert child in ResolvedRule.model_fields


def test_rule_parameter_field_key_survives_resolve_validation() -> None:
    """task 5.2 / X4: `RuleParameter.field_key` must flow through
    `ResolvedRule.model_validate(rule)` without any change to `resolve()`
    itself, since `ResolvedRule` builds its `parameters` list via pydantic's
    attribute-based `from_attributes` mapping over the ORM row's
    relationship."""
    from app.schemas.playbook import ResolvedRule

    now = datetime.now(UTC)
    param = SimpleNamespace(
        id=uuid.uuid4(),
        rule_id=uuid.uuid4(),
        key="cap_multiple_months",
        label="Cap (months)",
        value_type="number",
        unit="months",
        direction="lower_is_better",
        preferred_value=None,
        green_limit=12,
        yellow_limit=18,
        allowed_values=None,
        extraction_hint=None,
        context_overrides=None,
        field_key="liability_cap_months",
        created_at=now,
        updated_at=now,
    )
    rule = SimpleNamespace(
        id=uuid.uuid4(),
        playbook_id=uuid.uuid4(),
        playbook_version_id=uuid.uuid4(),
        clause_type="limitation_of_liability",
        issue_id=None,
        rule_key="limitation_of_liability.cap_amount",
        title=None,
        position_summary=None,
        risk_rationale=None,
        required=True,
        negotiable=None,
        risk_weight=5.0,
        default_zone="red",
        needs_human_judgment=None,
        judgment_note=None,
        applies_when=None,
        detection_guidance=None,
        source_ref=None,
        authored_by=None,
        approved_by=None,
        last_reviewed_at=None,
        positions=[],
        parameters=[param],
        red_lines=[],
        objections=[],
        dependencies=[],
        test_cases=[],
        source_playbook_id=uuid.uuid4(),
        source_playbook_name="base",
        source_version="1",
    )
    resolved = ResolvedRule.model_validate(rule)
    assert resolved.parameters[0].field_key == "liability_cap_months"


def test_rule_dependency_trigger_and_requirement_survive_resolve_validation() -> None:
    """task 6.3 / X4: `RuleDependency.trigger`/`.requirement` must flow
    through `ResolvedRule.model_validate(rule)` the same way `field_key`
    does for parameters -- no change needed in `resolve()` itself."""
    from app.schemas.playbook import ResolvedRule

    now = datetime.now(UTC)
    dependency = SimpleNamespace(
        id=uuid.uuid4(),
        rule_id=uuid.uuid4(),
        related_rule_key="limitation_of_liability.cap_amount",
        relation="requires",
        note="Carve-out only makes sense alongside a liability cap.",
        trigger={"zone_in": ["green", "yellow"]},
        requirement={"zone_not_in": ["red"], "addressed": True},
        created_at=now,
        updated_at=now,
    )
    rule = SimpleNamespace(
        id=uuid.uuid4(),
        playbook_id=uuid.uuid4(),
        playbook_version_id=uuid.uuid4(),
        clause_type="limitation_of_liability",
        issue_id=None,
        rule_key="limitation_of_liability.consequential_damages_exclusion",
        title=None,
        position_summary=None,
        risk_rationale=None,
        required=False,
        negotiable=None,
        risk_weight=3.0,
        default_zone="yellow",
        needs_human_judgment=None,
        judgment_note=None,
        applies_when=None,
        detection_guidance=None,
        source_ref=None,
        authored_by=None,
        approved_by=None,
        last_reviewed_at=None,
        positions=[],
        parameters=[],
        red_lines=[],
        objections=[],
        dependencies=[dependency],
        test_cases=[],
        source_playbook_id=uuid.uuid4(),
        source_playbook_name="base",
        source_version="1",
    )
    resolved = ResolvedRule.model_validate(rule)
    assert resolved.dependencies[0].trigger == {"zone_in": ["green", "yellow"]}
    assert resolved.dependencies[0].requirement == {"zone_not_in": ["red"], "addressed": True}


@pytest.mark.asyncio
async def test_resolve_carries_positions_and_red_lines_from_children() -> None:
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="saas_msa", precedence=10)
    rule = _make_rule("limitation_of_liability.cap_amount", preferred_text="Twelve months.")
    now = datetime.now(UTC)
    rule.red_lines = [
        SimpleNamespace(
            id=uuid.uuid4(), scope="rule", rule_id=rule.id, playbook_id=None,
            key="no-unlimited", description="No unlimited liability.",
            condition_type="phrase",
            condition={"any": ["unlimited liability"], "negation_guard": True},
            action="block", approver_role_id=None, rationale=None,
            created_at=now, updated_at=now,
        )
    ]
    fixture = _RepoFixture([base])
    fixture.add_rules(base, [rule], "1.0")

    with fixture:
        result = await resolve(
            session=object(), contract_type="saas_msa", party_role="vendor", paper_origin="own"
        )

    (resolved,) = result.rules
    assert [(p.kind, p.rung, p.language) for p in resolved.positions] == [
        ("preferred", 0, "Twelve months.")
    ]
    assert resolved.red_lines[0].condition == {
        "any": ["unlimited liability"], "negation_guard": True
    }
    assert "preferred_language" not in resolved.model_dump()


# ---------------------------------------------------------------------------
# rules_by_rule_key / rule_for_flag — per-flag ladder selection
# ---------------------------------------------------------------------------


def test_rule_for_flag_prefers_rule_key_over_clause_type() -> None:
    from app.services.playbook.routing import rule_for_flag

    a = SimpleNamespace(rule_key="lol.a", clause_type="lol")
    b = SimpleNamespace(rule_key="lol.b", clause_type="lol")
    by_key = {"lol.a": a, "lol.b": b}
    by_type = {"lol": a}
    assert rule_for_flag("lol.b", "lol", by_key, by_type) is b
    assert rule_for_flag(None, "lol", by_key, by_type) is a
    assert rule_for_flag("", "lol", by_key, by_type) is a
    # A rule_key that is not in the resolved set must NOT guess by clause type.
    assert rule_for_flag("lol.missing", "lol", by_key, by_type) is None


def test_rules_by_rule_key_indexes_every_rule() -> None:
    from app.services.playbook.routing import rules_by_rule_key

    a = SimpleNamespace(rule_key="lol.a", clause_type="lol")
    b = SimpleNamespace(rule_key="lol.b", clause_type="lol")
    resolved = SimpleNamespace(rules=[a, b])
    assert rules_by_rule_key(resolved) == {"lol.a": a, "lol.b": b}  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# merge_rule_strictness() — overlay stricter-or-equal guard (task 2.6 / N14)
# ---------------------------------------------------------------------------


def _winning(rule: SimpleNamespace, playbook_name: str = "winner-playbook") -> ResolvedRule:
    rule.source_playbook_id = uuid.uuid4()
    rule.source_playbook_name = playbook_name
    rule.source_version = "1.0"
    return ResolvedRule.model_validate(rule, from_attributes=True)


def _param(key: str, direction: str, green_limit: object, yellow_limit: object) -> SimpleNamespace:
    now = datetime.now(UTC)
    return SimpleNamespace(
        id=uuid.uuid4(),
        rule_id=uuid.uuid4(),
        key=key,
        label=key,
        value_type="number",
        unit=None,
        direction=direction,
        preferred_value=None,
        green_limit=green_limit,
        yellow_limit=yellow_limit,
        allowed_values=None,
        extraction_hint=None,
        context_overrides=None,
        created_at=now,
        updated_at=now,
    )


def test_merge_rule_strictness_noop_when_winning_already_stricter() -> None:
    winning = _winning(_make_rule("rk", required=True))
    winning.negotiable = False
    candidate = _make_rule("rk", required=False)
    candidate.negotiable = True
    merged, tightened = merge_rule_strictness(winning, candidate)
    assert tightened == []
    assert merged is winning


def test_merge_rule_strictness_more_red_lines_wins() -> None:
    winning = _winning(_make_rule("rk"))
    assert winning.red_lines == []
    candidate = _make_rule("rk")
    candidate.red_lines = [SimpleNamespace(key="rl1"), SimpleNamespace(key="rl2")]
    merged, tightened = merge_rule_strictness(winning, candidate)
    assert tightened == ["red_lines"]
    assert merged.red_lines == candidate.red_lines


def test_merge_rule_strictness_non_negotiable_candidate_wins() -> None:
    winning = _winning(_make_rule("rk"))
    winning.negotiable = True
    candidate = _make_rule("rk")
    candidate.negotiable = False
    merged, tightened = merge_rule_strictness(winning, candidate)
    assert tightened == ["negotiable"]
    assert merged.negotiable is False


def test_merge_rule_strictness_non_negotiable_strips_winning_fallbacks() -> None:
    """U7 (task 8.6): downgrading ``negotiable`` to False must not leave a
    now-non-negotiable rule with 'fallback' positions still on the ladder —
    there is nothing left to fall back to."""
    base_rule = _make_rule("rk")
    preferred = base_rule.positions[0]
    fallback = _make_preferred_position(base_rule.id, "Fallback language")
    fallback.kind = "fallback"
    fallback.rung = 1
    base_rule.positions = [preferred, fallback]
    winning = _winning(base_rule)
    winning.negotiable = True
    assert any(p.kind == "fallback" for p in winning.positions)

    candidate = _make_rule("rk")
    candidate.negotiable = False
    merged, tightened = merge_rule_strictness(winning, candidate)

    assert "negotiable" in tightened
    assert "positions" in tightened
    assert merged.negotiable is False
    assert [p.kind for p in merged.positions] == ["preferred"]


def test_merge_rule_strictness_non_negotiable_candidate_no_fallbacks_on_winning() -> None:
    """When *winning* already has no 'fallback' positions, downgrading
    negotiable must not spuriously report a 'positions' change."""
    winning = _winning(_make_rule("rk"))
    winning.negotiable = True
    candidate = _make_rule("rk")
    candidate.negotiable = False
    merged, tightened = merge_rule_strictness(winning, candidate)
    assert tightened == ["negotiable"]
    assert "positions" not in tightened


def test_merge_rule_strictness_required_candidate_wins() -> None:
    winning = _winning(_make_rule("rk", required=False))
    candidate = _make_rule("rk", required=True)
    merged, tightened = merge_rule_strictness(winning, candidate)
    assert tightened == ["required"]
    assert merged.required is True


def test_merge_rule_strictness_higher_zone_rank_wins() -> None:
    winning = _winning(_make_rule("rk"))
    winning.default_zone = "green"
    candidate = _make_rule("rk")
    candidate.default_zone = "red"
    merged, tightened = merge_rule_strictness(winning, candidate)
    assert tightened == ["default_zone"]
    assert merged.default_zone == "red"


def test_merge_rule_strictness_unset_candidate_zone_is_not_looser() -> None:
    """An unset/unrecognised default_zone on the *candidate* is treated as
    the strictest (red) by the same fail-safe convention the evaluator
    itself uses — it must never be read as "candidate has no opinion"."""
    winning = _winning(_make_rule("rk"))
    winning.default_zone = "red"
    candidate = _make_rule("rk")
    candidate.default_zone = None
    merged, tightened = merge_rule_strictness(winning, candidate)
    assert tightened == []
    assert merged is winning


def test_merge_rule_strictness_parameter_limit_lower_is_better() -> None:
    base_rule = _make_rule("rk")
    base_rule.parameters = [
        _param("cap_months", "lower_is_better", green_limit=24, yellow_limit=36)
    ]
    winning = _winning(base_rule)
    candidate = _make_rule("rk")
    candidate.parameters = [
        _param("cap_months", "lower_is_better", green_limit=12, yellow_limit=36)
    ]
    merged, tightened = merge_rule_strictness(winning, candidate)
    assert tightened == ["parameters"]
    assert merged.parameters[0].green_limit == 12
    assert merged.parameters[0].yellow_limit == 36


def test_merge_rule_strictness_parameter_limit_higher_is_better() -> None:
    base_rule = _make_rule("rk")
    base_rule.parameters = [
        _param("notice_days", "higher_is_better", green_limit=30, yellow_limit=15)
    ]
    winning = _winning(base_rule)
    candidate = _make_rule("rk")
    candidate.parameters = [
        _param("notice_days", "higher_is_better", green_limit=45, yellow_limit=15)
    ]
    merged, tightened = merge_rule_strictness(winning, candidate)
    assert tightened == ["parameters"]
    assert merged.parameters[0].green_limit == 45


def test_merge_rule_strictness_missing_limit_on_winning_adopts_candidates() -> None:
    base_rule = _make_rule("rk")
    base_rule.parameters = [
        _param("cap_months", "lower_is_better", green_limit=None, yellow_limit=36)
    ]
    winning = _winning(base_rule)
    candidate = _make_rule("rk")
    candidate.parameters = [
        _param("cap_months", "lower_is_better", green_limit=12, yellow_limit=36)
    ]
    merged, tightened = merge_rule_strictness(winning, candidate)
    assert tightened == ["parameters"]
    assert merged.parameters[0].green_limit == 12


def test_merge_rule_strictness_non_numeric_limit_left_alone() -> None:
    base_rule = _make_rule("rk")
    base_rule.parameters = [
        _param("term", "lower_is_better", green_limit="annual", yellow_limit=None)
    ]
    winning = _winning(base_rule)
    candidate = _make_rule("rk")
    candidate.parameters = [
        _param("term", "lower_is_better", green_limit="monthly", yellow_limit=None)
    ]
    merged, tightened = merge_rule_strictness(winning, candidate)
    assert tightened == []
    assert merged is winning


@pytest.mark.asyncio
async def test_resolve_overlay_looser_than_baseline_is_tightened() -> None:
    """An overlay repeating a baseline rule_key without repeating its red
    lines must not silently drop those red lines from the merged result."""
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="baseline", precedence=10)
    overlay = _make_playbook(
        "halcyon-hipaa-overlay",
        layer="overlay",
        practice_area="hipaa",
        precedence=30,
        applies_when={"regimes": ["hipaa"]},
    )

    base_rule = _make_rule("security.safeguards", required=True)
    base_rule.red_lines = [SimpleNamespace(key="no_waiver_of_liability")]
    overlay_rule = _make_rule("security.safeguards", required=False)

    fixture = _RepoFixture([base, overlay])
    fixture.add_rules(base, [base_rule], "1.0")
    fixture.add_rules(overlay, [overlay_rule], "1.0")

    with fixture:
        result = await resolve(
            session=object(),
            contract_type="saas_msa",
            party_role="vendor",
            paper_origin="own",
            context={"regimes": ["hipaa"]},
        )

    assert len(result.rules) == 1
    rule = result.rules[0]
    assert rule.source_playbook_name == "halcyon-hipaa-overlay"
    assert rule.required is True
    assert [rl.key for rl in rule.red_lines] == ["no_waiver_of_liability"]


# ---------------------------------------------------------------------------
# resolve_pinned() — task 8.1 / U5
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_pinned_ignores_newer_published_version() -> None:
    """A playbook's ``current_version_id`` has since moved on to a newer
    published version; ``resolve_pinned`` must still resolve against the
    exact (older) version id it was given, not the playbook's current one.
    """
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="baseline", precedence=10)
    newer_version_id = base.current_version_id
    older_version_id = uuid.uuid4()

    fixture = _RepoFixture([base])
    fixture.add_rules(base, [_make_rule("a.x", preferred_text="NEW")], "2.0")
    fixture.add_rules(
        base, [_make_rule("a.x", preferred_text="OLD")], "1.0", version_id=older_version_id
    )

    with fixture:
        result = await resolve_pinned(session=object(), version_ids=[older_version_id], context={})

    assert result.pinned_version_ids == [older_version_id]
    assert newer_version_id not in result.pinned_version_ids
    assert len(result.rules) == 1
    assert result.rules[0].positions[0].language == "OLD"
    assert result.rules[0].source_version == "1.0"
    assert result.rules[0].source_playbook_name == "halcyon-baseline"


@pytest.mark.asyncio
async def test_resolve_pinned_merges_across_given_versions_by_precedence() -> None:
    """Same claim-then-filter merge as ``resolve()``: the higher-precedence
    pinned version's rule wins a shared ``rule_key``."""
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="baseline", precedence=10)
    agreement = _make_playbook(
        "halcyon-saas-msa-vendor", layer="agreement", practice_area="saas_msa", precedence=20
    )

    fixture = _RepoFixture([base, agreement])
    fixture.add_rules(base, [_make_rule("shared.key", preferred_text="BASE")], "1.0")
    fixture.add_rules(agreement, [_make_rule("shared.key", preferred_text="AGREEMENT")], "1.0")

    with fixture:
        result = await resolve_pinned(
            session=object(),
            version_ids=[base.current_version_id, agreement.current_version_id],
            context={},
        )

    assert len(result.rules) == 1
    assert result.rules[0].positions[0].language == "AGREEMENT"
    assert set(result.pinned_version_ids) == {base.current_version_id, agreement.current_version_id}


@pytest.mark.asyncio
async def test_resolve_pinned_unknown_version_id_skipped() -> None:
    base = _make_playbook("halcyon-baseline", layer="base", practice_area="baseline", precedence=10)
    fixture = _RepoFixture([base])
    fixture.add_rules(base, [_make_rule("a.x")], "1.0")

    with fixture:
        result = await resolve_pinned(session=object(), version_ids=[uuid.uuid4()], context={})

    assert result.rules == []
    assert result.pinned_version_ids == []
    assert result.contract_type == ""
    assert result.party_role == ""
    assert result.paper_origin == ""


# ---------------------------------------------------------------------------
# offerable_positions() — task 8.1 / U5
# ---------------------------------------------------------------------------


def test_offerable_positions_none_rule_returns_empty() -> None:
    assert offerable_positions(None, {}) == []


def test_offerable_positions_reports_missing_keys() -> None:
    """A fallback position's ``conditions`` names a context key the deal
    never supplied: it is still offerable (fail-closed), but the missing
    key is reported so the caller can flag it for human review."""
    rule = _make_rule("a.x")
    preferred = rule.positions[0]
    fallback = _make_preferred_position(rule.id, "Fallback language")
    fallback.kind = "fallback"
    fallback.rung = 1
    fallback.conditions = {"region": ["eu"]}
    rule.positions = [preferred, fallback]

    result = offerable_positions(rule, {})

    assert [entry[0] for entry in result] == [preferred, fallback]
    assert result[0][1] == []
    assert result[1][1] == ["region"]


def test_offerable_positions_excludes_present_but_mismatched_condition() -> None:
    rule = _make_rule("a.x")
    fallback = _make_preferred_position(rule.id, "Fallback language")
    fallback.kind = "fallback"
    fallback.rung = 1
    fallback.conditions = {"region": ["eu"]}
    rule.positions = [fallback]

    result = offerable_positions(rule, {"region": "us"})

    assert result == []
