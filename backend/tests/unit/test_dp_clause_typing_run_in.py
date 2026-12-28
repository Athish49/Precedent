"""Tests for the run-in orphan matching added to ``type_clause`` (task 9.5;
plan R5): an untitled level>=2 child of an ``other``/``miscellaneous``
parent is retyped from its first sentence via ``clause_family
.presence_patterns`` (migration 035) instead of blindly inheriting the
parent's type.

The ``FamilyIndex`` under test merges the real migration 010/016 family
rows (same technique as ``test_dp_clause_typing.py``) with migration 035's
real ``_PRESENCE_PATTERNS``, so the patterns exercised here are exactly the
ones the migration seeds -- not a hand-rolled stand-in.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from app.services.document_processing.clause_typing import FamilyIndex, type_clause
from app.services.document_processing.types import ClauseDraft

_BACKEND = Path(__file__).resolve().parents[2]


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


def make_draft(
    *,
    ordinal: int,
    level: int,
    parent_ordinal: int | None,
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
# The real 17.x run-in children (seed/contracts/data/halcyon/source/
# 01_saas_msa_own_clean.md, section 17 "GENERAL PROVISIONS") -- verbatim.
# ---------------------------------------------------------------------------

_SEVENTEEN_DOT_X = {
    "assignment": (
        "17.1 Neither Party may assign this Agreement without the other "
        "Party's prior written consent, not to be unreasonably withheld, "
        "except to an Affiliate or to a successor in connection with a "
        "merger, acquisition or sale of substantially all of its assets."
    ),
    "amendment": (
        "17.2 This Agreement may be amended only by a written instrument "
        "signed by authorized representatives of both Parties."
    ),
    "entire_agreement": (
        "17.3 This Agreement, together with all Order Forms, constitutes "
        "the entire agreement between the Parties and supersedes all prior "
        "proposals, negotiations and representations. In the event of a "
        "conflict, an Order Form shall prevail over the body of this "
        "Agreement solely as to Fees and Subscription Term."
    ),
    "force_majeure": (
        "17.4 Neither Party shall be liable for delay or failure to perform "
        "caused by events beyond its reasonable control, including natural "
        "disaster, pandemic, governmental action or failure of third-party "
        "hosting providers, other than payment obligations."
    ),
    "notices": (
        "17.5 All notices shall be in writing and delivered by hand, "
        "nationally recognized overnight courier, or email with "
        "confirmation of receipt, to the addresses set out in the "
        "applicable Order Form, Attention: Legal Department."
    ),
}


def _typed_parent_and_children(
    real_index: FamilyIndex,
) -> tuple[ClauseDraft, dict[str, ClauseDraft]]:
    parent_draft = make_draft(
        ordinal=0,
        level=1,
        parent_ordinal=None,
        title="GENERAL PROVISIONS",
        text="17. GENERAL PROVISIONS",
    )
    parent = type_clause(parent_draft, None, real_index)
    assert parent.clause_type == "other"  # "general provisions" matches nothing in the dictionary

    children: dict[str, ClauseDraft] = {}
    for ordinal, (family, text) in enumerate(_SEVENTEEN_DOT_X.items(), start=1):
        draft = make_draft(ordinal=ordinal, level=2, parent_ordinal=0, title=None, text=text)
        children[family] = type_clause(draft, None, real_index, parent=parent)
    return parent, children


@pytest.mark.parametrize("expected_family", list(_SEVENTEEN_DOT_X))
def test_seventeen_dot_x_children_type_to_their_real_family(
    real_index: FamilyIndex, expected_family: str
) -> None:
    _parent, children = _typed_parent_and_children(real_index)
    assert children[expected_family].clause_type == expected_family
    assert children[expected_family].type_source == "dictionary"


def test_parent_accumulates_issue_keys_for_every_reclassified_child(
    real_index: FamilyIndex,
) -> None:
    parent, _children = _typed_parent_and_children(real_index)
    assert set(parent.issue_keys) == set(_SEVENTEEN_DOT_X)


def test_parent_issue_keys_has_no_duplicates_across_repeated_families(
    real_index: FamilyIndex,
) -> None:
    parent_draft = make_draft(
        ordinal=0,
        level=1,
        parent_ordinal=None,
        title="GENERAL PROVISIONS",
        text="17. GENERAL PROVISIONS",
    )
    parent = type_clause(parent_draft, None, real_index)
    text = _SEVENTEEN_DOT_X["assignment"]
    for ordinal in (1, 2):
        draft = make_draft(ordinal=ordinal, level=2, parent_ordinal=0, title=None, text=text)
        type_clause(draft, None, real_index, parent=parent)
    assert parent.issue_keys == ("assignment",)


# ---------------------------------------------------------------------------
# Fail-safe: ambiguous or no match keeps today's inherit-from-parent
# fallback.
# ---------------------------------------------------------------------------


def test_ambiguous_sentence_falls_back_to_inherit_not_a_guess(real_index: FamilyIndex) -> None:
    parent_draft = make_draft(
        ordinal=0,
        level=1,
        parent_ordinal=None,
        title="GENERAL PROVISIONS",
        text="17. GENERAL PROVISIONS",
    )
    parent = type_clause(parent_draft, None, real_index)
    # Hits both entire_agreement ("entire agreement") and amendment
    # ("may be amended") in the same first sentence.
    text = (
        "17.3 This Agreement is the entire agreement between the parties "
        "and may be amended only in a writing signed by both parties."
    )
    draft = make_draft(ordinal=1, level=2, parent_ordinal=0, title=None, text=text)
    child = type_clause(draft, None, real_index, parent=parent)
    assert child.clause_type == parent.clause_type == "other"
    assert child.type_source == parent.type_source
    assert parent.issue_keys == ()


def test_no_pattern_match_falls_back_to_inherit(real_index: FamilyIndex) -> None:
    parent_draft = make_draft(
        ordinal=0,
        level=1,
        parent_ordinal=None,
        title="GENERAL PROVISIONS",
        text="17. GENERAL PROVISIONS",
    )
    parent = type_clause(parent_draft, None, real_index)
    text = "17.6 The headings in this Agreement are for convenience only."
    draft = make_draft(ordinal=1, level=2, parent_ordinal=0, title=None, text=text)
    child = type_clause(draft, None, real_index, parent=parent)
    assert child.clause_type == "other"
    assert parent.issue_keys == ()


# ---------------------------------------------------------------------------
# The gate is restricted to an other/miscellaneous parent -- definitions,
# recitals/preamble and any real family are all left exactly as today.
# ---------------------------------------------------------------------------


def test_run_in_text_under_a_real_family_parent_is_not_reclassified(
    real_index: FamilyIndex,
) -> None:
    """A child of a clause already typed to a real family (not
    other/miscellaneous) must keep today's plain inheritance, even if its
    text would otherwise match a presence pattern -- task 9.5 step 2 gates
    this strictly on the parent's own type."""
    parent_draft = make_draft(
        ordinal=0,
        level=1,
        parent_ordinal=None,
        title="Indemnification",
        text="10. Indemnification",
        clause_type="indemnification",
        type_source="extract",
    )
    draft = make_draft(
        ordinal=1, level=2, parent_ordinal=0, title=None, text=_SEVENTEEN_DOT_X["assignment"]
    )
    child = type_clause(draft, None, real_index, parent=parent_draft)
    assert child.clause_type == "indemnification"
    assert child.type_source == "extract"
    assert parent_draft.issue_keys == ()


