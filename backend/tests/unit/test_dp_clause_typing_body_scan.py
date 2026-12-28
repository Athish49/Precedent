"""Tests for the generalised secondary-evidence body scan in ``type_clause``
(task 9.5 follow-up; owner-widened gate).

The run-in orphan matching (``test_dp_clause_typing_run_in.py``) only fires
for an untitled level>=2 child of an ``other``/``miscellaneous`` parent, and
only tries the child's first sentence. Real fixtures don't have that shape:
they have single-blob level-1 clauses whose body runs several families'
worth of plain sentences together with no sub-structure at all (a clause
titled/typed "General" containing assignment + amendment + entire_agreement
+ force_majeure + notices text), and a clause with a real, confidently
matched primary family ("Data Protection and Security" -> ``data_protection``)
that still buries a sentence belonging to another family ("... within 72
hours" -> ``breach_notification``).

This module covers the generalised scan: *every* clause, after its primary
family is already chosen, has its own full body text matched against every
*other* family's ``presence_patterns``; every match is recorded on that same
clause's own ``issue_keys`` (never on a parent's, and never touching
``clause_type``/``type_source``).

Same ``FamilyIndex`` construction technique as the run-in test module: the
real migration 010/016 family rows merged with migration 035's real
``_PRESENCE_PATTERNS``.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.contract_analysis.layer1_structural import run_layer1
from app.services.document_processing.clause_typing import FamilyIndex, type_clause
from app.services.document_processing.pipeline import build_result
from app.services.document_processing.types import ClauseDraft
from tests.ingest_fixtures import load_case

_BACKEND = Path(__file__).resolve().parents[2]

CONTRACT_CASES = ["msa_styled_docx", "msa_runin_docx", "msa_runin_pdf", "msa_scanned_pdf"]
AGREEMENT_TYPE_KEYS = ["nda", "saas_msa", "dpa", "vendor_msa"]
OWN_ORG_NAMES = ["Halcyon Systems"]

# The plan's own stated acceptance bar (task 9.5 follow-up "Done when"):
# every other required family in the real halcyon saas_msa_vendor + baseline
# playbooks becomes present (via clause_type or issue_keys) once the body
# scan runs; these five have no seeded presence_patterns (audit, compliance,
# insurance, suspension) or are seeded but never actually mentioned in the
# fixtures (subprocessors), so they correctly stay missing.
EXPECTED_MISSING = {"audit", "compliance", "insurance", "subprocessors", "suspension"}

# Every clause_type.<rule_key> marked `required: true` across the halcyon
# baseline + saas_msa_vendor playbooks, one rule per family. backend/tests may
# not read backend/seed/ (test_seed_isolation.py enforces that seed is
# optional and deletable), so this is a point-in-time copy, not a live read —
# if the seed's required-family set changes, this dict needs a manual update.
_REQUIRED_FAMILY_RULE_KEYS = {
    "amendment": "amendment.written_amendment",
    "assignment": "assignment.consent_requirement",
    "audit": "audit.customer_audit_rights",
    "breach_notification": "breach_notification.notification_timeline",
    "compliance": "compliance.compliance_with_laws",
    "confidentiality": "confidentiality.standard_of_care",
    "data_protection": "data_protection.customer_data_use",
    "dispute_resolution": "dispute_resolution.escalation_process",
    "entire_agreement": "entire_agreement.integration",
    "force_majeure": "force_majeure.scope",
    "governing_law": "governing_law.choice_of_law",
    "indemnification": "indemnification.ip_infringement_indemnity",
    "insurance": "insurance.coverage_requirements",
    "intellectual_property": "intellectual_property.ownership",
    "limitation_of_liability": "limitation_of_liability.cap_amount",
    "notices": "notices.method",
    "payment": "payment.payment_terms",
    "security": "security.security_program",
    "service_levels": "service_levels.uptime_commitment",
    "subprocessors": "subprocessors.subprocessor_changes",
    "suspension": "suspension.suspension_rights",
    "term": "term.initial_term",
    "termination": "termination.for_convenience",
    "warranties": "warranties.performance_warranty",
}


def _load_migration_module(filename: str):
    path = _BACKEND / "migrations" / "versions" / filename
    spec = importlib.util.spec_from_file_location(f"_migration_{filename}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def real_index() -> FamilyIndex:
    m010 = _load_migration_module("010_playbook_lookups.py")
    m016 = _load_migration_module("016_doc_proc_schema_a.py")
    m035 = _load_migration_module("035_clause_family_presence_patterns.py")

    rows: list[dict[str, object]] = [
        {"key": fam["key"], "synonyms": fam["synonyms"]} for fam in m010._CLAUSE_FAMILIES
    ]
    for fam in m016._NEW_FAMILIES:
        rows.append({"key": fam["key"], "synonyms": json.loads(fam["synonyms"])})
    for row in rows:
        patterns = m035._PRESENCE_PATTERNS.get(row["key"])
        if patterns is not None:
            row["presence_patterns"] = patterns
    return FamilyIndex.from_rows(rows)


@pytest.fixture(scope="module")
def plain_index() -> FamilyIndex:
    """Same families, but with no ``presence_patterns`` at all -- the
    baseline used to prove the body scan never changes a primary type."""
    m010 = _load_migration_module("010_playbook_lookups.py")
    m016 = _load_migration_module("016_doc_proc_schema_a.py")
    rows: list[dict[str, object]] = [
        {"key": fam["key"], "synonyms": fam["synonyms"]} for fam in m010._CLAUSE_FAMILIES
    ]
    for fam in m016._NEW_FAMILIES:
        rows.append({"key": fam["key"], "synonyms": json.loads(fam["synonyms"])})
    return FamilyIndex.from_rows(rows)


def make_draft(
    *,
    ordinal: int = 0,
    level: int = 1,
    parent_ordinal: int | None = None,
    title: str | None,
    text: str,
    clause_type: str = "other",
    type_source: str = "none",
) -> ClauseDraft:
    return ClauseDraft(
        ordinal=ordinal,
        level=level,
        parent_ordinal=parent_ordinal,
        section_number=None,
        title=title,
        heading_text=title,
        text=text,
        char_start=0,
        char_end=len(text),
        page_start=1,
        page_end=1,
        clause_type=clause_type,
        type_source=type_source,
    )


# ---------------------------------------------------------------------------
# Unit-level: a level-1 "General" style clause, no parent/children at all.
# ---------------------------------------------------------------------------

_GENERAL_TEXT = (
    "14. General\n\n"
    "Neither party may assign this Agreement without the prior written "
    "consent of the other party, except to a successor in a merger or "
    "sale of substantially all of its assets.\n\n"
    "Notices must be in writing and sent to the addresses set out above. "
    "Notices to Supplier must be marked for the attention of the Legal "
    "Department.\n\n"
    "This Agreement is the entire agreement between the parties and may "
    "be amended only in a writing signed by both parties. Neither party "
    "is liable for delay caused by a force majeure event."
)


def test_general_clause_gains_every_family_its_body_evidences(real_index: FamilyIndex) -> None:
    draft = make_draft(title="General", text=_GENERAL_TEXT)
    result = type_clause(draft, None, real_index)
    # Primary type must stay whatever the dictionary/hint logic already
    # gives "General" (it matches nothing -> "other") -- never retyped.
    assert result.clause_type == "other"
    assert result.type_source == "none"
    assert set(result.issue_keys) == {
        "assignment",
        "notices",
        "entire_agreement",
        "amendment",
        "force_majeure",
    }


def test_body_scan_never_adds_the_clauses_own_chosen_family(real_index: FamilyIndex) -> None:
    # A real confident primary family (data_protection) whose body also
    # contains its own family's language repeated must not list itself.
    draft = make_draft(
        title="Data Protection",
        text=(
            "Data Protection. Supplier shall process personal data in "
            "accordance with applicable law."
        ),
    )
    result = type_clause(draft, None, real_index)
    assert result.clause_type == "data_protection"
    assert "data_protection" not in result.issue_keys


# ---------------------------------------------------------------------------
# A clause with a real, confidently-matched primary family that also buries
# a different family's sentence: primary type must never move.
# ---------------------------------------------------------------------------

_DATA_PROTECTION_TEXT = (
    "7. Data Protection and Security. Supplier shall process personal data "
    "only in accordance with the Data Processing Agreement attached as "
    "Exhibit B and applicable law, including the GDPR where it applies.\n\n"
    "Supplier shall notify Customer of any confirmed security breach "
    "affecting Customer data within 72 hours."
)


def test_data_protection_clause_keeps_its_primary_type_and_gains_breach_notification(
    real_index: FamilyIndex,
) -> None:
    draft = make_draft(title="Data Protection and Security", text=_DATA_PROTECTION_TEXT)
    result = type_clause(draft, None, real_index)
    assert result.clause_type == "data_protection"
    assert result.type_source == "dictionary"
    assert "breach_notification" in result.issue_keys
    # "security" still comes from the compound title split, unaffected.
    assert "security" in result.issue_keys


# ---------------------------------------------------------------------------
# definitions is excluded from the body scan entirely (a defined term
# naming another family is not evidence of that family's own provision).
# ---------------------------------------------------------------------------


def test_definitions_clause_is_not_body_scanned(real_index: FamilyIndex) -> None:
    draft = make_draft(
        title="Definitions",
        text=(
            '1. Definitions. "Force Majeure Event" means an event beyond a '
            'party\'s reasonable control. "Subprocessor" means any '
            "sub-processor engaged by Supplier. Neither party may assign "
            "this Agreement without consent."
        ),
        clause_type="definitions",
        type_source="dictionary",
    )
    result = type_clause(draft, None, real_index)
    assert result.clause_type == "definitions"
    assert result.issue_keys == ()


# ---------------------------------------------------------------------------
# Cross-reference guard: a mention of another family purely to cite a
# section reference to it must not count as that family's content.
# ---------------------------------------------------------------------------


def test_cross_reference_to_another_section_is_not_counted(real_index: FamilyIndex) -> None:
    draft = make_draft(
        title="Term",
        text=(
            "3. Term. This Agreement commences on the Effective Date. "
            "Subject to Section 14.2 (Assignment of this Agreement), "
            "neither party's rights under this Section are affected by a "
            "change of control."
        ),
    )
    result = type_clause(draft, None, real_index)
    assert "assignment" not in result.issue_keys


def test_same_phrase_outside_a_cross_reference_is_still_counted(real_index: FamilyIndex) -> None:
    """Control for the test above: with no "Section N (...)" wrapper, the
    exact same family phrase must still be picked up -- the guard targets
    cross-references specifically, not the phrase itself."""
    draft = make_draft(
        title="Term",
        text=(
            "3. Term. This Agreement commences on the Effective Date. Any "
            "assignment of this Agreement requires the other party's "
            "prior written consent."
        ),
    )
    result = type_clause(draft, None, real_index)
    assert "assignment" in result.issue_keys


# ---------------------------------------------------------------------------
# The run-in orphan-child behaviour (predecessor task) is unchanged: still
# retypes the child itself and still propagates to the parent's issue_keys.
# ---------------------------------------------------------------------------


def test_run_in_orphan_child_behaviour_is_unchanged(real_index: FamilyIndex) -> None:
    parent_draft = make_draft(title="GENERAL PROVISIONS", text="17. GENERAL PROVISIONS")
    parent = type_clause(parent_draft, None, real_index)
    assert parent.clause_type == "other"

    child_draft = make_draft(
        ordinal=1,
        level=2,
        parent_ordinal=0,
        title=None,
        text=(
            "17.1 Neither Party may assign this Agreement without the other "
            "Party's prior written consent."
        ),
    )
    child = type_clause(child_draft, None, real_index, parent=parent)
    assert child.clause_type == "assignment"
    assert child.type_source == "dictionary"
    assert "assignment" in parent.issue_keys


# ---------------------------------------------------------------------------
# Fail-safe: with no presence_patterns at all (plain_index), every clause's
# clause_type/type_source is identical to the real_index run -- the body
# scan is purely additive to issue_keys and can never move a primary type.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case_name", CONTRACT_CASES)
def test_presence_patterns_never_change_any_primary_type(
    case_name: str, real_index: FamilyIndex, plain_index: FamilyIndex
) -> None:
    extract_dict, parse_blocks, _answers = load_case(case_name)
    value = extract_dict["output"]["value"]
    metadata = extract_dict["output"]["metadata"]

    with_patterns = build_result(
        value,
        metadata,
        parse_blocks,
        family_index=real_index,
        agreement_type_keys=AGREEMENT_TYPE_KEYS,
        own_org_names=OWN_ORG_NAMES,
    )
    without_patterns = build_result(
        value,
        metadata,
        parse_blocks,
        family_index=plain_index,
        agreement_type_keys=AGREEMENT_TYPE_KEYS,
        own_org_names=OWN_ORG_NAMES,
    )

    with_by_ordinal = {c.ordinal: c for c in with_patterns.clauses}
    without_by_ordinal = {c.ordinal: c for c in without_patterns.clauses}
    assert with_by_ordinal.keys() == without_by_ordinal.keys()
    for ordinal, clause in without_by_ordinal.items():
        other = with_by_ordinal[ordinal]
        assert other.clause_type == clause.clause_type, (
            f"{case_name} ordinal {ordinal}: clause_type changed "
            f"{clause.clause_type!r} -> {other.clause_type!r}"
        )
        assert other.type_source == clause.type_source, (
            f"{case_name} ordinal {ordinal}: type_source changed"
        )


# ---------------------------------------------------------------------------
# End-to-end over the real fixtures: the General clause and the Data
# Protection clause pick up exactly the evidence the plan expects, and the
# downstream missing-clause check lands on the plan's exact acceptance set.
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def built_cases(real_index: FamilyIndex) -> dict[str, object]:
    out: dict[str, object] = {}
    for case_name in CONTRACT_CASES:
        extract_dict, parse_blocks, _answers = load_case(case_name)
        value = extract_dict["output"]["value"]
        metadata = extract_dict["output"]["metadata"]
        out[case_name] = build_result(
            value,
            metadata,
            parse_blocks,
            family_index=real_index,
            agreement_type_keys=AGREEMENT_TYPE_KEYS,
            own_org_names=OWN_ORG_NAMES,
        )
    return out


@pytest.mark.parametrize("case_name", CONTRACT_CASES)
def test_general_clause_issue_keys_in_real_fixture(case_name: str, built_cases) -> None:
    result = built_cases[case_name]
    general = next(c for c in result.clauses if c.level == 1 and c.section_number == "14")
    assert general.title == "General"
    # Unambiguously detectable from the fixture's own sentences (verified
    # empirically, not assumed): all five families whose presence_patterns
    # phrasing matches the real "14. General" text.
    assert set(general.issue_keys) == {
        "assignment",
        "amendment",
        "entire_agreement",
        "force_majeure",
        "notices",
    }
    # Primary type untouched by this task.
    assert general.clause_type == "other"


@pytest.mark.parametrize("case_name", CONTRACT_CASES)
def test_data_protection_clause_in_real_fixture_gains_breach_notification(
    case_name: str, built_cases
) -> None:
    result = built_cases[case_name]
    data_protection = next(c for c in result.clauses if c.level == 1 and c.section_number == "7")
    assert data_protection.clause_type == "data_protection"
    assert data_protection.type_source in ("dictionary", "extract")
    assert "breach_notification" in data_protection.issue_keys


def _resolved_rules_from_real_playbooks() -> dict[str, SimpleNamespace]:
    """One-rule-per-family ``resolved_rules`` map (``run_layer1`` accepts a
    bare rule per key) for every family marked ``required: true`` in the
    real halcyon baseline + saas_msa_vendor playbooks -- see
    ``_REQUIRED_FAMILY_RULE_KEYS`` for why this isn't a live seed read."""
    return {
        family: SimpleNamespace(
            id=uuid.uuid4(),
            clause_type=family,
            required=True,
            red_lines=[],
            rule_key=rule_key,
            source_playbook_id=uuid.uuid4(),
        )
        for family, rule_key in _REQUIRED_FAMILY_RULE_KEYS.items()
    }


def _clause_like(clause) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        clause_type=clause.clause_type,
        text=clause.text,
        char_start=clause.char_start,
        char_end=clause.char_end,
        title=clause.title,
        heading_text=clause.heading_text,
        issue_keys=clause.issue_keys,
    )


@pytest.mark.parametrize("case_name", CONTRACT_CASES)
def test_missing_families_match_the_plans_exact_acceptance_set(case_name: str, built_cases) -> None:
    resolved_rules = _resolved_rules_from_real_playbooks()
    result = built_cases[case_name]
    all_clauses = [_clause_like(c) for c in result.clauses]
    level1_clauses = [_clause_like(c) for c in result.clauses if c.level == 1]

    flags = run_layer1(
        uuid.uuid4(),
        clauses=level1_clauses,
        resolved_rules=resolved_rules,
        all_clauses=all_clauses,
    )
    missing = {f.clause_type for f in flags if f.flag_type == "missing"}
    assert missing == EXPECTED_MISSING, f"{case_name}: missing={sorted(missing)}"
