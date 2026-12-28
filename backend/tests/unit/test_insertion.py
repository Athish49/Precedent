"""Tests for task 9.7's N6 insertion builder.

Two layers:

1. Direct, no-DB unit tests of ``app.services.redline.insertion`` itself
   (anchor resolution, numbering, party-name substitution, the single
   insert ``Change``) -- real logic, synthetic clause objects only.
2. Tests of ``generate.py``'s allowlist-gated call-out, with
   ``insertion_gate.evaluate_insertion_gate``/``insertion.build_insertion``
   mocked at their call sites -- per the task spec, this task's job is to
   confirm the *wiring* (empty allowlist -> never called; gate "append" ->
   never an insert; `unverified_missing` -> never reached at all; gate
   "insert" -> a real `clause_id=NULL` redline with one insert `Change`),
   not to re-verify the gate's own five conditions (task 9.6's own test
   file, ``test_insertion_gate.py``, already does that).
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.diff.differ import Change
from app.schemas.analysis import FlagDTO
from app.services.redline import insertion
from app.services.redline.generate import generate_for_flags
from app.services.redline.insertion_gate import GateDecision

_MODULE = "app.services.redline.generate"


# ---------------------------------------------------------------------------
# Synthetic clause/rule helpers (no ORM, no DB)
# ---------------------------------------------------------------------------


def _clause(
    *,
    clause_id: uuid.UUID | None = None,
    level: int = 1,
    clause_type: str,
    section_number: str | None,
    title: str | None = None,
    heading_text: str | None = None,
    char_start: int = 0,
    char_end: int = 100,
    ordinal: int = 0,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=clause_id or uuid.uuid4(),
        level=level,
        clause_type=clause_type,
        section_number=section_number,
        title=title,
        heading_text=heading_text,
        char_start=char_start,
        char_end=char_end,
        ordinal=ordinal,
    )


def _position(language: str, *, kind: str = "preferred", rung: int = 0) -> SimpleNamespace:
    return SimpleNamespace(kind=kind, rung=rung, language=language)


def _rule(rule_key: str, language: str) -> SimpleNamespace:
    return SimpleNamespace(rule_key=rule_key, positions=[_position(language)])


_FAMILY_SORT_ORDER = {
    "notices": 120,
    "entire_agreement": 130,
    "amendment": 140,
    "data_protection": 150,
    "other": 290,
}


# ---------------------------------------------------------------------------
# resolve_anchor
# ---------------------------------------------------------------------------


def test_anchor_after_last_clause_of_adjacent_family() -> None:
    """The nearest *present* preceding family (by sort_order) wins, and
    "last" means the clause with the highest char_end among that family's
    (possibly several) level-1 clauses."""
    notices_1 = _clause(clause_type="notices", section_number="12", char_end=500, ordinal=11)
    notices_2 = _clause(clause_type="notices", section_number="13", char_end=700, ordinal=12)
    other = _clause(clause_type="other", section_number="14", char_end=900, ordinal=13)
    clauses = [notices_1, notices_2, other]

    anchor = insertion.resolve_anchor("entire_agreement", clauses, _FAMILY_SORT_ORDER)

    assert anchor is not None
    assert anchor.kind == "adjacent_family"
    assert anchor.clause is notices_2  # the later of the two notices clauses
    assert anchor.section_number == "15"  # next top-level number, max(14)+1


def test_anchor_falls_back_to_before_signature_block() -> None:
    """No family precedes the missing one in taxonomy order (none present
    at all) -- falls back to the signature block."""
    sig = _clause(clause_type="signature_block", section_number=None, char_end=900, ordinal=20)
    other = _clause(clause_type="other", section_number="5", char_end=400, ordinal=5)
    clauses = [other, sig]

    # "amendment"'s only present preceding family would be "notices"/
    # "entire_agreement" (absent) or "other" -- "other"'s own sort_order
    # (290) is *after* amendment's (140), so nothing precedes it here.
    anchor = insertion.resolve_anchor("amendment", clauses, _FAMILY_SORT_ORDER)

    assert anchor is not None
    assert anchor.kind == "before_signature_block"
    assert anchor.clause is sig
    assert anchor.section_number == "6"


def test_anchor_falls_back_to_after_general_with_sub_level_number() -> None:
    """No adjacent family and no signature_block -- falls back to a
    level-1 "General ..." heading, numbering the new clause as a child of
    it (N.(last+1)), never as a new top-level section."""
    general = _clause(
        clause_type="other",
        section_number="9",
        title="General Provisions",
        char_end=600,
        ordinal=9,
    )
    general_child = _clause(
        level=2, clause_type="notices", section_number="9.3", char_end=580, ordinal=10
    )
    clauses = [general, general_child]

    anchor = insertion.resolve_anchor("amendment", clauses, _FAMILY_SORT_ORDER)

    assert anchor is not None
    assert anchor.kind == "after_general"
    assert anchor.clause is general
    assert anchor.section_number == "9.4"  # last child (9.3) + 1


def test_anchor_after_general_starts_at_one_with_no_existing_children() -> None:
    general = _clause(
        clause_type="other", section_number="9", title="General", char_end=600, ordinal=9
    )
    anchor = insertion.resolve_anchor("amendment", [general], _FAMILY_SORT_ORDER)
    assert anchor is not None
    assert anchor.section_number == "9.1"


def test_anchor_none_when_nothing_matches() -> None:
    """No adjacent family, no signature_block, no General heading --
    fail-safe ``None``, never a guess (ground rule 6)."""
    other = _clause(clause_type="other", section_number="2", char_end=300, ordinal=2)
    anchor = insertion.resolve_anchor("amendment", [other], _FAMILY_SORT_ORDER)
    assert anchor is None


def test_anchor_none_when_ambiguous_general_heading() -> None:
    """More than one heading matches "general" -- resolves to None rather
    than guessing which one, mirroring insertion_gate's own
    ambiguous-heading-match fail-safe."""
    g1 = _clause(clause_type="other", section_number="9", title="General Provisions", char_end=500)
    g2 = _clause(clause_type="other", section_number="15", title="General Terms", char_end=900)
    anchor = insertion.resolve_anchor("amendment", [g1, g2], _FAMILY_SORT_ORDER)
    assert anchor is None


def test_anchor_none_when_no_numeric_sections_exist_at_all() -> None:
    """A document with no parseable top-level numbering at all gives no
    safe "next top-level number" to extend -- fail-safe None rather than
    guessing "1"."""
    notices = _clause(clause_type="notices", section_number=None, char_end=500)
    clauses = [notices]
    anchor = insertion.resolve_anchor("entire_agreement", clauses, _FAMILY_SORT_ORDER)
    assert anchor is None


# ---------------------------------------------------------------------------
# substitute_party_names
# ---------------------------------------------------------------------------


def test_substitute_party_names_vendor_direction() -> None:
    text = "Vendor shall notify Customer within 30 days."
    out = insertion.substitute_party_names(text, "vendor", "Halcyon", "Acme Corp")
    assert out == "Halcyon shall notify Acme Corp within 30 days."


def test_substitute_party_names_customer_direction_inverts() -> None:
    text = "The Customer shall notify the Supplier."
    out = insertion.substitute_party_names(text, "customer", "Acme Corp", "Halcyon")
    assert out == "The Acme Corp shall notify the Halcyon."


def test_substitute_party_names_preserves_case_shape() -> None:
    text = "VENDOR agrees. Vendor also agrees."
    out = insertion.substitute_party_names(text, "vendor", "halcyon", None)
    assert out == "HALCYON agrees. Halcyon also agrees."


def test_substitute_party_names_mutual_is_noop() -> None:
    text = "Vendor shall notify Customer."
    assert insertion.substitute_party_names(text, "mutual", "Halcyon", "Acme") == text
    assert insertion.substitute_party_names(text, None, "Halcyon", "Acme") == text


def test_substitute_party_names_missing_label_leaves_word_untouched() -> None:
    text = "Vendor shall notify Customer."
    out = insertion.substitute_party_names(text, "vendor", None, "Acme")
    assert out == "Vendor shall notify Acme."


# ---------------------------------------------------------------------------
# build_insertion
# ---------------------------------------------------------------------------


def test_build_insertion_single_rung0_text_and_single_insert_change() -> None:
    notices = _clause(clause_type="notices", section_number="12", char_end=500)
    rules_by_key = {
        "amendment.written_amendment": _rule(
            "amendment.written_amendment",
            "No amendment is effective unless in writing and signed by Vendor and Customer.",
        )
    }

    built = insertion.build_insertion(
        family="amendment",
        required_rule_keys=["amendment.written_amendment"],
        rules_by_key=rules_by_key,
        clauses=[notices],
        family_sort_order=_FAMILY_SORT_ORDER,
        family_name="Amendment",
        party_role="vendor",
        own_role_label="Halcyon",
        counterparty_role_label="Acme Corp",
    )

    assert built is not None
    assert built.section_number == "13"
    assert built.anchor_kind == "adjacent_family"
    assert built.rule_keys_used == ("amendment.written_amendment",)
    assert "Halcyon" in built.text and "Acme Corp" in built.text
    assert built.text.startswith("13. AMENDMENT")

    assert isinstance(built.change, Change)
    assert built.change.op == "insert"
    assert built.change.text == built.text
    assert built.change.old_start == -1 and built.change.old_end == -1
    assert built.change.new_start == 0 and built.change.new_end == len(built.text)


def test_build_insertion_orders_multiple_rule_keys_lexicographically() -> None:
    notices = _clause(clause_type="notices", section_number="12", char_end=500)
    rules_by_key = {
        "amendment.b_rule": _rule("amendment.b_rule", "B text."),
        "amendment.a_rule": _rule("amendment.a_rule", "A text."),
    }
    built = insertion.build_insertion(
        family="amendment",
        required_rule_keys=["amendment.b_rule", "amendment.a_rule"],
        rules_by_key=rules_by_key,
        clauses=[notices],
        family_sort_order=_FAMILY_SORT_ORDER,
    )
    assert built is not None
    assert built.rule_keys_used == ("amendment.a_rule", "amendment.b_rule")
    assert built.text.index("A text.") < built.text.index("B text.")


def test_build_insertion_none_when_no_anchor() -> None:
    other = _clause(clause_type="other", section_number="2", char_end=300)
    rules_by_key = {"amendment.written_amendment": _rule("amendment.written_amendment", "Text.")}
    built = insertion.build_insertion(
        family="amendment",
        required_rule_keys=["amendment.written_amendment"],
        rules_by_key=rules_by_key,
        clauses=[other],
        family_sort_order=_FAMILY_SORT_ORDER,
    )
    assert built is None


def test_build_insertion_none_when_no_rule_has_rung0_language() -> None:
    notices = _clause(clause_type="notices", section_number="12", char_end=500)
    rules_by_key: dict = {}  # no rule resolves at all
    built = insertion.build_insertion(
        family="amendment",
        required_rule_keys=["amendment.written_amendment"],
        rules_by_key=rules_by_key,
        clauses=[notices],
        family_sort_order=_FAMILY_SORT_ORDER,
    )
    assert built is None


# ---------------------------------------------------------------------------
# generate.py's allowlist-gated call-out
# ---------------------------------------------------------------------------


def _missing_flag(
    contract_id: uuid.UUID,
    *,
    flag_type: str = "missing",
    zone: str = "red",
    family: str = "amendment",
    required_rule_keys: list[str] | None = None,
    rule_key: str | None = "amendment.written_amendment",
) -> FlagDTO:
    return FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=None,
        flag_type=flag_type,
        severity="high" if zone == "red" else "medium",
        source="deterministic",
        char_start=None,
        char_end=None,
        detail={"required_rule_keys": required_rule_keys or ["amendment.written_amendment"]},
        matched_rule_id=None,
        rule_key=rule_key,
        zone=zone,
        clause_type=family,
        created_at=datetime.now(UTC),
    )


def _make_contract(contract_id: uuid.UUID) -> MagicMock:
    c = MagicMock()
    c.id = contract_id
    c.contract_type = "msa"
    c.counterparty_id = uuid.uuid4()
    c.party_role = "vendor"
    c.paper_origin = "own"
    c.context = None
    c.current_version_id = None
    return c


def _settings(families: list[str]) -> SimpleNamespace:
    return SimpleNamespace(redline_insertion_families=families)


@asynccontextmanager
async def _nested_transaction():
    """No-op stand-in for ``AsyncSession.begin_nested()``'s real async
    context manager -- see ``test_generate.py``'s identical helper for why
    a bare ``AsyncMock()`` session can't be used with
    ``async with session.begin_nested():`` directly."""
    yield


def _make_session() -> AsyncMock:
    session = AsyncMock()
    session.begin_nested = MagicMock(side_effect=_nested_transaction)
    return session


async def _run(contract, flags, *, families: list[str]):
    with (
        patch(f"{_MODULE}.get_settings", return_value=_settings(families)),
        patch(
            f"{_MODULE}.derive_party_role_detail",
            new=AsyncMock(return_value=("vendor", False, None)),
        ),
        patch(f"{_MODULE}.get_own_party_role_label", new=AsyncMock(return_value="Halcyon")),
        patch(f"{_MODULE}.get_counterparty_role_label", new=AsyncMock(return_value="Acme Corp")),
        patch(
            f"{_MODULE}.routing.resolve_pinned",
            new=AsyncMock(
                return_value=SimpleNamespace(rules=[], pinned_version_ids=[], context_notices=[])
            ),
        ),
        patch(f"{_MODULE}.clause_repo.get_clauses_for_contract", new=AsyncMock(return_value=[])),
        patch(
            f"{_MODULE}.taxonomy_repo.list_clause_families", new=AsyncMock(return_value=[])
        ) as list_families_mock,
        patch("app.services.redline.insertion_gate.evaluate_insertion_gate") as gate_mock,
        patch("app.services.redline.insertion.build_insertion") as build_mock,
    ):
        session = _make_session()
        result = await generate_for_flags(
            session, contract, flags, "balanced", analysis_run_id=None
        )
    return result, list_families_mock, gate_mock, build_mock


@pytest.mark.asyncio
async def test_empty_allowlist_never_calls_the_builder() -> None:
    """The single most important regression-safety property: with today's
    real config (an empty allowlist), generate_for_flags must not call
    the gate, the builder, or even look up the clause_family table --
    this whole code path is dead on the live pipeline."""
    contract_id = uuid.uuid4()
    contract = _make_contract(contract_id)
    flag = _missing_flag(contract_id)

    result, list_families_mock, gate_mock, build_mock = await _run(contract, [flag], families=[])

    list_families_mock.assert_not_called()
    gate_mock.assert_not_called()
    build_mock.assert_not_called()
    assert result.redlines == []
    assert {"flag_id": str(flag.id), "reason": "insertion_disabled"} in result.skipped


@pytest.mark.asyncio
async def test_unverified_missing_flag_never_reaches_the_builder() -> None:
    """Plan §R5 gate condition 1: `unverified_missing` is never a
    candidate, even with a non-empty allowlist and everything else set up
    to otherwise pass. Enforced in generate.py's own `missing_flags`
    filter, independently of the gate."""
    contract_id = uuid.uuid4()
    contract = _make_contract(contract_id)
    flag = _missing_flag(contract_id, flag_type="unverified_missing", zone="yellow")

    result, _list_families_mock, gate_mock, build_mock = await _run(
        contract, [flag], families=["amendment"]
    )

    gate_mock.assert_not_called()
    build_mock.assert_not_called()
    assert result.redlines == []


@pytest.mark.asyncio
async def test_gate_append_decision_never_produces_an_insert() -> None:
    """The 08 SAFEGUARDS short-heading-body case: the gate (task 9.6,
    mocked here since re-verifying its own five conditions is that task's
    test file's job, not this one's) returns "append" -- generate.py's
    call-out must route that to "do nothing" here, never build or persist
    an insert."""
    contract_id = uuid.uuid4()
    contract = _make_contract(contract_id)
    flag = _missing_flag(contract_id, family="security")

    with (
        patch(f"{_MODULE}.get_settings", return_value=_settings(["security"])),
        patch(
            f"{_MODULE}.derive_party_role_detail",
            new=AsyncMock(return_value=("vendor", False, None)),
        ),
        patch(f"{_MODULE}.get_own_party_role_label", new=AsyncMock(return_value="Halcyon")),
        patch(f"{_MODULE}.get_counterparty_role_label", new=AsyncMock(return_value="Acme Corp")),
        patch(
            f"{_MODULE}.routing.resolve_pinned",
            new=AsyncMock(
                return_value=SimpleNamespace(rules=[], pinned_version_ids=[], context_notices=[])
            ),
        ),
        patch(f"{_MODULE}.clause_repo.get_clauses_for_contract", new=AsyncMock(return_value=[])),
        patch(f"{_MODULE}.taxonomy_repo.list_clause_families", new=AsyncMock(return_value=[])),
        patch(
            "app.services.redline.insertion_gate.evaluate_insertion_gate",
            return_value=GateDecision(
                action="append",
                reasons=("condition4_route:short_heading_body",),
                family="security",
                target_ordinal=7,
            ),
        ),
        patch("app.services.redline.insertion.build_insertion") as build_mock,
    ):
        session = _make_session()
        result = await generate_for_flags(
            session, contract, [flag], "balanced", analysis_run_id=None
        )

    build_mock.assert_not_called()
    assert result.redlines == []
    assert {"flag_id": str(flag.id), "reason": "insertion_disabled"} in result.skipped


@pytest.mark.asyncio
async def test_gate_insert_decision_persists_a_clause_id_null_single_insert_redline() -> None:
    """The wiring this task actually owns: when the (mocked) gate says
    "insert" and the (mocked) builder returns a real ``InsertionBuilt``,
    generate.py persists a `Redline` with `clause_id=None`, one insert
    `Change` in `tracked_changes`, and removes the flag's
    "insertion_disabled" skip entry."""
    contract_id = uuid.uuid4()
    contract = _make_contract(contract_id)
    flag = _missing_flag(contract_id, family="amendment")

    change = Change(
        op="insert",
        text="13. AMENDMENT\n\nNo amendment is effective unless in writing.",
        old_start=-1,
        old_end=-1,
        new_start=0,
        new_end=10,
    )
    built = insertion.InsertionBuilt(
        family="amendment",
        section_number="13",
        anchor_kind="adjacent_family",
        anchor_clause_id=uuid.uuid4(),
        text=change.text,
        change=change,
        rule_keys_used=("amendment.written_amendment",),
        warnings=(),
    )

    with (
        patch(f"{_MODULE}.get_settings", return_value=_settings(["amendment"])),
        patch(
            f"{_MODULE}.derive_party_role_detail",
            new=AsyncMock(return_value=("vendor", False, None)),
        ),
        patch(f"{_MODULE}.get_own_party_role_label", new=AsyncMock(return_value="Halcyon")),
        patch(f"{_MODULE}.get_counterparty_role_label", new=AsyncMock(return_value="Acme Corp")),
        patch(
            f"{_MODULE}.routing.resolve_pinned",
            new=AsyncMock(
                return_value=SimpleNamespace(rules=[], pinned_version_ids=[], context_notices=[])
            ),
        ),
        patch(f"{_MODULE}.clause_repo.get_clauses_for_contract", new=AsyncMock(return_value=[])),
        patch(f"{_MODULE}.taxonomy_repo.list_clause_families", new=AsyncMock(return_value=[])),
        patch(
            "app.services.redline.insertion_gate.evaluate_insertion_gate",
            return_value=GateDecision(
                action="insert", reasons=("condition3_pass:no_pattern_match",), family="amendment"
            ),
        ),
        patch("app.services.redline.insertion.build_insertion", return_value=built),
    ):
        session = _make_session()
        result = await generate_for_flags(
            session, contract, [flag], "balanced", analysis_run_id=None
        )

    assert len(result.redlines) == 1
    inserted = result.redlines[0]
    assert inserted.clause_id is None
    assert inserted.flag_id == flag.id
    assert inserted.status == "proposed"
    assert inserted.tracked_changes == [
        {
            "op": "insert",
            "text": change.text,
            "old_start": -1,
            "old_end": -1,
            "new_start": 0,
            "new_end": 10,
        }
    ]
    assert inserted.rationale["insertion"]["family"] == "amendment"
    assert inserted.rationale["insertion"]["section_number"] == "13"
    assert {"flag_id": str(flag.id), "reason": "insertion_disabled"} not in result.skipped
