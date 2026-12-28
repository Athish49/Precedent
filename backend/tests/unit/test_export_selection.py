"""Tests for export module 3a: selection (dedupe + pure placement).

Hand-builds small .docx zips the same way `test_docx_reader.py`/
`test_docx_writer.py` do, with the canonical text set EXACTLY equal to the
docx's own extracted text so `align_document` maps every offset 1:1 via
plain "equal" diff ops -- isolating what this module itself is responsible
for (diff -> canonical offset -> XML offset -> Hunk) from the aligner's own
already-tested fuzzy-matching behaviour.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock

from lxml import etree

from app.services.export.docx_reader import align_document, read_docx
from app.services.export.docx_writer import (
    Hunk,
    _expected_accept_text,
    verify_round_trip,
    write_docx,
)
from app.services.export.selection import (
    RedlineCandidate,
    _place_ordinary_redline,
    _PlacedOp,
    _verify_reconstruction,
    dedupe_redlines,
    load_candidates,
    place_candidates,
)
from tests.unit.test_docx_reader import _build_docx, _numpr_paragraph, _real_case

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W = f"{{{_W_NS}}}"


def _rid() -> uuid.UUID:
    return uuid.uuid4()


def _redline(
    *,
    status: str = "accepted",
    clause_key: uuid.UUID | None = None,
    created_at: datetime | None = None,
    rationale: dict | None = None,
) -> object:
    class _R:
        pass

    r = _R()
    r.id = _rid()
    r.status = status
    r.clause_key = clause_key
    r.created_at = created_at or datetime.now(UTC)
    r.rationale = rationale or {}
    return r


def _obj(**kwargs):
    class _O:
        pass

    o = _O()
    for k, v in kwargs.items():
        setattr(o, k, v)
    return o


class _FakeScalars:
    def __init__(self, items):
        self._items = items

    def all(self):
        return self._items


class _FakeResult:
    """Bare-minimum stand-in for a SQLAlchemy `Result`: `load_candidates`
    only ever calls `.scalars().all()` or `.all()` on what `session.execute`
    returns, never anything else."""

    def __init__(self, items):
        self._items = items

    def scalars(self):
        return _FakeScalars(self._items)

    def all(self):
        return self._items


async def test_load_candidates_populates_heading_text_for_ordinary_clause():
    """Without this, `heading_text` could be defined on `RedlineCandidate`
    and used correctly by `_place_gap`, yet never actually be wired up at
    the one real call site that matters -- silently never firing in
    production. `session.execute` is called three times in a row, in a
    fixed order (`load_candidates`'s own module docstring/code): the
    decided-redlines query, then the proposed-count query, then the
    escalated-count query."""
    clause_id = uuid.uuid4()
    clause = _obj(
        id=clause_id,
        char_start=0,
        char_end=50,
        text="5. Term. Body text here.",
        section_number="5",
        title="Term",
        heading_text="5. Term",
    )
    redline = _obj(
        id=uuid.uuid4(),
        status="accepted",
        clause_key=None,
        clause_id=clause_id,
        created_at=datetime.now(UTC),
        rationale={},
        replacement_text="5. Term. A wholesale rewrite of the body.",
        tracked_changes=[],
    )
    session = AsyncMock()
    session.execute = AsyncMock(
        side_effect=[_FakeResult([redline]), _FakeResult([]), _FakeResult([])]
    )
    session.get = AsyncMock(return_value=clause)

    result = await load_candidates(session, uuid.uuid4())
    assert len(result.kept) == 1
    cand = result.kept[0]
    assert not cand.unresolved
    assert cand.heading_text == "5. Term"


async def test_load_candidates_heading_text_is_none_when_clause_has_none():
    clause_id = uuid.uuid4()
    clause = _obj(
        id=clause_id,
        char_start=0,
        char_end=50,
        text="Some clause with no heading at all.",
        section_number=None,
        title=None,
        heading_text=None,
    )
    redline = _obj(
        id=uuid.uuid4(),
        status="accepted",
        clause_key=None,
        clause_id=clause_id,
        created_at=datetime.now(UTC),
        rationale={},
        replacement_text="A wholesale rewrite with no heading either.",
        tracked_changes=[],
    )
    session = AsyncMock()
    session.execute = AsyncMock(
        side_effect=[_FakeResult([redline]), _FakeResult([]), _FakeResult([])]
    )
    session.get = AsyncMock(return_value=clause)

    result = await load_candidates(session, uuid.uuid4())
    assert len(result.kept) == 1
    assert result.kept[0].heading_text is None


# ---------------------------------------------------------------------------
# dedupe_redlines
# ---------------------------------------------------------------------------


def test_dedupe_carry_forward_pair_keeps_latest():
    key = uuid.uuid4()
    older = _redline(clause_key=key, created_at=datetime(2024, 1, 1, tzinfo=UTC))
    newer = _redline(clause_key=key, created_at=datetime(2024, 6, 1, tzinfo=UTC))
    winners, skipped = dedupe_redlines([older, newer])
    assert winners == [newer]
    assert skipped == [{"redline_id": str(older.id), "reason": "duplicate_clause_key"}]


def test_dedupe_null_clause_key_rows_never_merge():
    a = _redline(clause_key=None)
    b = _redline(clause_key=None)
    winners, skipped = dedupe_redlines([a, b])
    assert set(winners) == {a, b}
    assert skipped == []


def test_dedupe_pools_accepted_and_rejected_together():
    key = uuid.uuid4()
    accepted_old = _redline(
        status="accepted", clause_key=key, created_at=datetime(2024, 1, 1, tzinfo=UTC)
    )
    rejected_new = _redline(
        status="rejected", clause_key=key, created_at=datetime(2024, 6, 1, tzinfo=UTC)
    )
    winners, skipped = dedupe_redlines([accepted_old, rejected_new])
    assert winners == [rejected_new]
    assert skipped[0]["redline_id"] == str(accepted_old.id)


def test_dedupe_insertion_rows_grouped_by_family_not_clause_key():
    older = _redline(
        clause_key=None,
        created_at=datetime(2024, 1, 1, tzinfo=UTC),
        rationale={"insertion": {"family": "confidentiality"}},
    )
    newer = _redline(
        clause_key=None,
        created_at=datetime(2024, 1, 2, tzinfo=UTC),
        rationale={"insertion": {"family": "confidentiality"}},
    )
    winners, skipped = dedupe_redlines([older, newer])
    assert winners == [newer]
    assert skipped == [{"redline_id": str(older.id), "reason": "duplicate_clause_key"}]


# ---------------------------------------------------------------------------
# place_candidates
# ---------------------------------------------------------------------------


def _doc_and_alignment(paragraphs: list[str]):
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    docx = read_docx(_build_docx(body))
    alignment = align_document(docx.text, docx)
    return docx, alignment


def test_simple_accepted_redline_maps_cleanly():
    docx, alignment = _doc_and_alignment(["The Term shall be 12 months."])
    clause_text = docx.text
    cand = RedlineCandidate(
        redline_id=_rid(),
        label="Section 1 Term",
        status="accepted",
        is_insertion=False,
        proposed_text="The Term shall be 24 months.",
        clause_char_start=0,
        clause_char_end=len(clause_text),
        clause_text=clause_text,
        replacement_text="The Term shall be 24 months.",
        stored_tracked_changes=(),
    )
    result = place_candidates(docx, alignment, [cand])
    assert len(result.edits) == 1
    assert result.appendix == []
    edit = result.edits[0]
    assert edit.redline_id == cand.redline_id
    assert any(h.inserted_text == "24" for h in edit.hunks)


def test_rejected_redline_produces_nothing():
    docx, alignment = _doc_and_alignment(["The Term shall be 12 months."])
    clause_text = docx.text
    cand = RedlineCandidate(
        redline_id=_rid(),
        label="Section 1 Term",
        status="rejected",
        is_insertion=False,
        proposed_text="The Term shall be 24 months.",
        clause_char_start=0,
        clause_char_end=len(clause_text),
        clause_text=clause_text,
        replacement_text="The Term shall be 24 months.",
        stored_tracked_changes=(),
    )
    result = place_candidates(docx, alignment, [cand])
    assert result.edits == []
    assert result.appendix == []


def test_unresolved_clause_goes_straight_to_appendix():
    docx, alignment = _doc_and_alignment(["Some paragraph."])
    cand = RedlineCandidate(
        redline_id=_rid(),
        label="Redline x",
        status="accepted",
        is_insertion=False,
        proposed_text="replacement",
        unresolved=True,
    )
    result = place_candidates(docx, alignment, [cand])
    assert result.edits == []
    assert len(result.appendix) == 1
    assert result.appendix[0].proposed_text == "replacement"


def test_stale_tracked_changes_sanity_guard_appendixes_whole_redline():
    docx, alignment = _doc_and_alignment(["The Term shall be 12 months."])
    clause_text = docx.text
    cand = RedlineCandidate(
        redline_id=_rid(),
        label="Section 1",
        status="accepted",
        is_insertion=False,
        proposed_text="new text",
        clause_char_start=0,
        clause_char_end=len(clause_text),
        clause_text=clause_text,
        replacement_text="new text",
        # Deliberately stale: the stored tracked_changes' own "equal"+
        # "delete" text never reconstructs clause_text.
        stored_tracked_changes=({"op": "equal", "text": "Something totally different"},),
    )
    result = place_candidates(docx, alignment, [cand])
    assert result.edits == []
    assert len(result.appendix) == 1
    assert result.appendix[0].redline_id == cand.redline_id


def test_unmappable_op_sends_whole_redline_to_appendix():
    docx, alignment = _doc_and_alignment(["The Term shall be 12 months."])
    clause_text = docx.text
    # A replacement text whose changed word doesn't correspond to any real
    # mappable span: force failure by claiming a clause range far beyond
    # the real document, so map_range always returns None.
    cand = RedlineCandidate(
        redline_id=_rid(),
        label="Section 1",
        status="accepted",
        is_insertion=False,
        proposed_text="new text",
        clause_char_start=10_000,
        clause_char_end=10_000 + len(clause_text),
        clause_text=clause_text,
        replacement_text="The Term shall be 24 months.",
        stored_tracked_changes=(),
    )
    result = place_candidates(docx, alignment, [cand])
    assert result.edits == []
    assert len(result.appendix) == 1


def test_two_overlapping_redlines_both_go_to_appendix():
    docx, alignment = _doc_and_alignment(["The Term shall be 12 months for both parties."])
    clause_text = docx.text
    # Both candidates target overlapping text ("12 months") via two
    # distinct (but overlapping) clause spans over the SAME underlying
    # paragraph text.
    cand_a = RedlineCandidate(
        redline_id=_rid(),
        label="A",
        status="accepted",
        is_insertion=False,
        proposed_text="24 months",
        clause_char_start=0,
        clause_char_end=len(clause_text),
        clause_text=clause_text,
        replacement_text="The Term shall be 24 months for both parties.",
        stored_tracked_changes=(),
    )
    cand_b = RedlineCandidate(
        redline_id=_rid(),
        label="B",
        status="accepted",
        is_insertion=False,
        proposed_text="36 months",
        clause_char_start=0,
        clause_char_end=len(clause_text),
        clause_text=clause_text,
        replacement_text="The Term shall be 36 months for both parties.",
        stored_tracked_changes=(),
    )
    result = place_candidates(docx, alignment, [cand_a, cand_b])
    assert result.edits == []
    appendix_ids = {a.redline_id for a in result.appendix}
    assert appendix_ids == {cand_a.redline_id, cand_b.redline_id}


def test_same_clause_range_disjoint_word_edits_both_go_to_appendix():
    """Two candidates that resolved to the EXACT SAME clause range (a null
    `clause_key` row is never merged by dedupe, so two redlines on one
    clause is reachable) but edit disjoint words -- their XML hunk ranges
    never touch, so only the clause-range-nesting check (equal ranges
    count as "nested") catches this, not the hunk-overlap check."""
    docx, alignment = _doc_and_alignment(["The Term shall be 12 months for both parties."])
    clause_text = docx.text
    cand_a = RedlineCandidate(
        redline_id=_rid(),
        label="A",
        status="accepted",
        is_insertion=False,
        proposed_text="24 months",
        clause_char_start=0,
        clause_char_end=len(clause_text),
        clause_text=clause_text,
        replacement_text="The Term shall be 24 months for both parties.",
        stored_tracked_changes=(),
    )
    cand_b = RedlineCandidate(
        redline_id=_rid(),
        label="B",
        status="accepted",
        is_insertion=False,
        proposed_text="each party",
        clause_char_start=0,
        clause_char_end=len(clause_text),
        clause_text=clause_text,
        replacement_text="The Term shall be 12 months for each party.",
        stored_tracked_changes=(),
    )
    result = place_candidates(docx, alignment, [cand_a, cand_b])
    assert result.edits == []
    appendix_ids = {a.redline_id for a in result.appendix}
    assert appendix_ids == {cand_a.redline_id, cand_b.redline_id}


def test_insertion_redline_uses_stored_anchor_append_after():
    docx, alignment = _doc_and_alignment(["First clause.", "Second clause."])
    # Anchor after the first paragraph's end.
    first_para_end = len("First clause.")
    cand = RedlineCandidate(
        redline_id=_rid(),
        label="New clause",
        status="accepted",
        is_insertion=True,
        proposed_text="A brand new clause.",
        anchor_kind="adjacent_family",
        anchor_char_start=0,
        anchor_char_end=first_para_end,
    )
    result = place_candidates(docx, alignment, [cand])
    assert result.appendix == []
    assert len(result.edits) == 1
    edit = result.edits[0]
    assert len(edit.hunks) == 1
    hunk = edit.hunks[0]
    assert hunk.xml_start == hunk.xml_end
    assert "A brand new clause." in hunk.inserted_text


def test_insertion_redline_before_signature_block_uses_char_start():
    docx, alignment = _doc_and_alignment(["First clause.", "Signature block."])
    second_para_start = docx.text.index("Signature")
    cand = RedlineCandidate(
        redline_id=_rid(),
        label="New clause",
        status="accepted",
        is_insertion=True,
        proposed_text="A brand new clause.",
        anchor_kind="before_signature_block",
        anchor_char_start=second_para_start,
        anchor_char_end=len(docx.text),
    )
    result = place_candidates(docx, alignment, [cand])
    assert result.appendix == []
    assert len(result.edits) == 1
    hunk = result.edits[0].hunks[0]
    assert hunk.xml_start == hunk.xml_end
    assert hunk.inserted_text == "A brand new clause.\n"


def test_insertion_redline_before_signature_block_through_real_writer():
    """The `"before"` side of `map_point` (used for `before_signature_
    block`) has its OWN padding branch in `place_candidates` (`f"{text}\\n"`,
    never `f"\\n{text}"`) -- confirmed here through the REAL `write_docx`/
    `verify_round_trip`, with a realistic multi-paragraph insertion text
    (`app.services.redline.insertion.build_insertion`'s own
    `"{heading}\\n\\n{body}"` shape), not just a hunk inspection."""
    docx, alignment = _doc_and_alignment(["First clause.", "Signature block."])
    second_para_start = docx.text.index("Signature")
    insertion_text = (
        "8. INDEMNIFICATION\n\n"
        "Each party shall indemnify the other party against third-party "
        "claims arising from its own negligence."
    )
    cand = RedlineCandidate(
        redline_id=_rid(),
        label="New clause",
        status="accepted",
        is_insertion=True,
        proposed_text=insertion_text,
        anchor_kind="before_signature_block",
        anchor_char_start=second_para_start,
        anchor_char_end=len(docx.text),
    )
    placement = place_candidates(docx, alignment, [cand])
    assert placement.appendix == []
    assert len(placement.edits) == 1

    result = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, result)  # must not raise

    root = etree.fromstring(result.document_xml)
    paragraph_texts = ["".join(t.text or "" for t in p.iter(f"{_W}t")) for p in root.iter(f"{_W}p")]
    assert paragraph_texts == [
        "First clause.",
        "8. INDEMNIFICATION",
        "Each party shall indemnify the other party against third-party "
        "claims arising from its own negligence.",
        "Signature block.",
    ]


def test_nested_clause_pair_both_go_to_appendix_even_without_hunk_overlap():
    """Two redlines whose source clauses are parent/child (one's canonical
    char range fully contains the other's) must BOTH appendix even when
    their own mapped XML hunk ranges never touch -- editing the parent's
    structure can invalidate the child's anchor regardless of whether the
    writer would have refused on hunk overlap alone."""
    docx, alignment = _doc_and_alignment(["Parent heading. Child detail sentence here."])
    clause_text = docx.text
    child_start = clause_text.index("Child detail")
    cand_parent = RedlineCandidate(
        redline_id=_rid(),
        label="Parent",
        status="accepted",
        is_insertion=False,
        proposed_text="Parent heading replaced.",
        clause_char_start=0,
        clause_char_end=len(clause_text),
        clause_text=clause_text,
        replacement_text="Parent heading replaced. Child detail sentence here.",
        stored_tracked_changes=(),
    )
    child_text = clause_text[child_start:]
    cand_child = RedlineCandidate(
        redline_id=_rid(),
        label="Child",
        status="accepted",
        is_insertion=False,
        proposed_text="Child detail replaced.",
        clause_char_start=child_start,
        clause_char_end=len(clause_text),
        clause_text=child_text,
        replacement_text="Child detail replaced.",
        stored_tracked_changes=(),
    )
    result = place_candidates(docx, alignment, [cand_parent, cand_child])
    assert result.edits == []
    appendix_ids = {a.redline_id for a in result.appendix}
    assert appendix_ids == {cand_parent.redline_id, cand_child.redline_id}


# ---------------------------------------------------------------------------
# Composed pipeline: `place_candidates`'s own output through the REAL
# `write_docx`/`verify_round_trip` -- the only thing `test_docx_writer.py`
# itself can't check, since it never calls into `selection.py`.
# ---------------------------------------------------------------------------


def test_composed_pipeline_mid_clause_edit_and_insertion_both_place_cleanly():
    docx, alignment = _doc_and_alignment(
        ["The Term shall be 12 months.", "Confidentiality obligations survive."]
    )
    clause_text = "The Term shall be 12 months."
    edit_cand = RedlineCandidate(
        redline_id=_rid(),
        label="Term",
        status="accepted",
        is_insertion=False,
        proposed_text="The Term shall be 24 months.",
        clause_char_start=0,
        clause_char_end=len(clause_text),
        clause_text=clause_text,
        replacement_text="The Term shall be 24 months.",
        stored_tracked_changes=(),
    )
    insert_cand = RedlineCandidate(
        redline_id=_rid(),
        label="New clause",
        status="accepted",
        is_insertion=True,
        proposed_text="Indemnification. Each party shall indemnify the other.",
        anchor_kind="adjacent_family",
        anchor_char_start=0,
        anchor_char_end=len(clause_text),
    )

    placement = place_candidates(docx, alignment, [edit_cand, insert_cand])
    assert placement.appendix == []
    assert len(placement.edits) == 2

    result = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, result)  # must not raise

    root = etree.fromstring(result.document_xml)
    paragraph_texts = ["".join(t.text or "" for t in p.iter(f"{_W}t")) for p in root.iter(f"{_W}p")]
    # The inserted heading must land as its OWN paragraph -- never glued
    # onto the end of the edited "Term" paragraph or the start of the
    # following "Confidentiality" one.
    assert "Indemnification. Each party shall indemnify the other." in paragraph_texts
    term_para = next(p for p in paragraph_texts if p.startswith("The Term"))
    assert "Indemnification" not in term_para
    confidentiality_para = next(p for p in paragraph_texts if "Confidentiality" in p)
    assert "Indemnification" not in confidentiality_para


def test_composed_pipeline_on_real_fixture_places_edits_and_insertion():
    """The same composed pipeline, but against the REAL `msa_styled.docx`
    fixture (real paragraph/run structure, real styles) rather than a
    minimal hand-built zip -- two non-nested, non-table clause edits plus
    one insertion redline, all through the real `write_docx`/`verify_
    round_trip`."""
    _document, clauses, docx, alignment = _real_case("msa_styled_docx", "msa_styled.docx")
    definitions = next(c for c in clauses if c.ordinal == 1)
    term = next(c for c in clauses if c.ordinal == 5)

    edit_definitions = RedlineCandidate(
        redline_id=_rid(),
        label="Definitions",
        status="accepted",
        is_insertion=False,
        proposed_text=definitions.text.replace("non-public", "confidential"),
        clause_char_start=definitions.char_start,
        clause_char_end=definitions.char_end,
        clause_text=definitions.text,
        replacement_text=definitions.text.replace("non-public", "confidential"),
        stored_tracked_changes=(),
    )
    edit_term = RedlineCandidate(
        redline_id=_rid(),
        label="Term",
        status="accepted",
        is_insertion=False,
        proposed_text=term.text.replace("three (3) years", "five (5) years"),
        clause_char_start=term.char_start,
        clause_char_end=term.char_end,
        clause_text=term.text,
        replacement_text=term.text.replace("three (3) years", "five (5) years"),
        stored_tracked_changes=(),
    )
    insertion = RedlineCandidate(
        redline_id=_rid(),
        label="New clause",
        status="accepted",
        is_insertion=True,
        proposed_text='"Data" means all data processed under this Agreement.',
        anchor_kind="adjacent_family",
        anchor_char_start=definitions.char_start,
        anchor_char_end=definitions.char_end,
    )

    placement = place_candidates(docx, alignment, [edit_definitions, edit_term, insertion])
    assert placement.appendix == []
    assert len(placement.edits) == 3

    result = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, result)  # must not raise

    root = etree.fromstring(result.document_xml)
    paragraph_texts = ["".join(t.text or "" for t in p.iter(f"{_W}t")) for p in root.iter(f"{_W}p")]
    assert any(
        p == '"Data" means all data processed under this Agreement.' for p in paragraph_texts
    )


# ---------------------------------------------------------------------------
# Paragraph-aware hunk building (Fix 2: diff_paragraphs wired into
# place_candidates) -- whole-paragraph delete, merge, split, and
# auto-number label handling (all three cases).
# ---------------------------------------------------------------------------


def _multi_para_cand(clause_text: str, replacement_text: str, *, label: str = "Clause"):
    return RedlineCandidate(
        redline_id=_rid(),
        label=label,
        status="accepted",
        is_insertion=False,
        proposed_text=replacement_text,
        clause_char_start=0,
        clause_char_end=len(clause_text),
        clause_text=clause_text,
        replacement_text=replacement_text,
        stored_tracked_changes=(),
    )


def test_whole_paragraph_delete_within_multi_paragraph_clause_places_cleanly():
    docx, alignment = _doc_and_alignment(
        ["Heading.", "Paragraph one stays.", "Paragraph two is removed.", "Paragraph three stays."]
    )
    clause_text = docx.text
    new_text = "Heading.\n\nParagraph one stays.\n\nParagraph three stays."
    cand = _multi_para_cand(clause_text, new_text)
    result = place_candidates(docx, alignment, [cand])
    assert result.appendix == []
    assert len(result.edits) == 1
    hunks = result.edits[0].hunks
    # One whole-paragraph delete, nothing inserted.
    assert len(hunks) == 1
    assert hunks[0].inserted_text == ""
    assert "Paragraph two is removed." in hunks[0].deleted_text

    wr = write_docx(docx, result.edits, result.appendix)
    verify_round_trip(docx, result.edits, result.appendix, wr)
    assert cand.redline_id in wr.placed_redline_ids
    root = etree.fromstring(wr.document_xml)
    # `<w:t>` only -- a tracked deletion moves its text to `<w:delText>`,
    # so the deleted paragraph's own (still-present, still-pilcrow-marked
    # pending-accept) paragraph shows up here as having no live `w:t`
    # text at all, confirming it was genuinely marked deleted rather than
    # dropped outright (verify_round_trip's reject-all check already
    # proves THAT reconstructs the original exactly).
    paragraph_texts = ["".join(t.text or "" for t in p.iter(f"{_W}t")) for p in root.iter(f"{_W}p")]
    assert paragraph_texts == [
        "Heading.",
        "Paragraph one stays.",
        "",
        "Paragraph three stays.",
    ]
    del_texts = ["".join(t.text or "" for t in root.iter(f"{_W}delText"))]
    assert "Paragraph two is removed." in del_texts[0]
    # No stray leftover paragraph: accepting reproduces `new_text` exactly
    # (modulo `docx.text`'s own single-"\n" paragraph-break convention).
    assert _expected_accept_text(docx, result.edits, result.appendix) == new_text.replace(
        "\n\n", "\n"
    )


def test_whole_paragraph_delete_with_trailing_whitespace_snaps_to_true_boundary():
    """Fix 2 (second round): a deleted paragraph's own raw XML text can
    have trailing whitespace that `paragraph_diff`'s per-paragraph
    stripping excludes from its own char range -- without snapping
    outward to the TRUE XML paragraph boundary, the mapped delete range
    would fall one character short, and the writer would treat it as a
    partial (non-whole) edit, leaving the trailing space behind as a
    stray, not-actually-deleted remnant (and on a numbered paragraph, a
    stray visible number)."""
    docx, alignment = _doc_and_alignment(
        [
            "Heading.",
            "Paragraph one stays.",
            "Paragraph two is removed. ",
            "Paragraph three stays.",
        ]
    )
    clause_text = docx.text
    # Matches `docx.text`'s own single-"\n" paragraph-break convention
    # (see `_doc_and_alignment`) so the final accept-all comparison below
    # is a plain, exact string match -- `diff_paragraphs` itself treats
    # single and double newlines as equivalent paragraph breaks either
    # way (its `_PARA_BREAK_RE` is `"\\n+"`).
    new_text = "Heading.\nParagraph one stays.\nParagraph three stays."
    cand = _multi_para_cand(clause_text, new_text)
    result = place_candidates(docx, alignment, [cand])
    assert result.appendix == []
    assert len(result.edits) == 1
    hunks = result.edits[0].hunks
    assert len(hunks) == 1
    assert hunks[0].inserted_text == ""
    # The snap reached all the way through the trailing space -- it's
    # included in what's actually deleted, not left behind.
    assert hunks[0].deleted_text == "Paragraph two is removed. "

    wr = write_docx(docx, result.edits, result.appendix)
    verify_round_trip(docx, result.edits, result.appendix, wr)
    assert cand.redline_id in wr.placed_redline_ids
    # No stray leftover paragraph: accepting reproduces `new_text` exactly.
    assert _expected_accept_text(docx, result.edits, result.appendix) == new_text


def test_all_deletes_labeled_plus_unlabeled_insert_with_heading_appendixes():
    """Fix 2 part 3 (third round): a gap where EVERY delete is an evidenced
    auto-numbered heading (here, the clause's OWN leading heading "5." is
    among them) and the insert carries no matching (or any) label at all.
    `_place_gap`'s Case A refuses to guess which surviving paragraph, if
    any, should inherit the deleted heading's numbering identity -- the
    whole redline goes to the appendix rather than silently dropping the
    clause's own numbered slot from the shared numId/ilvl sequence (which
    would shift every later sibling's rendered number down by one)."""
    docx, alignment, clause_text = _numpr_doc_and_alignment(
        [
            "Confidentiality. All information shared is confidential.",
            "Exceptions. None apply.",
        ],
        ["5.", "5.1"],
    )
    new_text = "A brand new unrelated paragraph with no number at all."
    cand = _multi_para_cand(clause_text, new_text)
    result = place_candidates(docx, alignment, [cand])
    assert result.edits == []
    assert len(result.appendix) == 1


def test_insert_between_run_on_halves_of_one_physical_paragraph():
    """Fix 2 (second round): when `paragraph_diff` splits ONE single,
    unbroken physical XML paragraph into two canonical paragraphs (a
    run-in sub-list item sharing one sentence with its heading, exactly
    like a real contract's "...the greater of" / "(i) the fees..."
    clause) and a redline tries to INSERT a brand-new paragraph strictly
    BETWEEN those two canonical halves, there is no genuine XML edge for
    the new paragraph to anchor on either side without risking a run-on
    into the surrounding sentence -- `_anchor_gap_inserts`'s own boundary
    checks (Fix 2, second round, blocking item 2) must catch this and
    send the whole redline to the appendix, a safe failure, rather than
    guess. No "." after "foxtrot" on either side -- that period would
    itself BE a real, mapped XML character sitting right at the split,
    which is a different (and already-covered) case, not this one."""
    xml_text = "Alpha bravo charlie delta echo foxtrot golf hotel."
    docx = read_docx(_build_docx(f"<w:p><w:r><w:t>{xml_text}</w:t></w:r></w:p>"))
    canonical_text = "Alpha bravo charlie delta echo foxtrot\n\ngolf hotel."
    alignment = align_document(canonical_text, docx)

    new_text = (
        "Alpha bravo charlie delta echo foxtrot\n\nA brand new inserted paragraph.\n\ngolf hotel."
    )
    cand = _multi_para_cand(canonical_text, new_text)
    result = place_candidates(docx, alignment, [cand])

    assert result.edits == []
    assert len(result.appendix) == 1
    assert result.appendix[0].redline_id == cand.redline_id


def test_paragraph_merge_places_cleanly():
    docx, alignment = _doc_and_alignment(
        ["Heading.", "Paragraph A text here.", "Paragraph B text here."]
    )
    clause_text = docx.text
    new_text = "Heading.\n\nParagraph A text here. Paragraph B text here."
    cand = _multi_para_cand(clause_text, new_text)
    result = place_candidates(docx, alignment, [cand])
    assert result.appendix == []
    assert len(result.edits) == 1

    wr = write_docx(docx, result.edits, result.appendix)
    verify_round_trip(docx, result.edits, result.appendix, wr)
    assert cand.redline_id in wr.placed_redline_ids
    # No stray leftover paragraph from the merge: accepting reproduces
    # `new_text` exactly (modulo `docx.text`'s own single-"\n" paragraph
    # -break convention -- see `_doc_and_alignment`).
    assert _expected_accept_text(docx, result.edits, result.appendix) == new_text.replace(
        "\n\n", "\n"
    )


def test_paragraph_split_places_cleanly():
    docx, alignment = _doc_and_alignment(["Heading.", "Sentence one. Sentence two continues."])
    clause_text = docx.text
    new_text = "Heading.\n\nSentence one.\n\nSentence two continues."
    cand = _multi_para_cand(clause_text, new_text)
    result = place_candidates(docx, alignment, [cand])
    assert result.appendix == []
    assert len(result.edits) == 1

    wr = write_docx(docx, result.edits, result.appendix)
    verify_round_trip(docx, result.edits, result.appendix, wr)
    assert cand.redline_id in wr.placed_redline_ids
    # No stray leftover paragraph from the split: accepting reproduces
    # `new_text` exactly (modulo `docx.text`'s own single-"\n" paragraph
    # -break convention -- see `_doc_and_alignment`).
    assert _expected_accept_text(docx, result.edits, result.appendix) == new_text.replace(
        "\n\n", "\n"
    )
    root = etree.fromstring(wr.document_xml)
    paragraph_texts = ["".join(t.text or "" for t in p.iter(f"{_W}t")) for p in root.iter(f"{_W}p")]
    assert "Sentence one." in paragraph_texts
    assert any("Sentence two continues" in p for p in paragraph_texts)


# -- Auto-number label handling (Fix 2 part 3): three cases -----------------


def _numpr_doc_and_alignment(bodies: list[str], numbers: list[str]):
    """Builds a docx where each paragraph in `bodies` carries a real
    `w:numPr` and NO literal number in its own XML text -- the canonical
    text (built by the caller) supplies the rendered number as literal
    text that has no XML counterpart, exactly like `test_docx_reader.py`'s
    own numbered-heading fixtures."""
    body_xml = "".join(_numpr_paragraph(b) for b in bodies)
    docx = read_docx(_build_docx(body_xml))
    canonical_text = "\n\n".join(f"{num} {b}" for num, b in zip(numbers, bodies, strict=True))
    alignment = align_document(canonical_text, docx)
    return docx, alignment, canonical_text


def test_auto_numbered_identical_label_strips_and_places():
    """Case 1: the label is IDENTICAL on both sides -- stripped from both
    before diffing/placing, body edit places cleanly."""
    docx, alignment, clause_text = _numpr_doc_and_alignment(
        ["Services. Supplier provides hosting services."], ["5."]
    )
    new_text = "5. Services. Supplier provides cloud hosting services."
    cand = _multi_para_cand(clause_text, new_text)
    result = place_candidates(docx, alignment, [cand])
    assert result.appendix == []
    assert len(result.edits) == 1
    wr = write_docx(docx, result.edits, result.appendix)
    verify_round_trip(docx, result.edits, result.appendix, wr)
    assert cand.redline_id in wr.placed_redline_ids
    assert b"cloud" in wr.document_xml
    # The invisible label itself was never touched -- no literal "5." in
    # any hunk's deleted/inserted text.
    assert all(
        "5." not in h.deleted_text and "5." not in h.inserted_text for h in result.edits[0].hunks
    )


def test_auto_numbered_whole_paragraph_delete_strips_old_label_only():
    """Case 2: a `delete_paragraph` op on a labeled paragraph -- the label
    is excluded from the OLD side's mapped range (nothing is placed for
    it specifically), and the paragraph still deletes cleanly as a whole
    -paragraph span."""
    docx, alignment, clause_text = _numpr_doc_and_alignment(
        [
            "Services. Supplier provides hosting services.",
            "Exceptions. None apply.",
        ],
        ["5.", "5.1"],
    )
    new_text = "5. Services. Supplier provides hosting services."
    cand = _multi_para_cand(clause_text, new_text)
    result = place_candidates(docx, alignment, [cand])
    assert result.appendix == []
    assert len(result.edits) == 1
    wr = write_docx(docx, result.edits, result.appendix)
    verify_round_trip(docx, result.edits, result.appendix, wr)
    assert cand.redline_id in wr.placed_redline_ids


def test_auto_numbered_same_label_rewrite_reuses_the_numbered_paragraph():
    """Fix 2 part 3 (second round): rewriting an auto-numbered paragraph's
    BODY so thoroughly that `diff_paragraphs`'s similarity threshold no
    longer pairs it (producing a `delete_paragraph` + `insert_paragraph`
    instead of a `paired` op) must still reuse the real numbered
    paragraph as the edit target when both carry the IDENTICAL label --
    never delete the numbered paragraph outright and insert a literal
    "5. ..." paragraph with no numbering at all, which would leave the
    label visible as plain text and misnumber every following
    auto-numbered item."""
    docx, alignment, clause_text = _numpr_doc_and_alignment(
        [
            "Confidentiality. All information shared under this agreement by "
            "either party is confidential and must not be disclosed to any "
            "third party under any circumstance without prior written consent."
        ],
        ["5."],
    )
    new_text = (
        "5. Something entirely different that bears no resemblance whatsoever "
        "to the original clause language, replaced wholesale for this test."
    )
    cand = _multi_para_cand(clause_text, new_text)

    from app.services.export.paragraph_diff import diff_paragraphs

    ops = diff_paragraphs(clause_text, new_text)
    assert [op.kind for op in ops] == ["delete_paragraph", "insert_paragraph"], (
        "fixture must be dissimilar enough to fall below the pairing threshold "
        "for this test to actually exercise the gap-matching path"
    )

    result = place_candidates(docx, alignment, [cand])
    assert result.appendix == []
    assert len(result.edits) == 1
    wr = write_docx(docx, result.edits, result.appendix)
    verify_round_trip(docx, result.edits, result.appendix, wr)
    assert cand.redline_id in wr.placed_redline_ids
    assert b"Something entirely different" in wr.document_xml
    # No literal "5." was ever inserted as real text, and the original
    # paragraph's own numPr survives untouched -- exactly one numPr in
    # the whole document, still on the one real paragraph.
    assert all(
        "5." not in h.deleted_text and "5." not in h.inserted_text for h in result.edits[0].hunks
    )
    assert wr.document_xml.count(b"<w:numPr>") == 1


def test_auto_numbered_label_genuinely_differs_appendixes_whole_redline():
    """Case 3: the heading's own number changed between old and new --
    don't guess at what that means structurally; appendix the whole
    redline."""
    docx, alignment, clause_text = _numpr_doc_and_alignment(
        ["Services. Supplier provides hosting services."], ["5."]
    )
    new_text = "6. Services. Supplier provides cloud hosting services."
    cand = _multi_para_cand(clause_text, new_text)
    result = place_candidates(docx, alignment, [cand])
    assert result.edits == []
    assert len(result.appendix) == 1
    assert result.appendix[0].redline_id == cand.redline_id


# ---------------------------------------------------------------------------
# `_heading_body_split_hunk` (run-in clause heading/numbering-loss fix):
# a literal (non-`w:numPr`) heading sharing one physical paragraph with
# the clause's own body, where a wholesale body rewrite scores below
# `paragraph_diff._SIMILARITY_THRESHOLD` and so comes through as a
# `delete_paragraph` + `insert_paragraph` pair rather than a `paired` op.
# ---------------------------------------------------------------------------

_RUNIN_OLD_BODY = (
    "Body text here that is moderately long and describes termination "
    "provisions for this agreement in detail."
)
_RUNIN_NEW_BODY = (
    "A completely different rewritten body sentence now covers something "
    "unrelated about liability instead of termination at all."
)
_RUNIN_HEADING = "5. Term"


def _runin_doc_and_alignment(heading: str = _RUNIN_HEADING, body: str = _RUNIN_OLD_BODY):
    """One physical paragraph with TWO runs: a bold heading run (ending
    in its own ". " separator) and a plain body run -- the literal-text
    run-in shape this fix targets (never a `w:numPr` label)."""
    body_xml = (
        f'<w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve">{heading}. </w:t></w:r>'
        f"<w:r><w:t>{body}</w:t></w:r>"
    )
    docx = read_docx(_build_docx(f"<w:p>{body_xml}</w:p>"))
    alignment = align_document(docx.text, docx)
    return docx, alignment


def _runin_cand(clause_text: str, new_text: str, *, heading_text: str | None = _RUNIN_HEADING):
    return RedlineCandidate(
        redline_id=_rid(),
        label="Term",
        status="accepted",
        is_insertion=False,
        proposed_text=new_text,
        clause_char_start=0,
        clause_char_end=len(clause_text),
        clause_text=clause_text,
        replacement_text=new_text,
        stored_tracked_changes=(),
        heading_text=heading_text,
    )


def test_runin_heading_body_split_preserves_heading_run_and_formatting():
    """The fix's own target case: the heading survives verbatim, the body
    is wholesale-rewritten below the pairing threshold. The heading's own
    run must come through completely untouched (no `w:ins`/`w:del`
    wrapping it at all, bold preserved) and only the body is tracked."""
    docx, alignment = _runin_doc_and_alignment()
    clause_text = docx.text
    new_text = f"{_RUNIN_HEADING}. {_RUNIN_NEW_BODY}"

    from app.services.export.paragraph_diff import diff_paragraphs

    ops = diff_paragraphs(clause_text, new_text)
    assert [op.kind for op in ops] == ["delete_paragraph", "insert_paragraph"], (
        "fixture must be dissimilar enough to fall below the pairing threshold "
        "for this test to actually exercise the heading/body-split path"
    )

    cand = _runin_cand(clause_text, new_text)
    result = place_candidates(docx, alignment, [cand])
    assert result.appendix == []
    assert len(result.edits) == 1
    hunks = result.edits[0].hunks
    assert len(hunks) == 1
    assert _RUNIN_HEADING not in hunks[0].deleted_text
    assert _RUNIN_HEADING not in hunks[0].inserted_text
    assert hunks[0].deleted_text.strip() == _RUNIN_OLD_BODY
    assert hunks[0].inserted_text.strip() == _RUNIN_NEW_BODY

    wr = write_docx(docx, result.edits, result.appendix)
    verify_round_trip(docx, result.edits, result.appendix, wr)
    assert cand.redline_id in wr.placed_redline_ids

    root = etree.fromstring(wr.document_xml)
    p = next(iter(root.iter(f"{_W}p")))
    literal_runs = [
        r for r in p.iter(f"{_W}r") if r.getparent().tag not in (f"{_W}ins", f"{_W}del")
    ]
    assert literal_runs, "expected the heading's own run to pass through literally untouched"
    heading_rpr = literal_runs[0].find(f"{_W}rPr")
    assert heading_rpr is not None and heading_rpr.find(f"{_W}b") is not None, (
        "expected the heading run's own bold formatting to be preserved"
    )
    for tracked in p.iter(f"{_W}ins", f"{_W}del"):
        tracked_text = "".join(t.text or "" for t in tracked.iter(f"{_W}t", f"{_W}delText"))
        assert _RUNIN_HEADING not in tracked_text


def test_runin_heading_body_split_falls_through_when_heading_text_is_none():
    """Without `heading_text` set (an older/unresolved clause snapshot),
    this fix's own branch must never fire -- same whole-paragraph-replace
    host behaviour as before this fix existed."""
    docx, alignment = _runin_doc_and_alignment()
    clause_text = docx.text
    new_text = f"{_RUNIN_HEADING}. {_RUNIN_NEW_BODY}"
    cand = _runin_cand(clause_text, new_text, heading_text=None)
    result = place_candidates(docx, alignment, [cand])
    assert result.appendix == []
    assert len(result.edits) == 1
    hunks = result.edits[0].hunks
    assert len(hunks) == 1
    # The OLD (whole-paragraph-replace) behaviour: the heading text is
    # part of the single combined delete+insert span.
    assert _RUNIN_HEADING in hunks[0].deleted_text
    assert _RUNIN_HEADING in hunks[0].inserted_text


def test_runin_heading_body_split_falls_through_when_heading_itself_changed():
    """A genuinely different heading on the new side must never be
    silently treated as "the same heading, body rewritten" -- falls
    through to the existing whole-paragraph-replace host path, same as
    today's behaviour for a changed numbered heading."""
    docx, alignment = _runin_doc_and_alignment()
    clause_text = docx.text
    new_text = f"6. Termination. {_RUNIN_NEW_BODY}"
    cand = _runin_cand(clause_text, new_text)
    result = place_candidates(docx, alignment, [cand])
    assert result.appendix == []
    assert len(result.edits) == 1
    hunks = result.edits[0].hunks
    assert len(hunks) == 1
    assert hunks[0].deleted_text.strip() == f"{_RUNIN_HEADING}. {_RUNIN_OLD_BODY}".strip()
    assert hunks[0].inserted_text == new_text


def test_runin_heading_body_split_falls_through_on_different_separator():
    """The new side keeps the same heading words but uses a different
    separator (": " instead of ". ") -- not evidence of "the same
    heading, same separator, body rewritten"; falls through unchanged."""
    docx, alignment = _runin_doc_and_alignment()
    clause_text = docx.text
    new_text = f"{_RUNIN_HEADING}: {_RUNIN_NEW_BODY}"
    cand = _runin_cand(clause_text, new_text)
    result = place_candidates(docx, alignment, [cand])
    assert result.appendix == []
    assert len(result.edits) == 1
    hunks = result.edits[0].hunks
    assert len(hunks) == 1
    assert _RUNIN_HEADING in hunks[0].deleted_text
    assert _RUNIN_HEADING in hunks[0].inserted_text


def test_runin_heading_body_split_falls_through_on_heading_only_paragraph():
    """A clause whose heading paragraph has no body of its own at all
    (the `msa_styled` shape, heading alone in its own paragraph) must
    not have anything "split off" -- nothing to split, falls through."""
    docx = read_docx(
        _build_docx(
            '<w:p><w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve">5. Term</w:t></w:r></w:p>'
            "<w:p><w:r><w:t>Body paragraph on its own now.</w:t></w:r></w:p>"
        )
    )
    alignment = align_document(docx.text, docx)
    clause_text = docx.text
    new_text = "5. Term\n\nA completely different rewritten body sentence instead."
    cand = _runin_cand(clause_text, new_text, heading_text="5. Term")
    result = place_candidates(docx, alignment, [cand])
    assert result.appendix == []
    assert len(result.edits) == 1


def test_runin_heading_body_split_falls_through_on_non_first_paragraph():
    """A later paragraph that happens to start with the same words as
    the clause's own heading must never be mistaken for the heading --
    only `old_para_index == 0`/`new_para_index == 0` qualify."""
    docx, alignment = _doc_and_alignment(
        [
            "5. Term.",
            (
                "5. Term also appears here as ordinary body prose that just "
                "happens to repeat those words, followed by much more unrelated "
                "detail about something else entirely to push similarity down."
            ),
        ]
    )
    clause_text = docx.text
    new_text = (
        "5. Term.\n\n5. Term appears again, but now the rest of this paragraph "
        "has been wholesale-rewritten into something unrelated about liability."
    )
    cand = _runin_cand(clause_text, new_text, heading_text="5. Term")

    from app.services.export.paragraph_diff import diff_paragraphs

    ops = diff_paragraphs(clause_text, new_text)
    assert [op.kind for op in ops] == [
        "paired",
        "delete_paragraph",
        "insert_paragraph",
    ], "fixture shape must leave paragraph 1 (not 0) as the below-threshold gap"

    result = place_candidates(docx, alignment, [cand])
    assert result.appendix == []
    assert len(result.edits) == 1
    hunks = result.edits[0].hunks
    # The non-first paragraph's own hunk still carries the repeated
    # "5. Term" text inside its tracked change -- it was never split off.
    combined = "".join(h.deleted_text for h in hunks) + "".join(h.inserted_text for h in hunks)
    assert "5. Term appears again" in combined or "5. Term also appears" in combined


def test_runin_heading_body_split_falls_through_on_two_to_one_gap():
    """Two old paragraphs collapsing into one new paragraph (even though
    the surviving new paragraph starts with the heading) is explicitly
    OUT OF SCOPE for this narrow fix -- `len(deletes) == 1` gates this
    out, falling through to the existing (unchanged) host-replace path."""
    docx, alignment = _doc_and_alignment(
        [f"{_RUNIN_HEADING}. {_RUNIN_OLD_BODY}", "A second paragraph that also gets removed."]
    )
    clause_text = docx.text
    new_text = f"{_RUNIN_HEADING}. {_RUNIN_NEW_BODY}"
    cand = _runin_cand(clause_text, new_text)

    from app.services.export.paragraph_diff import diff_paragraphs

    ops = diff_paragraphs(clause_text, new_text)
    assert [op.kind for op in ops] == ["delete_paragraph", "delete_paragraph", "insert_paragraph"]

    result = place_candidates(docx, alignment, [cand])
    assert result.appendix == []
    assert len(result.edits) == 1
    # Old (host-replace) behaviour: the heading text is part of the
    # combined delete span, not split off into its own untouched run.
    combined_deleted = "".join(h.deleted_text for h in result.edits[0].hunks)
    assert _RUNIN_HEADING in combined_deleted


def test_runin_heading_body_split_falls_through_on_one_to_two_gap():
    """One old (run-in) paragraph splitting into two new paragraphs is
    also out of scope -- `len(inserts) == 1` gates this out the same
    way."""
    docx, alignment = _runin_doc_and_alignment()
    clause_text = docx.text
    new_text = f"{_RUNIN_HEADING}. {_RUNIN_NEW_BODY}\n\nAnd a brand new second paragraph entirely."
    cand = _runin_cand(clause_text, new_text)

    from app.services.export.paragraph_diff import diff_paragraphs

    ops = diff_paragraphs(clause_text, new_text)
    assert [op.kind for op in ops] == ["delete_paragraph", "insert_paragraph", "insert_paragraph"]

    result = place_candidates(docx, alignment, [cand])
    assert result.appendix == []
    assert len(result.edits) == 1
    combined_inserted = "".join(h.inserted_text for h in result.edits[0].hunks)
    assert _RUNIN_HEADING in combined_inserted


# ---------------------------------------------------------------------------
# Reconstruction-verification gate
# ---------------------------------------------------------------------------


def _placed_from(clause_text: str, span: str, new_text: str) -> _PlacedOp:
    """Builds a `_PlacedOp` with a real `Hunk` whose `deleted_text` is the
    exact canonical slice for `span` (so the gate's deleted-text check
    passes) and whose `inserted_text` is `new_text` -- `xml_start`/
    `xml_end` are arbitrary non-equal ints (the gate only cares whether
    they're equal, i.e. a pure insertion)."""
    start = clause_text.index(span)
    end = start + len(span)
    return _PlacedOp(
        Hunk(xml_start=start, xml_end=end, deleted_text=span, inserted_text=new_text),
        start,
        end,
    )


def test_verify_reconstruction_accepts_a_correct_splice():
    # `alignment` is unused by any op below (none is a pure insertion),
    # but the gate now always requires one -- a real one from
    # `_doc_and_alignment` stands in; its own text need not match
    # `clause_text` exactly for that reason.
    _, alignment = _doc_and_alignment(["Heading.", "Body one.", "Body two."])
    clause_text = "Heading.\n\nBody one.\n\nBody two."
    placed = [
        _placed_from(clause_text, "Heading.", "Heading."),
        _placed_from(clause_text, "Body one.", "Body ONE edited."),
        _placed_from(clause_text, "Body two.", "Body two."),
    ]
    replacement_text = "Heading.\n\nBody ONE edited.\n\nBody two."
    assert _verify_reconstruction(placed, clause_text, replacement_text, alignment, 0) is True


def test_verify_reconstruction_catches_a_deliberately_broken_hunk_set():
    """A hand-built, deliberately-wrong set of `_PlacedOp`s (one hunk's own
    `inserted_text` doesn't match what `replacement_text` actually says)
    must be caught -- confirming the gate is a real safety net, not a
    tautology that always agrees with whatever hunks were built."""
    _, alignment = _doc_and_alignment(["Heading.", "Body one.", "Body two."])
    clause_text = "Heading.\n\nBody one.\n\nBody two."
    placed = [
        _placed_from(clause_text, "Heading.", "Heading."),
        _placed_from(
            clause_text, "Body one.", "Something else entirely -- not what replacement says."
        ),
        _placed_from(clause_text, "Body two.", "Body two."),
    ]
    replacement_text = "Heading.\n\nBody ONE edited.\n\nBody two."
    assert _verify_reconstruction(placed, clause_text, replacement_text, alignment, 0) is False


def test_verify_reconstruction_catches_a_deleted_text_mismatch():
    """A hunk whose own `deleted_text` disagrees with the canonical slice
    it claims to cover (e.g. a corrupted XML-offset mapping that grabbed
    the wrong span) must also be caught, independent of whether the
    splice itself happens to still line up."""
    _, alignment = _doc_and_alignment(["Heading.", "Body one.", "Body two."])
    clause_text = "Heading.\n\nBody one.\n\nBody two."
    placed = [
        _placed_from(clause_text, "Heading.", "Heading."),
        _PlacedOp(
            Hunk(
                xml_start=10,
                xml_end=19,
                deleted_text="Something entirely different.",
                inserted_text="Body ONE edited.",
            ),
            clause_text.index("Body one."),
            clause_text.index("Body one.") + len("Body one."),
        ),
        _placed_from(clause_text, "Body two.", "Body two."),
    ]
    replacement_text = "Heading.\n\nBody ONE edited.\n\nBody two."
    assert _verify_reconstruction(placed, clause_text, replacement_text, alignment, 0) is False


def test_verify_reconstruction_catches_a_pure_insertion_with_wrong_xml_start():
    """The gap this fix closes: part (b) only splices `inserted_text`
    into the CANONICAL side -- for a PURE INSERTION hunk (`xml_start ==
    xml_end`, nothing deleted), nothing previously checked that its
    `xml_start` actually corresponds to the claimed clause-relative
    `old_start` in the REAL XML document. A hunk with the exact right
    `inserted_text` but an `xml_start` pointing at a totally different
    part of the document must now be caught (part (c)), while the
    correct hunk -- same `inserted_text`, the real mapped `xml_start` --
    must still be accepted."""
    docx, alignment = _doc_and_alignment(
        ["First paragraph.", "Second paragraph.", "Third paragraph."]
    )
    clause_text = docx.text
    replacement_text = clause_text.replace(
        "Third paragraph.", "NEW INSERTED TEXT\nThird paragraph."
    )
    third_start = clause_text.index("Third paragraph.")

    mapped = alignment.map_point(third_start)
    assert mapped is not None
    correct_point = mapped[0] if mapped[1] == "before" else mapped[0] + 1

    correct_hunk = Hunk(
        xml_start=correct_point,
        xml_end=correct_point,
        deleted_text="",
        inserted_text="NEW INSERTED TEXT\n",
    )
    # Same `inserted_text`, but an `xml_start` nowhere near `third_start`
    # -- the real-world shape of the bug this gate must now catch.
    mutated_hunk = Hunk(
        xml_start=5, xml_end=5, deleted_text="", inserted_text="NEW INSERTED TEXT\n"
    )

    placed_correct = [_PlacedOp(correct_hunk, third_start, third_start)]
    placed_mutated = [_PlacedOp(mutated_hunk, third_start, third_start)]

    assert (
        _verify_reconstruction(placed_correct, clause_text, replacement_text, alignment, 0) is True
    )
    assert (
        _verify_reconstruction(placed_mutated, clause_text, replacement_text, alignment, 0) is False
    )


def test_verify_reconstruction_pure_insertion_window_is_exactly_between_neighbors():
    """Pins the exact boundary of part (c)'s window, rather than relying
    on mutated offsets (like `5`/`0` elsewhere in this file) that happen
    to be far enough away to fail: for a clause that does NOT start at
    the document's own canonical offset 0 (`clause_char_start != 0`,
    exercising that this is a whole-document offset computation, not a
    clause-relative one), every possible `xml_start` is tried for a pure
    insertion claiming to sit right before "Third paragraph.", and the
    accepted set must be exactly `[left_xml, right_xml]` inclusive --
    `left_xml` is the mapped index of the synthetic paragraph separator
    immediately before the insertion point (one past the real "."
    before it, under this fixture's 1:1 canonical/XML identity mapping),
    up to and including `right_xml`, the mapped index of the real char
    at/after it."""
    docx, alignment = _doc_and_alignment(
        ["A leading paragraph.", "First paragraph.", "Second paragraph.", "Third paragraph."]
    )
    clause_text = docx.text
    clause_char_start = clause_text.index("First paragraph.")
    clause_text = clause_text[clause_char_start:]
    third_start = clause_text.index("Third paragraph.")  # clause-relative

    abs_third_start = clause_char_start + third_start
    # 1:1 canonical/XML mapping (see `_doc_and_alignment`'s own docstring
    # note): the synthetic separator right before "Third paragraph." maps
    # to its own index directly, which equals production's own
    # whitespace-skipping walk result (the mapped "." of "Second
    # paragraph." plus one) exactly, since the two chars are adjacent.
    left_xml = alignment.canonical_to_xml[abs_third_start - 1]
    right_xml = alignment.canonical_to_xml[abs_third_start]  # "T" of "Third paragraph."

    accepted: list[int] = []
    for x in range(len(docx.chars) + 1):
        hunk = Hunk(xml_start=x, xml_end=x, deleted_text="", inserted_text="X")
        placed = [_PlacedOp(hunk, third_start, third_start)]
        replacement_text = clause_text[:third_start] + "X" + clause_text[third_start:]
        if _verify_reconstruction(
            placed, clause_text, replacement_text, alignment, clause_char_start
        ):
            accepted.append(x)

    assert accepted == list(range(left_xml, right_xml + 1))


def test_pure_insertion_with_wrong_xml_start_sends_whole_redline_to_appendix(monkeypatch):
    """End-to-end version of the same gap, through the real builder path:
    if `_anchor_gap_inserts` (or any other pure-insertion builder) ever
    handed back a `Hunk` with the right `inserted_text` but an `xml_start`
    that doesn't correspond to its claimed clause-relative position, the
    gate must catch it and appendix the whole redline -- not place
    correct text at a wrong spot in the real exported document."""
    import app.services.export.selection as selection_mod

    docx, alignment = _doc_and_alignment(["First paragraph.", "Second paragraph."])
    clause_text = docx.text
    new_text = "First paragraph.\n\nA brand new inserted paragraph.\n\nSecond paragraph."
    cand = _multi_para_cand(clause_text, new_text)

    # Sanity: without corruption, this redline places cleanly.
    hunks = _place_ordinary_redline(docx, alignment, cand)
    assert hunks is not None

    real_anchor_gap_inserts = selection_mod._anchor_gap_inserts

    def _mutating_anchor_gap_inserts(alignment_arg, cand_arg, ops, start_i, end_i, inserts):
        result = real_anchor_gap_inserts(alignment_arg, cand_arg, ops, start_i, end_i, inserts)
        if result is None:
            return None
        mutated_hunk = Hunk(
            xml_start=0,
            xml_end=0,
            deleted_text="",
            inserted_text=result.hunk.inserted_text,
        )
        return _PlacedOp(mutated_hunk, result.old_start, result.old_end, result.label_len)

    monkeypatch.setattr(selection_mod, "_anchor_gap_inserts", _mutating_anchor_gap_inserts)

    result = place_candidates(docx, alignment, [cand])
    assert result.edits == []
    assert len(result.appendix) == 1
    assert result.appendix[0].redline_id == cand.redline_id


def test_place_ordinary_redline_appendixes_when_a_hunk_is_corrupted(monkeypatch):
    """If a bug ever corrupted a `Hunk`'s own `inserted_text` AFTER
    `_place_paired_paragraph` built it but before the redline was placed,
    the reconstruction gate must still catch it, end to end, through
    `place_candidates` -- proving the gate actually inspects the real
    `Hunk` objects rather than a parallel, independently-recomputed
    description of what they "should" contain (which would pass even
    when the real hunks are wrong)."""
    import app.services.export.selection as selection_mod

    docx, alignment = _doc_and_alignment(["Heading.", "Body text here."])
    clause_text = docx.text
    new_text = "Heading.\n\nBody text edited."
    cand = _multi_para_cand(clause_text, new_text)

    # Sanity: without corruption, this redline places cleanly.
    hunks = _place_ordinary_redline(docx, alignment, cand)
    assert hunks is not None

    real_place_paired_paragraph = selection_mod._place_paired_paragraph

    def _corrupting_place_paired_paragraph(docx_arg, alignment_arg, cand_arg, op):
        result = real_place_paired_paragraph(docx_arg, alignment_arg, cand_arg, op)
        if result is None:
            return None
        placed, tail_reaches_end = result
        if placed:
            last = placed[-1]
            corrupted_hunk = Hunk(
                xml_start=last.hunk.xml_start,
                xml_end=last.hunk.xml_end,
                deleted_text=last.hunk.deleted_text,
                inserted_text=last.hunk.inserted_text + " CORRUPTED",
            )
            placed = [*placed[:-1], _PlacedOp(corrupted_hunk, last.old_start, last.old_end)]
        return placed, tail_reaches_end

    monkeypatch.setattr(
        selection_mod, "_place_paired_paragraph", _corrupting_place_paired_paragraph
    )

    result = place_candidates(docx, alignment, [cand])
    assert result.edits == []
    assert len(result.appendix) == 1
    assert result.appendix[0].redline_id == cand.redline_id