def test_run_in_text_under_a_definitions_parent_is_not_reclassified(
    real_index: FamilyIndex,
) -> None:
    """Step 3: definitions' untitled children are individual defined terms,
    not run-in substantive provisions -- never run through presence-pattern
    matching, even though "definitions" is never itself other/miscellaneous
    (the gate already excludes it structurally)."""
    parent_draft = make_draft(
        ordinal=0,
        level=1,
        parent_ordinal=None,
        title="Definitions",
        text="1. Definitions",
        clause_type="definitions",
        type_source="extract",
    )
    draft = make_draft(
        ordinal=1, level=2, parent_ordinal=0, title=None, text=_SEVENTEEN_DOT_X["notices"]
    )
    child = type_clause(draft, None, real_index, parent=parent_draft)
    assert child.clause_type == "definitions"
    assert parent_draft.issue_keys == ()


def test_titled_child_is_not_run_in_matched(real_index: FamilyIndex) -> None:
    """A child with its own title never reaches presence-pattern matching
    at all -- task 9.5 is about *untitled* run-in children specifically."""
    parent_draft = make_draft(
        ordinal=0,
        level=1,
        parent_ordinal=None,
        title="GENERAL PROVISIONS",
        text="17. GENERAL PROVISIONS",
    )
    parent = type_clause(parent_draft, None, real_index)
    draft = make_draft(
        ordinal=1,
        level=2,
        parent_ordinal=0,
        title="Miscellaneous Sub-item",
        text=_SEVENTEEN_DOT_X["assignment"],
    )
    child = type_clause(draft, None, real_index, parent=parent)
    # No dictionary match for "miscellaneous sub-item" either, so this
    # still falls back to inheriting the parent -- it must not instead be
    # run-in matched into "assignment".
    assert child.clause_type == "other"
    assert parent.issue_keys == ()
