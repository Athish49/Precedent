"""Tests for task 7.10 (plan §U3, optional): persisting the defined-terms
extraction at ingest time.

Two things are exercised here, separately from the existing doc_proc and
clause_repo suites (new file so it isn't mixed into files other tasks own
or are actively editing this session):

1. ``pipeline.build_result`` populates ``ClauseDraft.defined_terms`` from
   ``app.services.redline.glossary.defined_terms`` on each clause's own
   text.
2. ``clause_repo.replace_clauses`` writes that into ``Clause.defined_terms``
   as ``{term: [start, end]}``, and ``{}`` (not ``NULL``) for a draft with
   no terms.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.db.repositories import clause_repo
from app.services.document_processing.clause_typing import FamilyIndex
from app.services.document_processing.pipeline import build_result
from app.services.document_processing.types import ClauseDraft
from app.services.redline.glossary import defined_terms

_FAMILY_INDEX = FamilyIndex(keys={"other"}, synonyms={})


def _parse_blocks(text: str) -> list[dict]:
    return [{"type": "text", "content": text, "metadata": {"page": {"number": 1}}}]


def test_build_result_populates_defined_terms_on_the_clause_that_defines_them() -> None:
    body = (
        "1. Confidentiality\n\n"
        '"Confidential Information" means any non-public information '
        "disclosed by either party. " * 3
    )
    result = build_result(
        {},
        {},
        _parse_blocks(body),
        family_index=_FAMILY_INDEX,
        agreement_type_keys=[],
        own_org_names=[],
    )

    assert result.clauses, "expected at least one clause"
    terms_by_clause = {
        c.ordinal: dict((t, (s, e)) for t, s, e in c.defined_terms) for c in result.clauses
    }
    all_terms = {t for terms in terms_by_clause.values() for t in terms}
    assert "Confidential Information" in all_terms


def test_build_result_leaves_defined_terms_empty_when_no_terms_defined() -> None:
    body = "1. Term\n\n" + "This clause defines nothing in particular. " * 5
    result = build_result(
        {},
        {},
        _parse_blocks(body),
        family_index=_FAMILY_INDEX,
        agreement_type_keys=[],
        own_org_names=[],
    )

    for clause in result.clauses:
        assert clause.defined_terms == ()


def test_pipeline_defined_terms_match_glossary_defined_terms_on_the_same_text() -> None:
    """Task 7.10's cache must be the live N2 glossary call's own output
    (never a reimplementation of it), checked directly against the
    function it wraps.
    """
    text = '"Effective Date" means the date of signature.'
    expected = defined_terms(text)
    assert expected  # the fixture text must actually define a term

    body = "1. Term\n\n" + (text + " ") * 5
    result = build_result(
        {},
        {},
        _parse_blocks(body),
        family_index=_FAMILY_INDEX,
        agreement_type_keys=[],
        own_org_names=[],
    )
    clause = next(c for c in result.clauses if c.defined_terms)
    recomputed = defined_terms(clause.text)
    assert dict((t, (s, e)) for t, s, e in clause.defined_terms) == recomputed


def _make_session() -> AsyncMock:
    session = AsyncMock()
    session.add = MagicMock()
    return session


def _draft(ordinal: int, *, defined_terms: tuple[tuple[str, int, int], ...] = ()) -> ClauseDraft:
    return ClauseDraft(
        ordinal=ordinal,
        level=1,
        parent_ordinal=None,
        section_number=str(ordinal),
        title=f"Title {ordinal}",
        heading_text=f"{ordinal}. Title {ordinal}",
        text=f"text of clause {ordinal}",
        char_start=ordinal * 10,
        char_end=ordinal * 10 + 5,
        page_start=1,
        page_end=1,
        defined_terms=defined_terms,
    )


@pytest.mark.asyncio
async def test_replace_clauses_writes_defined_terms_as_term_to_span_dict() -> None:
    session = _make_session()
    session.execute.return_value = MagicMock()

    draft = _draft(0, defined_terms=(("Confidential Information", 5, 40),))
    rows = await clause_repo.replace_clauses(session, uuid.uuid4(), uuid.uuid4(), [draft])

    assert rows[0].defined_terms == {"Confidential Information": [5, 40]}


@pytest.mark.asyncio
async def test_replace_clauses_writes_empty_dict_not_null_when_no_terms() -> None:
    session = _make_session()
    session.execute.return_value = MagicMock()

    draft = _draft(0, defined_terms=())
    rows = await clause_repo.replace_clauses(session, uuid.uuid4(), uuid.uuid4(), [draft])

    assert rows[0].defined_terms == {}
