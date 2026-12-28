"""Tests for the DOCX writer + verify (export module 2).

Hand-builds small .docx zips the same way `test_docx_reader.py` does
(reusing its `_build_docx` fixture helper directly rather than reinventing
it), runs them through `read_docx` to get a `DocxDocument`, builds
`Hunk`/`RedlineEdit`/`AppendixItem` inputs located via text search on
`docx.text` (never hardcoded indices), calls `write_docx`, and checks both
the resulting XML structurally and -- most importantly -- that
`verify_round_trip` actually passes on every good case and actually raises
on a deliberately corrupted one.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from lxml import etree

from app.services.export.docx_reader import read_docx
from app.services.export.docx_writer import (
    AppendixItem,
    Hunk,
    RedlineEdit,
    VerificationFailedError,
    repackage,
    verify_round_trip,
    write_docx,
)
from tests.unit.test_docx_reader import _build_docx

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W = f"{{{_W_NS}}}"

_FIXTURE_DOCS = Path(__file__).resolve().parents[1] / "fixtures" / "ingest" / "documents"


def _rid() -> uuid.UUID:
    return uuid.uuid4()


def _assert_structural_invariants(result) -> None:
    root = etree.fromstring(result.document_xml)
    # Deleted text must never sit in a plain w:t under our own w:del --
    # Word expects w:delText there.
    for del_el in root.iter(f"{_W}del"):
        for t in del_el.iter(f"{_W}t"):
            raise AssertionError(f"found <w:t> under <w:del>: {t.text!r}")
    # A newly-inserted paragraph must be ins-marked at the mark level, not
    # just float its w:ins content straight under w:body.
    body = root.find(f"{_W}body")
    for child in body:
        if child.tag == f"{_W}ins":
            raise AssertionError("found a <w:ins> as a direct child of <w:body>")
    # Schema order: pPr must be p's first child; rPr must come before
    # sectPr/pPrChange inside pPr.
    for p in root.iter(f"{_W}p"):
        children = [c for c in p if isinstance(c.tag, str)]
        ppr_positions = [i for i, c in enumerate(children) if c.tag == f"{_W}pPr"]
        if ppr_positions:
            assert ppr_positions == [0], "pPr must be the first child of its <w:p>"
            ppr = children[0]
            ppr_children = [c for c in ppr if isinstance(c.tag, str)]
            rpr_idx = next((i for i, c in enumerate(ppr_children) if c.tag == f"{_W}rPr"), None)
            bad_idx = next(
                (
                    i
                    for i, c in enumerate(ppr_children)
                    if c.tag in (f"{_W}sectPr", f"{_W}pPrChange")
                ),
                None,
            )
            if rpr_idx is not None and bad_idx is not None:
                assert rpr_idx < bad_idx, "rPr must come before sectPr/pPrChange inside pPr"


def _write_and_verify(docx, edits, appendix):
    result = write_docx(docx, edits, appendix)
    verify_round_trip(docx, edits, appendix, result)
    _assert_structural_invariants(result)
    return result


def _final_tree(result):
    return etree.fromstring(result.document_xml)


def _all_text(root) -> str:
    # Plain structural helper for assertions independent of the reader --
    # just concatenates every w:t/w:delText for quick sanity checks.
    parts = []
    for el in root.iter():
        if el.tag in (f"{_W}t", f"{_W}delText") and el.text:
            parts.append(el.text)
    return "".join(parts)


# ---------------------------------------------------------------------------
# 1. Simple in-paragraph replace
# ---------------------------------------------------------------------------


def test_simple_in_paragraph_replace():
    body = "<w:p><w:r><w:t>The quick brown fox jumps.</w:t></w:r></w:p>"
    docx = read_docx(_build_docx(body))
    start = docx.text.index("brown")
    end = start + len("brown")
    hunk = Hunk(xml_start=start, xml_end=end, deleted_text="brown", inserted_text="red")
    edit = RedlineEdit(redline_id=_rid(), label="S1", hunks=[hunk])

    result = _write_and_verify(docx, [edit], [])
    assert result.placed_redline_ids == [edit.redline_id]
    assert result.appendix_redline_ids == []

    root = _final_tree(result)
    assert "red" in _all_text(root)
    del_texts = [e.text for e in root.iter(f"{_W}delText")]
    assert "brown" in del_texts


# ---------------------------------------------------------------------------
# 2. Pure insertion mid-paragraph
# ---------------------------------------------------------------------------


def test_pure_insertion_mid_paragraph():
    body = "<w:p><w:r><w:t>Hello world</w:t></w:r></w:p>"
    docx = read_docx(_build_docx(body))
    point = docx.text.index(" world")
    hunk = Hunk(xml_start=point, xml_end=point, deleted_text="", inserted_text=" there")
    edit = RedlineEdit(redline_id=_rid(), label="S1", hunks=[hunk])

    result = _write_and_verify(docx, [edit], [])
    root = _final_tree(result)
    ins_texts = [e.text for e in root.iter(f"{_W}t") if e.getparent().getparent().tag == f"{_W}ins"]
    assert " there" in ins_texts


# ---------------------------------------------------------------------------
# 3. Whole-paragraph delete
# ---------------------------------------------------------------------------


def test_whole_paragraph_delete():
    body = (
        "<w:p><w:r><w:t>Keep me.</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Delete me entirely.</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Keep me too.</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    assert len(docx.paragraphs) == 3
    # Locate paragraph 1's content bounds via its own text.
    target_text = "Delete me entirely."
    start = docx.text.index(target_text)
    end = start + len(target_text)
    hunk = Hunk(xml_start=start, xml_end=end, deleted_text=target_text, inserted_text="")
    edit = RedlineEdit(redline_id=_rid(), label="S2", hunks=[hunk])

    result = _write_and_verify(docx, [edit], [])
    root = _final_tree(result)
    # The middle paragraph's own mark must be stamped deleted.
    paragraphs = root.find(f"{_W}body").findall(f"{_W}p")
    assert len(paragraphs) == 3
    mark = paragraphs[1].find(f"{_W}pPr/{_W}rPr/{_W}del")
    assert mark is not None


# ---------------------------------------------------------------------------
# 4. Multi-paragraph insert ("\n\n" in inserted_text)
# ---------------------------------------------------------------------------


def test_multi_paragraph_insert_at_paragraph_end():
    body = (
        "<w:p><w:r><w:t>First paragraph.</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Second paragraph.</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    point = docx.text.index("First paragraph.") + len("First paragraph.")
    hunk = Hunk(
        xml_start=point,
        xml_end=point,
        deleted_text="",
        inserted_text=" New one.\n\nNew two.",
    )
    edit = RedlineEdit(redline_id=_rid(), label="S1a", hunks=[hunk])

    result = _write_and_verify(docx, [edit], [])
    root = _final_tree(result)
    paragraphs = root.find(f"{_W}body").findall(f"{_W}p")
    # Original 2 + 1 new paragraph for "New two."
    assert len(paragraphs) == 3
    assert "New two." in _all_text(root)


# ---------------------------------------------------------------------------
# 5. Two independent redlines, non-interfering indices
# ---------------------------------------------------------------------------


def test_two_redlines_independent_indices():
    body = "<w:p><w:r><w:t>Alpha bravo charlie delta echo.</w:t></w:r></w:p>"
    docx = read_docx(_build_docx(body))
    s1 = docx.text.index("bravo")
    e1 = s1 + len("bravo")
    s2 = docx.text.index("delta")
    e2 = s2 + len("delta")
    edit1 = RedlineEdit(
        redline_id=_rid(),
        label="A",
        hunks=[Hunk(xml_start=s1, xml_end=e1, deleted_text="bravo", inserted_text="BRAVO")],
    )
    edit2 = RedlineEdit(
        redline_id=_rid(),
        label="B",
        hunks=[Hunk(xml_start=s2, xml_end=e2, deleted_text="delta", inserted_text="DELTA")],
    )

    result = _write_and_verify(docx, [edit1, edit2], [])
    assert set(result.placed_redline_ids) == {edit1.redline_id, edit2.redline_id}
    root = _final_tree(result)
    text = _all_text(root)
    assert "BRAVO" in text and "DELTA" in text


# ---------------------------------------------------------------------------
# 6. Table-touching hunk refused to appendix
# ---------------------------------------------------------------------------


def test_hunk_touching_table_refused_to_appendix():
    body = (
        "<w:p><w:r><w:t>Before table.</w:t></w:r></w:p>"
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Cell text.</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
    )
    docx = read_docx(_build_docx(body))
    # A genuine whole-paragraph span covering BOTH paragraphs exactly --
    # this exercises the table-mismatch rule specifically (touched
    # paragraphs with mixed in_table_cell), not the unrelated "stray
    # separator inside a non-whole span" rejection a sloppier range would
    # also trigger for the wrong reason.
    start = 0
    end = len(docx.text)
    hunk = Hunk(xml_start=start, xml_end=end, deleted_text=docx.text, inserted_text="")
    edit = RedlineEdit(redline_id=_rid(), label="T1", hunks=[hunk], proposed_text="")

    result = _write_and_verify(docx, [edit], [])
    assert result.placed_redline_ids == []
    assert result.appendix_redline_ids == [edit.redline_id]


# ---------------------------------------------------------------------------
# 7. Hunk deleting a table cell's last paragraph refused to appendix
# ---------------------------------------------------------------------------


def test_hunk_deleting_cells_last_paragraph_refused():
    body = (
        "<w:tbl><w:tr><w:tc>"
        "<w:p><w:r><w:t>Only paragraph in cell.</w:t></w:r></w:p>"
        "</w:tc></w:tr></w:tbl>"
    )
    docx = read_docx(_build_docx(body))
    text = "Only paragraph in cell."
    start = docx.text.index(text)
    end = start + len(text)
    hunk = Hunk(xml_start=start, xml_end=end, deleted_text=text, inserted_text="")
    edit = RedlineEdit(redline_id=_rid(), label="T2", hunks=[hunk], proposed_text="(deleted)")

    result = _write_and_verify(docx, [edit], [])
    assert result.placed_redline_ids == []
    assert result.appendix_redline_ids == [edit.redline_id]


# ---------------------------------------------------------------------------
# 8. Appendix-only call, no placeable hunks at all
# ---------------------------------------------------------------------------


def test_appendix_only_call():
    body = "<w:p><w:r><w:t>Just some text.</w:t></w:r></w:p>"
    docx = read_docx(_build_docx(body))
    item = AppendixItem(redline_id=_rid(), label="Clause 9", proposed_text="Proposed wording here.")

    result = _write_and_verify(docx, [], [item])
    assert result.placed_redline_ids == []
    # Already-appendix items passed in by the caller are echoed back.
    assert result.appendix_redline_ids == [item.redline_id]
    root = _final_tree(result)
    text = _all_text(root)
    assert "Items requiring manual review" in text
    assert "Clause 9" in text
    assert "Proposed wording here." in text


# ---------------------------------------------------------------------------
# 9. Empty-text run preserved
# ---------------------------------------------------------------------------


def test_empty_text_run_preserved_inside_hunk_span():
    body = (
        "<w:p><w:r><w:t>Hello </w:t></w:r>"
        '<w:r><w:commentReference w:id="1"/></w:r>'
        "<w:r><w:t>world</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    assert docx.text == "Hello world"
    start = docx.text.index("Hello")
    end = start + len("Hello world")
    hunk = Hunk(xml_start=start, xml_end=end, deleted_text="Hello world", inserted_text="Goodbye")
    edit = RedlineEdit(redline_id=_rid(), label="E1", hunks=[hunk])

    result = _write_and_verify(docx, [edit], [])
    root = _final_tree(result)
    comment_refs = list(root.iter(f"{_W}commentReference"))
    assert len(comment_refs) == 1  # still present, untouched


# ---------------------------------------------------------------------------
# 10. Double-numbering avoidance
# ---------------------------------------------------------------------------


def test_double_numbering_avoided_for_literally_numbered_insert():
    body = (
        '<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>'
        "<w:r><w:t>First item.</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    point = docx.text.index("First item.") + len("First item.")
    hunk = Hunk(
        xml_start=point,
        xml_end=point,
        deleted_text="",
        inserted_text="\n\n2. Second item already numbered.",
    )
    edit = RedlineEdit(redline_id=_rid(), label="N1", hunks=[hunk])

    result = _write_and_verify(docx, [edit], [])
    root = _final_tree(result)
    paragraphs = root.find(f"{_W}body").findall(f"{_W}p")
    assert len(paragraphs) == 2
    # Original paragraph keeps its numPr...
    assert paragraphs[0].find(f"{_W}pPr/{_W}numPr") is not None
    # ...the new, already-numbered paragraph gets an explicit numId=0
    # override (no double numbering) -- never a bare absence of w:numPr,
    # which would still fall through to any style-inherited numbering.
    new_num_pr = paragraphs[1].find(f"{_W}pPr/{_W}numPr")
    assert new_num_pr is not None
    assert new_num_pr.find(f"{_W}numId").get(f"{_W}val") == "0"


# ---------------------------------------------------------------------------
# 11. verify_round_trip genuinely raises on a corrupted result
# ---------------------------------------------------------------------------


def test_verify_round_trip_raises_on_corrupted_xml():
    body = "<w:p><w:r><w:t>The quick brown fox.</w:t></w:r></w:p>"
    docx = read_docx(_build_docx(body))
    start = docx.text.index("brown")
    end = start + len("brown")
    hunk = Hunk(xml_start=start, xml_end=end, deleted_text="brown", inserted_text="red")
    edit = RedlineEdit(redline_id=_rid(), label="S1", hunks=[hunk])

    result = write_docx(docx, [edit], [])
    # Sanity: the un-corrupted result passes first.
    verify_round_trip(docx, [edit], [], result)

    corrupted_xml = result.document_xml.replace(b"red", b"ERR")
    from dataclasses import replace

    corrupted_result = replace(result, document_xml=corrupted_xml)
    with pytest.raises(VerificationFailedError):
        verify_round_trip(docx, [edit], [], corrupted_result)


def test_verify_round_trip_raises_when_a_space_is_lost():
    """A corrupted result that drops a single space must be caught --
    exercises the 'no normalization' requirement on the reject-all check."""
    body = "<w:p><w:r><w:t>Hello world, friend.</w:t></w:r></w:p>"
    docx = read_docx(_build_docx(body))
    start = docx.text.index("world")
    end = start + len("world")
    hunk = Hunk(xml_start=start, xml_end=end, deleted_text="world", inserted_text="planet")
    edit = RedlineEdit(redline_id=_rid(), label="S1", hunks=[hunk])
    result = write_docx(docx, [edit], [])

    # Corrupt: remove a space from the ORIGINAL (pre-existing, untouched)
    # text that reject-all must reproduce exactly -- "world" itself was
    # moved into a <w:delText>, so corrupt the untouched trailing text
    # instead (", friend." stays a literal w:t either way).
    corrupted_xml = result.document_xml.replace(b", friend.", b",friend.", 1)
    from dataclasses import replace

    corrupted_result = replace(result, document_xml=corrupted_xml)
    with pytest.raises(VerificationFailedError):
        verify_round_trip(docx, [edit], [], corrupted_result)


# ---------------------------------------------------------------------------
# Additional coverage (advisor-recommended)
# ---------------------------------------------------------------------------


def test_split_inside_tab_separated_run():
    body = "<w:p><w:r><w:t>A</w:t><w:tab/><w:t>BCD</w:t></w:r></w:p>"
    docx = read_docx(_build_docx(body))
    assert docx.text == "A\tBCD"
    start = docx.text.index("CD")
    end = start + 2
    hunk = Hunk(xml_start=start, xml_end=end, deleted_text="CD", inserted_text="XY")
    edit = RedlineEdit(redline_id=_rid(), label="T", hunks=[hunk])

    result = _write_and_verify(docx, [edit], [])
    root = _final_tree(result)
    assert "XY" in _all_text(root)
    assert any(e.text == "CD" for e in root.iter(f"{_W}delText"))


def test_whole_paragraph_replace_with_new_text():
    body = (
        "<w:p><w:r><w:t>Old paragraph text.</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Next paragraph.</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    text = "Old paragraph text."
    start = docx.text.index(text)
    end = start + len(text)
    hunk = Hunk(xml_start=start, xml_end=end, deleted_text=text, inserted_text="Brand new text.")
    edit = RedlineEdit(redline_id=_rid(), label="R1", hunks=[hunk])

    result = _write_and_verify(docx, [edit], [])
    root = _final_tree(result)
    paragraphs = root.find(f"{_W}body").findall(f"{_W}p")
    assert len(paragraphs) == 2
    # Surviving paragraph (0) keeps its own mark un-deleted.
    assert paragraphs[0].find(f"{_W}pPr/{_W}rPr/{_W}del") is None
    assert "Brand new text." in _all_text(root)


def test_new_clause_insert_at_paragraph_start():
    body = "<w:p><w:r><w:t>First.</w:t></w:r></w:p><w:p><w:r><w:t>Second.</w:t></w:r></w:p>"
    docx = read_docx(_build_docx(body))
    point = docx.text.index("Second.")
    hunk = Hunk(
        xml_start=point,
        xml_end=point,
        deleted_text="",
        inserted_text="New clause one.\n\n",
    )
    edit = RedlineEdit(redline_id=_rid(), label="C1", hunks=[hunk])

    result = _write_and_verify(docx, [edit], [])
    root = _final_tree(result)
    paragraphs = root.find(f"{_W}body").findall(f"{_W}p")
    assert len(paragraphs) == 3
    assert "New clause one." in _all_text(root)


def test_two_insertions_at_same_gap_deterministic_order():
    body = "<w:p><w:r><w:t>AnchorPoint.</w:t></w:r></w:p>"
    docx = read_docx(_build_docx(body))
    point = docx.text.index("AnchorPoint.")
    id_a = uuid.UUID(int=1)
    id_b = uuid.UUID(int=2)
    edit_a = RedlineEdit(
        redline_id=id_a,
        label="A",
        hunks=[Hunk(xml_start=point, xml_end=point, deleted_text="", inserted_text="AAA")],
    )
    edit_b = RedlineEdit(
        redline_id=id_b,
        label="B",
        hunks=[Hunk(xml_start=point, xml_end=point, deleted_text="", inserted_text="BBB")],
    )

    result = _write_and_verify(docx, [edit_a, edit_b], [])
    root = _final_tree(result)
    text = _all_text(root)
    assert text.index("AAA") < text.index("BBB")


def test_docx_unchanged_after_write():
    body = "<w:p><w:r><w:t>Original content.</w:t></w:r></w:p>"
    docx = read_docx(_build_docx(body))
    before = etree.tostring(docx.tree.getroot())

    hunk = Hunk(
        xml_start=docx.text.index("content"),
        xml_end=docx.text.index("content") + len("content"),
        deleted_text="content",
        inserted_text="material",
    )
    edit = RedlineEdit(redline_id=_rid(), label="X", hunks=[hunk])
    write_docx(docx, [edit], [])

    after = etree.tostring(docx.tree.getroot())
    assert before == after


# ---------------------------------------------------------------------------
# End-to-end smoke test against a real fixture
# ---------------------------------------------------------------------------


def test_end_to_end_smoke_on_real_fixture():
    from app.services.document_processing.canonical import build_canonical
    from app.services.document_processing.mapping import map_hints
    from app.services.document_processing.sections import segment
    from app.services.export.docx_reader import align_document
    from tests.ingest_fixtures import load_case

    extract_dict, parse_blocks, _answers = load_case("msa_styled_docx")
    value = extract_dict["output"]["value"]
    document = build_canonical(parse_blocks)
    hints = map_hints(value)
    clauses, warnings = segment(document, hints)
    assert warnings == []

    zip_bytes = (_FIXTURE_DOCS / "msa_styled.docx").read_bytes()
    docx = read_docx(zip_bytes)
    alignment = align_document(document.text, docx)

    table_blocks = [b for b in document.blocks if b.type == "table" and not b.dropped]

    def _overlaps_table(clause) -> bool:
        return any(
            b.char_start < clause.char_end and b.char_end > clause.char_start for b in table_blocks
        )

    chosen = None
    for clause in clauses:
        if _overlaps_table(clause):
            continue
        mapped = alignment.map_range(clause.char_start, clause.char_end)
        if mapped is not None:
            chosen = (clause, mapped)
            break
    assert chosen is not None, "no mappable non-table clause found in fixture"

    clause, (xml_start, xml_end) = chosen
    deleted_text = "".join(c.char for c in docx.chars[xml_start:xml_end])
    hunk = Hunk(
        xml_start=xml_start, xml_end=xml_end, deleted_text=deleted_text, inserted_text="[REDACTED]"
    )
    edit = RedlineEdit(redline_id=_rid(), label=clause.section_number or "clause", hunks=[hunk])

    result = _write_and_verify(docx, [edit], [])
    assert result.placed_redline_ids == [edit.redline_id]

    repackaged = repackage(docx.zip_bytes, docx.document_part_path, result.document_xml)
    reread = read_docx(repackaged)
    assert "[REDACTED]" in reread.text


# ---------------------------------------------------------------------------
# Regression tests for fixes made after the second advisor review
# ---------------------------------------------------------------------------


def test_appendix_redline_ids_echoes_already_appendix_items():
    """`WriteResult.appendix_redline_ids` must include items the caller
    already decided were appendix-only, not just ones this module itself
    refuses (the brief: "includes items passed in as already-appendix
    AND any RedlineEdit this module itself refused")."""
    body = "<w:p><w:r><w:t>Some clause text.</w:t></w:r></w:p>"
    docx = read_docx(_build_docx(body))
    already_appendix = AppendixItem(
        redline_id=_rid(), label="Pre-decided", proposed_text="Already appendix."
    )
    # A hunk this module itself must refuse (spans a synthetic separator
    # without being a clean whole-paragraph delete).
    bad_hunk = Hunk(xml_start=0, xml_end=1, deleted_text="S", inserted_text="")
    refused_edit = RedlineEdit(redline_id=_rid(), label="Refused", hunks=[bad_hunk])
    # Deliberately construct an unsatisfiable deleted_text mismatch so
    # validation refuses it regardless of exact offsets.
    refused_edit = RedlineEdit(
        redline_id=refused_edit.redline_id,
        label="Refused",
        hunks=[Hunk(xml_start=0, xml_end=4, deleted_text="NOPE", inserted_text="")],
        proposed_text="My proposed replacement.",
    )

    result = _write_and_verify(docx, [refused_edit], [already_appendix])
    assert result.placed_redline_ids == []
    assert set(result.appendix_redline_ids) == {
        already_appendix.redline_id,
        refused_edit.redline_id,
    }


def test_replace_inherits_formatting_of_dominant_deleted_run_not_paragraphs_first_run():
    """A run-in clause lead-in ('Term.' in bold) followed by the real
    clause body must not leak its bold formatting onto a replacement
    made later in the same paragraph -- the inserted run should match
    whichever deleted run contributed the most characters, not simply
    the paragraph's first run."""
    body = (
        "<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>Term. </w:t></w:r>"
        "<w:r><w:t>The term is thirty days from signing.</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    start = docx.text.index("thirty")
    end = start + len("thirty")
    hunk = Hunk(xml_start=start, xml_end=end, deleted_text="thirty", inserted_text="sixty")
    edit = RedlineEdit(redline_id=_rid(), label="R2", hunks=[hunk])

    result = _write_and_verify(docx, [edit], [])
    root = _final_tree(result)
    ins_runs = [
        r
        for r in root.iter(f"{_W}r")
        if r.getparent().tag == f"{_W}ins" and any(c.tag == f"{_W}t" for c in r)
    ]
    assert len(ins_runs) == 1
    assert ins_runs[0].find(f"{_W}rPr/{_W}b") is None, (
        "inserted run must not inherit the paragraph's first (bold lead-in) run's formatting"
    )


def test_whole_paragraph_delete_of_documents_final_paragraph():
    """Deleting the LAST paragraph of the body has no trailing separator
    to drop on accept -- it must merge backward (drop the separator
    before it) instead of merging forward into nothing."""
    body = (
        "<w:p><w:r><w:t>Keep this one.</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Delete this final paragraph.</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    text = "Delete this final paragraph."
    start = docx.text.index(text)
    end = start + len(text)
    hunk = Hunk(xml_start=start, xml_end=end, deleted_text=text, inserted_text="")
    edit = RedlineEdit(redline_id=_rid(), label="L1", hunks=[hunk])

    result = _write_and_verify(docx, [edit], [])
    assert result.placed_redline_ids == [edit.redline_id]


def test_double_numbering_avoided_for_multilevel_numbered_insert():
    """A multilevel number like '5.2 Confidentiality' (no single trailing
    '.'/')' immediately after a lone digit) must not get a second,
    Word-rendered number on top of its own literal one -- the new
    paragraph gets the same unconditional explicit numId=0 override
    every newly created paragraph gets now."""
    body = (
        '<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>'
        "<w:r><w:t>5.1 First item.</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    point = docx.text.index("5.1 First item.") + len("5.1 First item.")
    hunk = Hunk(
        xml_start=point,
        xml_end=point,
        deleted_text="",
        inserted_text="\n\n5.2 Confidentiality obligations survive termination.",
    )
    edit = RedlineEdit(redline_id=_rid(), label="N2", hunks=[hunk])

    result = _write_and_verify(docx, [edit], [])
    root = _final_tree(result)
    paragraphs = root.find(f"{_W}body").findall(f"{_W}p")
    assert len(paragraphs) == 2
    # Explicit numId=0 override (not a bare absence) -- see the
    # single-level double-numbering test above for why that distinction
    # matters.
    new_num_pr = paragraphs[1].find(f"{_W}pPr/{_W}numPr")
    assert new_num_pr is not None
    assert new_num_pr.find(f"{_W}numId").get(f"{_W}val") == "0"


def test_style_inherited_numbering_is_suppressed_on_new_paragraph():
    """A paragraph can be numbered purely via its `w:pStyle` (a style in
    `styles.xml` that itself carries `w:numPr`), with NO direct `w:numPr`
    of its own. The anchor paragraph here has only `w:pStyle` -- no
    direct numPr at all -- and the inserted text is plain, unnumbered
    prose (so this exercises the unconditional override itself, not the
    now-removed "does the inserted text look numbered" heuristic): the
    newly inserted paragraph must still get an explicit numId=0 override
    (never a bare absence, which would silently fall through to the
    style's own numbering), and the cloned `w:pStyle` (plus other pPr
    children) must be preserved and correctly ordered around the
    inserted numPr."""
    body = (
        "<w:p><w:pPr>"
        '<w:pStyle w:val="ListParagraph"/>'
        '<w:spacing w:before="120"/>'
        '<w:jc w:val="both"/>'
        "</w:pPr>"
        "<w:r><w:t>First item.</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    point = docx.text.index("First item.") + len("First item.")
    hunk = Hunk(
        xml_start=point,
        xml_end=point,
        deleted_text="",
        inserted_text="\n\nAdditional unnumbered prose continues here.",
    )
    edit = RedlineEdit(redline_id=_rid(), label="N4", hunks=[hunk])

    result = _write_and_verify(docx, [edit], [])
    root = _final_tree(result)
    paragraphs = root.find(f"{_W}body").findall(f"{_W}p")
    assert len(paragraphs) == 2

    new_ppr = paragraphs[1].find(f"{_W}pPr")
    assert new_ppr is not None
    new_num_pr = new_ppr.find(f"{_W}numPr")
    assert new_num_pr is not None
    assert new_num_pr.find(f"{_W}numId").get(f"{_W}val") == "0"
    # The style reference (and other cloned formatting) survives...
    assert new_ppr.find(f"{_W}pStyle").get(f"{_W}val") == "ListParagraph"
    assert new_ppr.find(f"{_W}jc") is not None
    # ...and schema order is respected: pStyle before numPr before the
    # other (unrelated) pPr children, never appended last.
    child_tags = [c.tag for c in new_ppr]
    assert (
        child_tags.index(f"{_W}pStyle")
        < child_tags.index(f"{_W}numPr")
        < child_tags.index(f"{_W}spacing")
        < child_tags.index(f"{_W}jc")
    )


def test_two_new_clauses_inserted_at_same_paragraph_end_in_order():
    """Two different redlines both inserting a whole new clause
    ('\\n\\nClause ...') at the exact same paragraph-end point must
    merge into one combined multi-paragraph insert, landing in
    ascending redline_id order -- not reversed, and not scattering a
    stray <w:ins> directly under <w:body>."""
    body = "<w:p><w:r><w:t>Existing clause.</w:t></w:r></w:p>"
    docx = read_docx(_build_docx(body))
    point = docx.text.index("Existing clause.") + len("Existing clause.")
    id_a = uuid.UUID(int=1)
    id_b = uuid.UUID(int=2)
    edit_a = RedlineEdit(
        redline_id=id_a,
        label="A",
        hunks=[
            Hunk(xml_start=point, xml_end=point, deleted_text="", inserted_text="\n\nClause A.")
        ],
    )
    edit_b = RedlineEdit(
        redline_id=id_b,
        label="B",
        hunks=[
            Hunk(xml_start=point, xml_end=point, deleted_text="", inserted_text="\n\nClause B.")
        ],
    )

    result = _write_and_verify(docx, [edit_a, edit_b], [])
    root = _final_tree(result)
    text = _all_text(root)
    assert text.index("Clause A.") < text.index("Clause B.")
    paragraphs = root.find(f"{_W}body").findall(f"{_W}p")
    assert len(paragraphs) == 3


def test_verify_round_trip_raises_on_altered_inserted_text():
    """A corrupted result where the INSERTED text itself is wrong must
    be caught by the accept-all check (the reject-all check alone
    wouldn't see this, since the original/rejected text is untouched)."""
    body = "<w:p><w:r><w:t>The fee is due monthly.</w:t></w:r></w:p>"
    docx = read_docx(_build_docx(body))
    start = docx.text.index("monthly")
    end = start + len("monthly")
    hunk = Hunk(xml_start=start, xml_end=end, deleted_text="monthly", inserted_text="quarterly")
    edit = RedlineEdit(redline_id=_rid(), label="S1", hunks=[hunk])
    result = write_docx(docx, [edit], [])
    verify_round_trip(docx, [edit], [], result)

    from dataclasses import replace

    corrupted_result = replace(
        result, document_xml=result.document_xml.replace(b"quarterly", b"annually")
    )
    with pytest.raises(VerificationFailedError):
        verify_round_trip(docx, [edit], [], corrupted_result)


def test_verify_handles_two_adjacent_whole_paragraph_deletes_at_document_end():
    """Deleting the last TWO paragraphs via two separate hunks must still
    verify correctly: processing the later paragraph first already
    consumes the separator between them, so the earlier paragraph's own
    removal must fall back to the separator before it instead of
    re-deriving a now-stale 'separator follows' position."""
    body = (
        "<w:p><w:r><w:t>A.</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>B.</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>C.</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    b_text, c_text = "B.", "C."
    b_start = docx.text.index(b_text)
    c_start = docx.text.index(c_text)
    hunk_b = Hunk(
        xml_start=b_start, xml_end=b_start + len(b_text), deleted_text=b_text, inserted_text=""
    )
    hunk_c = Hunk(
        xml_start=c_start, xml_end=c_start + len(c_text), deleted_text=c_text, inserted_text=""
    )
    edit_b = RedlineEdit(redline_id=_rid(), label="B", hunks=[hunk_b])
    edit_c = RedlineEdit(redline_id=_rid(), label="C", hunks=[hunk_c])

    result = _write_and_verify(docx, [edit_b, edit_c], [])
    assert set(result.placed_redline_ids) == {edit_b.redline_id, edit_c.redline_id}


def test_verify_handles_two_adjacent_whole_paragraph_deletes_with_appendix():
    """Same as above, but with an appendix section also present, to make
    sure the fix holds when accept-all text continues past the merged
    document text."""
    body = (
        "<w:p><w:r><w:t>A.</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>B.</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>C.</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    b_text, c_text = "B.", "C."
    b_start = docx.text.index(b_text)
    c_start = docx.text.index(c_text)
    hunk_b = Hunk(
        xml_start=b_start, xml_end=b_start + len(b_text), deleted_text=b_text, inserted_text=""
    )
    hunk_c = Hunk(
        xml_start=c_start, xml_end=c_start + len(c_text), deleted_text=c_text, inserted_text=""
    )
    edit_b = RedlineEdit(redline_id=_rid(), label="B", hunks=[hunk_b])
    edit_c = RedlineEdit(redline_id=_rid(), label="C", hunks=[hunk_c])
    item = AppendixItem(
        redline_id=_rid(), label="Separate item", proposed_text="See manual review."
    )

    result = _write_and_verify(docx, [edit_b, edit_c], [item])
    assert set(result.placed_redline_ids) == {edit_b.redline_id, edit_c.redline_id}


def test_plain_unnumbered_insert_gets_explicit_no_numbering_override():
    """'30 days after notice...' is NOT itself numbered, but it must
    NOT inherit the anchor's live auto-numbering either: a brand-new
    inserted paragraph that picked up the anchor's numId would render
    with that clause's own number and silently renumber every
    subsequent clause in the list, which is never what a redline author
    asked for. Every newly created paragraph gets the explicit numId=0
    override unconditionally, regardless of what its own text looks
    like -- this is no longer decided by whether the inserted text
    looks numbered (that heuristic only ever mattered for the OLD,
    strip-only approach; it's gone now)."""
    body = (
        '<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>'
        "<w:r><w:t>First item.</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    point = docx.text.index("First item.") + len("First item.")
    hunk = Hunk(
        xml_start=point,
        xml_end=point,
        deleted_text="",
        inserted_text="\n\n30 days after notice, this item applies.",
    )
    edit = RedlineEdit(redline_id=_rid(), label="N3", hunks=[hunk])

    result = _write_and_verify(docx, [edit], [])
    root = _final_tree(result)
    paragraphs = root.find(f"{_W}body").findall(f"{_W}p")
    assert len(paragraphs) == 2
    # Original paragraph is untouched...
    orig_num_pr = paragraphs[0].find(f"{_W}pPr/{_W}numPr")
    assert orig_num_pr is not None
    assert orig_num_pr.find(f"{_W}numId").get(f"{_W}val") == "1"
    # ...the new paragraph gets the explicit override, not the inherited
    # numId and not a bare absence.
    new_num_pr = paragraphs[1].find(f"{_W}pPr/{_W}numPr")
    assert new_num_pr is not None
    assert new_num_pr.find(f"{_W}numId").get(f"{_W}val") == "0"


def test_end_anchored_partial_replace_with_new_paragraph():
    """Replacing only the LAST sentence of a paragraph with text that
    itself ends in a new paragraph break (end-anchored, not a whole-
    paragraph span) must be placed, not refused."""
    body = (
        "<w:p><w:r><w:t>Keep this. Replace this last part.</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Following paragraph.</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    target = "Replace this last part."
    start = docx.text.index(target)
    end = start + len(target)
    hunk = Hunk(
        xml_start=start,
        xml_end=end,
        deleted_text=target,
        inserted_text="New ending.\n\nBrand new paragraph.",
    )
    edit = RedlineEdit(redline_id=_rid(), label="P1", hunks=[hunk])

    result = _write_and_verify(docx, [edit], [])
    assert result.placed_redline_ids == [edit.redline_id]
    root = _final_tree(result)
    paragraphs = root.find(f"{_W}body").findall(f"{_W}p")
    assert len(paragraphs) == 3


def test_start_anchored_partial_replace_with_new_paragraph():
    """Replacing only the FIRST sentence of a paragraph with text that
    itself begins with a new paragraph break (start-anchored, not a
    whole-paragraph span) must be placed, not refused."""
    body = (
        "<w:p><w:r><w:t>Replace this first part. Keep this.</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Following paragraph.</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    target = "Replace this first part."
    start = docx.text.index(target)
    end = start + len(target)
    hunk = Hunk(
        xml_start=start,
        xml_end=end,
        deleted_text=target,
        inserted_text="Brand new paragraph.\n\nNew beginning.",
    )
    edit = RedlineEdit(redline_id=_rid(), label="P2", hunks=[hunk])

    result = _write_and_verify(docx, [edit], [])
    assert result.placed_redline_ids == [edit.redline_id]
    root = _final_tree(result)
    paragraphs = root.find(f"{_W}body").findall(f"{_W}p")
    assert len(paragraphs) == 3


def test_whole_paragraph_delete_on_paragraph_with_sect_pr_in_ppr():
    """Exercises the rPr-before-sectPr schema-order fix: a whole-
    paragraph delete stamps a pPr/rPr mark on a paragraph whose pPr
    already carries a sectPr (a section-break paragraph)."""
    body = (
        "<w:p><w:r><w:t>Keep me.</w:t></w:r></w:p>"
        '<w:p><w:pPr><w:sectPr><w:pgSz w:w="12240" w:h="15840"/></w:sectPr></w:pPr>'
        "<w:r><w:t>Delete this section-break paragraph.</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Keep me too.</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    target = "Delete this section-break paragraph."
    start = docx.text.index(target)
    end = start + len(target)
    hunk = Hunk(xml_start=start, xml_end=end, deleted_text=target, inserted_text="")
    edit = RedlineEdit(redline_id=_rid(), label="SP1", hunks=[hunk])

    result = _write_and_verify(docx, [edit], [])
    root = _final_tree(result)
    paragraphs = root.find(f"{_W}body").findall(f"{_W}p")
    target_p = paragraphs[1]
    ppr = target_p.find(f"{_W}pPr")
    ppr_children = [c.tag for c in ppr if isinstance(c.tag, str)]
    rpr_idx = ppr_children.index(f"{_W}rPr")
    sect_idx = ppr_children.index(f"{_W}sectPr")
    assert rpr_idx < sect_idx
