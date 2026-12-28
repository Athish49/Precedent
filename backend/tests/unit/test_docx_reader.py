"""Tests for the DOCX reader + aligner (export module 1).

The acceptance test (``test_map_range_exact_match_on_real_fixtures``) is the
most important deliverable here: it runs the real ingest pipeline's
``build_canonical``/``segment`` against the real recorded fixtures and
checks that ``Alignment.map_range`` recovers each non-table-overlapping
clause's exact text from the real .docx XML.

The rest are focused structural unit tests against small hand-built .docx
zips (hyperlinks, content controls, existing tracked changes, text boxes,
tables, footnote refs) -- the two real fixtures don't exercise any of that.
"""

from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path

import pytest

from app.core.diff.differ import diff
from app.services.document_processing.canonical import build_canonical
from app.services.document_processing.mapping import map_hints
from app.services.document_processing.sections import segment
from app.services.document_processing.types import CanonicalDocument, ClauseDraft
from app.services.export.docx_reader import (
    DocxDocument,
    UnsupportedDocxError,
    _normalize_for_align,
    align_document,
    read_docx,
)
from tests.ingest_fixtures import load_case

_FIXTURE_DOCS = Path(__file__).resolve().parents[1] / "fixtures" / "ingest" / "documents"


def _collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _table_blocks(document: CanonicalDocument) -> list:
    return [b for b in document.blocks if b.type == "table" and not b.dropped]


def _overlaps_table(clause: ClauseDraft, table_blocks: list) -> bool:
    return any(
        b.char_start < clause.char_end and b.char_end > clause.char_start for b in table_blocks
    )


def _real_case(case_name: str, docx_filename: str):
    extract_dict, parse_blocks, _answers = load_case(case_name)
    value = extract_dict["output"]["value"]
    document = build_canonical(parse_blocks)
    hints = map_hints(value)
    clauses, warnings = segment(document, hints)
    assert warnings == []

    zip_bytes = (_FIXTURE_DOCS / docx_filename).read_bytes()
    docx = read_docx(zip_bytes)
    alignment = align_document(document.text, docx)
    return document, clauses, docx, alignment


# ---------------------------------------------------------------------------
# Acceptance test (real fixtures)
# ---------------------------------------------------------------------------

_REAL_CASES = [
    ("msa_styled_docx", "msa_styled.docx", 20, 19, 1),
    ("msa_runin_docx", "msa_runin.docx", 21, 20, 1),
]


@pytest.mark.parametrize(
    "case_name,docx_filename,expected_total,expected_checked,expected_skipped", _REAL_CASES
)
def test_map_range_exact_match_on_real_fixtures(
    case_name, docx_filename, expected_total, expected_checked, expected_skipped
):
    document, clauses, docx, alignment = _real_case(case_name, docx_filename)
    assert len(clauses) == expected_total

    table_blocks = _table_blocks(document)
    checked = 0
    skipped = 0
    failures: list[str] = []

    for clause in clauses:
        if _overlaps_table(clause, table_blocks):
            skipped += 1
            # Must not crash or raise on a table-overlapping clause, even
            # though an exact match isn't required for it.
            alignment.map_range(clause.char_start, clause.char_end)
            continue

        checked += 1
        result = alignment.map_range(clause.char_start, clause.char_end)
        if result is None:
            failures.append(f"ordinal={clause.ordinal} {clause.section_number}: map_range -> None")
            continue
        xml_start, xml_end = result
        recovered = "".join(c.char for c in docx.chars[xml_start:xml_end])
        if _collapse(recovered) != _collapse(clause.text):
            failures.append(
                f"ordinal={clause.ordinal} {clause.section_number}: "
                f"recovered={_collapse(recovered)!r} expected={_collapse(clause.text)!r}"
            )

    assert not failures, "\n".join(failures)
    # Pin the exact checked/skipped split so this can never pass vacuously
    # (e.g. if every clause silently became "skipped").
    assert checked == expected_checked
    assert skipped == expected_skipped


@pytest.mark.parametrize("case_name,docx_filename,_t,_c,_s", _REAL_CASES)
def test_word_token_level_mapping_on_real_fixtures(case_name, docx_filename, _t, _c, _s):
    """Every \\w+ token inside a non-table clause maps to an XML slice with
    the exact same text -- a finer-grained check than the whole-clause
    comparison above, closer to the hunk-level granularity agent 2 needs."""
    document, clauses, docx, alignment = _real_case(case_name, docx_filename)
    table_blocks = _table_blocks(document)

    checked = 0
    failures: list[str] = []
    for clause in clauses:
        if _overlaps_table(clause, table_blocks):
            continue
        for m in re.finditer(r"\w+", clause.text):
            checked += 1
            start = clause.char_start + m.start()
            end = clause.char_start + m.end()
            result = alignment.map_range(start, end)
            if result is None:
                failures.append(f"token {m.group()!r} at {start}: map_range -> None")
                continue
            xml_start, xml_end = result
            recovered = "".join(c.char for c in docx.chars[xml_start:xml_end])
            if recovered != m.group():
                failures.append(f"token {m.group()!r} at {start}: recovered={recovered!r}")

    assert not failures, "\n".join(failures)
    assert checked > 0


@pytest.mark.parametrize("case_name,docx_filename,_t,_c,_s", _REAL_CASES)
def test_map_point_at_non_table_clause_boundaries(case_name, docx_filename, _t, _c, _s):
    document, clauses, docx, alignment = _real_case(case_name, docx_filename)
    table_blocks = _table_blocks(document)

    checked = 0
    failures: list[str] = []
    for clause in clauses:
        if _overlaps_table(clause, table_blocks):
            continue
        for offset in (clause.char_start, clause.char_end):
            checked += 1
            result = alignment.map_point(offset)
            if result is None:
                failures.append(f"ordinal={clause.ordinal} offset={offset}: map_point -> None")

    assert not failures, "\n".join(failures)
    assert checked > 0


# ---------------------------------------------------------------------------
# Hand-built .docx fixtures for structural edge cases
# ---------------------------------------------------------------------------

_DOCUMENT_TEMPLATE = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    "<w:document "
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" '
    'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">'
    "<w:body>{body}</w:body>"
    "</w:document>"
)

_STRICT_DOCUMENT = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:document xmlns:w="http://purl.oclc.org/ooxml/wordprocessingml/main">'
    "<w:body><w:p><w:r><w:t>Strict</w:t></w:r></w:p></w:body>"
    "</w:document>"
)

_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="word/document.xml"/>'
    "</Relationships>"
)

_RELS_XML_WITH_SIGNATURE = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="word/document.xml"/>'
    '<Relationship Id="rId2" '
    'Type="http://schemas.openxmlformats.org/package/2006/relationships/'
    'digital-signature/signature" '
    'Target="word/_sig.bin"/>'
    "</Relationships>"
)

_CONTENT_TYPES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="xml" ContentType="application/xml"/>'
    "</Types>"
)


def _build_docx(
    body_xml: str, *, rels_xml: str = _RELS_XML, document_xml: str | None = None
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES_XML)
        zf.writestr("_rels/.rels", rels_xml)
        zf.writestr("word/document.xml", document_xml or _DOCUMENT_TEMPLATE.format(body=body_xml))
    return buf.getvalue()


def test_hyperlink_run_included_and_editable():
    body = (
        "<w:p><w:r><w:t>See </w:t></w:r>"
        '<w:hyperlink r:id="rId2"><w:r><w:t>example.com</w:t></w:r></w:hyperlink>'
        "</w:p>"
    )
    docx = read_docx(_build_docx(body))
    assert docx.text == "See example.com"
    assert all(c.editable for c in docx.chars)


def test_content_control_run_included_and_editable():
    body = (
        "<w:p><w:sdt><w:sdtPr/><w:sdtContent>"
        "<w:r><w:t>Acme Corp</w:t></w:r>"
        "</w:sdtContent></w:sdt></w:p>"
    )
    docx = read_docx(_build_docx(body))
    assert docx.text == "Acme Corp"
    assert all(c.editable for c in docx.chars)


def test_existing_tracked_changes_marked_non_editable():
    body = (
        "<w:p>"
        "<w:r><w:t>Hello </w:t></w:r>"
        '<w:ins w:id="1" w:author="A"><w:r><w:t>new </w:t></w:r></w:ins>'
        '<w:del w:id="2" w:author="A"><w:r><w:delText>old </w:delText></w:r></w:del>'
        "<w:r><w:t>world</w:t></w:r>"
        "</w:p>"
    )
    docx = read_docx(_build_docx(body))
    assert docx.text == "Hello new old world"
    chars = docx.chars
    text = docx.text
    hello_idx = text.index("Hello")
    new_idx = text.index("new")
    old_idx = text.index("old")
    world_idx = text.index("world")
    assert chars[hello_idx].editable is True
    assert chars[new_idx].editable is False
    assert chars[old_idx].editable is False
    assert chars[world_idx].editable is True


def test_text_box_content_excluded_entirely_with_placeholder():
    body = (
        "<w:p><w:r><w:t>Before </w:t></w:r>"
        "<w:r><w:drawing><w:txbxContent>"
        "<w:p><w:r><w:t>Hidden box text</w:t></w:r></w:p>"
        "</w:txbxContent></w:drawing></w:r>"
        "<w:r><w:t> After</w:t></w:r>"
        "</w:p>"
    )
    docx = read_docx(_build_docx(body))
    assert "Hidden box text" not in docx.text
    assert docx.text == "Before \ufffc After"
    placeholder_char = docx.chars[docx.text.index("\ufffc")]
    assert placeholder_char.editable is False
    assert placeholder_char.run_index is not None
    # The nested txbxContent paragraph must never become a DocxParagraph.
    assert len(docx.paragraphs) == 1


def test_table_cell_paragraphs_flagged_and_separated():
    body = (
        "<w:tbl><w:tr><w:tc>"
        "<w:p><w:r><w:t>A1</w:t></w:r></w:p>"
        "</w:tc><w:tc>"
        "<w:p><w:r><w:t>B1</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>B2</w:t></w:r></w:p>"
        "</w:tc></w:tr></w:tbl>"
    )
    docx = read_docx(_build_docx(body))
    assert len(docx.paragraphs) == 3
    a1, b1, b2 = docx.paragraphs
    assert a1.in_table_cell and a1.is_last_paragraph_in_cell
    assert b1.in_table_cell and not b1.is_last_paragraph_in_cell
    assert b2.in_table_cell and b2.is_last_paragraph_in_cell
    # Synthetic separators between all three paragraphs, including the
    # cell-to-cell transition.
    assert docx.text == "A1\nB1\nB2"
    sep_indices = [i for i, c in enumerate(docx.chars) if c.run_index is None]
    assert len(sep_indices) == 2


def test_footnote_reference_gets_placeholder():
    body = (
        "<w:p><w:r><w:t>See note</w:t></w:r>"
        '<w:r><w:rPr/><w:footnoteReference w:id="1"/></w:r></w:p>'
    )
    docx = read_docx(_build_docx(body))
    assert docx.text == "See note\ufffc"
    ref_char = docx.chars[-1]
    assert ref_char.editable is False
    assert ref_char.run_index is not None


def test_fld_simple_result_marked_non_editable():
    body = '<w:p><w:fldSimple w:instr="PAGE"><w:r><w:t>1</w:t></w:r></w:fldSimple></w:p>'
    docx = read_docx(_build_docx(body))
    assert docx.text == "1"
    assert docx.chars[0].editable is False


def test_complex_field_result_non_editable_code_hidden():
    body = (
        '<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        "<w:r><w:instrText>PAGE</w:instrText></w:r>"
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
        "<w:r><w:t>1</w:t></w:r>"
        '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
    )
    docx = read_docx(_build_docx(body))
    assert docx.text == "1"
    assert docx.chars[0].editable is False


def test_tab_and_break_characters():
    body = "<w:p><w:r><w:t>A</w:t><w:tab/><w:t>B</w:t><w:br/><w:t>C</w:t></w:r></w:p>"
    docx = read_docx(_build_docx(body))
    assert docx.text == "A\tB\nC"
    # All run-bearing (not synthetic separators).
    assert all(c.run_index is not None for c in docx.chars)


def test_synthetic_separator_between_paragraphs():
    body = "<w:p><w:r><w:t>One</w:t></w:r></w:p><w:p><w:r><w:t>Two</w:t></w:r></w:p>"
    docx = read_docx(_build_docx(body))
    assert docx.text == "One\nTwo"
    sep = docx.chars[3]
    assert sep.run_index is None
    assert sep.editable is False
    assert sep.paragraph_index == 1


# ---------------------------------------------------------------------------
# Rejection cases
# ---------------------------------------------------------------------------


def test_rejects_bad_zip():
    with pytest.raises(UnsupportedDocxError):
        read_docx(b"not a zip file")


def test_rejects_missing_rels():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES_XML)
        zf.writestr("word/document.xml", _DOCUMENT_TEMPLATE.format(body="<w:p/>"))
    with pytest.raises(UnsupportedDocxError):
        read_docx(buf.getvalue())


def test_rejects_signature_relationship():
    body = "<w:p><w:r><w:t>Signed</w:t></w:r></w:p>"
    with pytest.raises(UnsupportedDocxError):
        read_docx(_build_docx(body, rels_xml=_RELS_XML_WITH_SIGNATURE))


def test_rejects_strict_namespace():
    with pytest.raises(UnsupportedDocxError):
        read_docx(_build_docx("", document_xml=_STRICT_DOCUMENT))


def test_rejects_missing_main_part():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES_XML)
        zf.writestr("_rels/.rels", _RELS_XML)
        # word/document.xml deliberately omitted.
    with pytest.raises(UnsupportedDocxError):
        read_docx(buf.getvalue())


def test_rejects_unparsable_main_part():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES_XML)
        zf.writestr("_rels/.rels", _RELS_XML)
        zf.writestr("word/document.xml", "<not valid xml")
    with pytest.raises(UnsupportedDocxError):
        read_docx(buf.getvalue())


# ---------------------------------------------------------------------------
# Alignment edge cases (small synthetic canonical/docx pairs)
# ---------------------------------------------------------------------------


def _docx_from_body(body_xml: str) -> DocxDocument:
    return read_docx(_build_docx(body_xml))


def test_alignment_map_range_rejects_unmapped_footnote_inside_span():
    body = (
        "<w:p><w:r><w:t>Alpha beta</w:t></w:r>"
        '<w:r><w:footnoteReference w:id="1"/></w:r>'
        "<w:r><w:t> gamma</w:t></w:r></w:p>"
    )
    docx = _docx_from_body(body)
    canonical_text = "Alpha beta gamma"
    alignment = align_document(canonical_text, docx)
    # The footnote marker sits inside the xml span between "beta" and
    # "gamma" but has no canonical counterpart at all -- map_range must
    # refuse to silently fold it into a deletion range.
    result = alignment.map_range(0, len(canonical_text))
    assert result is None


def test_alignment_map_point_insertion_at_clause_boundary():
    body = (
        "<w:p><w:r><w:t>First sentence.</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>Second sentence.</w:t></w:r></w:p>"
    )
    docx = _docx_from_body(body)
    canonical_text = "First sentence.\n\nSecond sentence."
    alignment = align_document(canonical_text, docx)
    boundary = canonical_text.index("\n\n")
    result = alignment.map_point(boundary)
    assert result is not None
    xml_idx, side = result
    assert side == "after"
    assert docx.chars[xml_idx].char == "."


# ---------------------------------------------------------------------------
# Regression tests for fixes made after advisor review
# ---------------------------------------------------------------------------


def test_move_from_text_is_preserved_not_lost():
    """w:moveFrom stores moved-away text in plain w:t, not w:delText -- an
    earlier version of the reader treated moveFrom like del and only read
    w:delText, silently turning the whole moved run into one placeholder
    char. It must come through as real (non-editable) text instead."""
    body = (
        "<w:p><w:r><w:t>Before </w:t></w:r>"
        '<w:moveFrom w:id="1" w:author="A"><w:r><w:t>moved text</w:t></w:r></w:moveFrom>'
        "<w:r><w:t> after</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    assert docx.text == "Before moved text after"
    moved_idx = docx.text.index("moved text")
    assert docx.chars[moved_idx].editable is False
    assert docx.chars[moved_idx].run_index is not None


def test_unknown_paragraph_level_element_gets_placeholder():
    """An unanticipated paragraph-level child (e.g. a math object) must
    never be silently invisible to the character index."""
    body = (
        '<w:p><w:r><w:t>Before </w:t></w:r><m:oMath xmlns:m="urn:x-math"/>'
        "<w:r><w:t> after</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    assert docx.text == "Before \ufffc after"
    placeholder = docx.chars[docx.text.index("\ufffc")]
    assert placeholder.run_index is None
    assert placeholder.editable is False
    # And it must NOT be treated as a synthetic paragraph separator, so a
    # range spanning it is still correctly rejected as "unaccounted for".
    canonical_text = "Before  after"
    alignment = align_document(canonical_text, docx)
    assert alignment.map_range(0, len(canonical_text)) is None


def test_table_row_and_cell_wrapped_in_content_control_are_not_dropped():
    """A repeating-content-control table can wrap its w:tr/w:tc in
    w:sdt/w:sdtContent; those rows/cells must still be walked."""
    body = (
        "<w:tbl><w:sdt><w:sdtPr/><w:sdtContent><w:tr><w:tc>"
        "<w:p><w:r><w:t>Wrapped cell</w:t></w:r></w:p>"
        "</w:tc></w:tr></w:sdtContent></w:sdt></w:tbl>"
    )
    docx = read_docx(_build_docx(body))
    assert docx.text == "Wrapped cell"
    assert len(docx.paragraphs) == 1
    assert docx.paragraphs[0].in_table_cell is True


def test_map_range_rejects_whitespace_only_range_crossing_paragraph_break():
    """A canonical whitespace-only range (e.g. the "\\n\\n" between two
    clauses) must not be satisfied by a real trailing XML space that sits
    in the same collapsed-whitespace run as the paragraph's synthetic
    separator -- that would misrepresent a paragraph merge as a one-space
    deletion."""
    body = "<w:p><w:r><w:t>First </w:t></w:r></w:p><w:p><w:r><w:t>Second</w:t></w:r></w:p>"
    docx = read_docx(_build_docx(body))
    # xml text: "First \nSecond" -- a real trailing space immediately
    # followed by the synthetic paragraph separator.
    assert docx.text == "First \nSecond"
    canonical_text = "First\n\nSecond"
    alignment = align_document(canonical_text, docx)
    boundary = canonical_text.index("\n\n")
    result = alignment.map_range(boundary, boundary + 2)
    assert result is None


def test_map_range_leading_whitespace_does_not_leak_across_paragraph_break():
    """A hunk that starts right at a paragraph break (e.g. "\\n\\nSecond",
    the kind of span a "delete the first paragraph" edit produces) must
    not anchor its start on the previous paragraph's real trailing space
    just because that space sits in the same collapsed-whitespace run as
    the separator -- it must skip past the break entirely and start at the
    first real content afterwards."""
    body = "<w:p><w:r><w:t>First </w:t></w:r></w:p><w:p><w:r><w:t>Second</w:t></w:r></w:p>"
    docx = read_docx(_build_docx(body))
    assert docx.text == "First \nSecond"
    canonical_text = "First\n\nSecond"
    alignment = align_document(canonical_text, docx)
    hunk_start = canonical_text.index("\n\n")
    result = alignment.map_range(hunk_start, len(canonical_text))
    assert result is not None
    xml_start, xml_end = result
    assert docx.chars[xml_start].char == "S"
    assert "".join(c.char for c in docx.chars[xml_start:xml_end]) == "Second"


def test_map_point_succeeds_beside_non_editable_field_on_the_other_side():
    """Inserting immediately after "Section" in "Section 5.2", where
    "5.2" is a non-editable field result, must still succeed -- only the
    chosen (left) anchor needs to be editable; the field result on the
    other, non-adjacent side must not block it."""
    body = (
        "<w:p><w:r><w:t>Section </w:t></w:r>"
        '<w:fldSimple w:instr="REF x"><w:r><w:t>5.2</w:t></w:r></w:fldSimple>'
        "<w:r><w:t> applies.</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    canonical_text = "Section 5.2 applies."
    alignment = align_document(canonical_text, docx)
    insertion_point = len("Section")
    result = alignment.map_point(insertion_point)
    assert result is not None
    xml_idx, side = result
    assert side == "after"
    assert docx.chars[xml_idx].char == "n"
    assert docx.chars[xml_idx].editable is True


# ---------------------------------------------------------------------------
# map_point relaxation for w:numPr-numbered ("rendered-only number")
# paragraph edges (Fix 2 part 1), and the cleanup=False + slide helper
# alignment fix that makes it reachable in practice (Fix 2 part 2).
# ---------------------------------------------------------------------------

_NUMBERED_CLAUSE_BODIES = [
    "Term. This agreement starts today.",
    "Fees. The fee is due monthly.",
    "Confidentiality. Both parties shall keep this confidential.",
    "Indemnification. Each party shall indemnify the other.",
    "Termination. Either party may terminate on notice.",
    "Notices. Notices go by email.",
    "Assignment. Neither party may assign without consent.",
    "Governing Law. This agreement is governed by Delaware law.",
    "Warranties. Each party warrants its authority to sign.",
    "Limitation of Liability. Liability is capped at fees paid.",
    "Force Majeure. Neither party is liable for delays beyond control.",
    "Dispute Resolution. Disputes are resolved by arbitration.",
    "Severability. Invalid provisions do not affect the rest.",
    "Entire Agreement. This is the entire agreement of the parties.",
]


def _numpr_paragraph(text: str) -> str:
    return (
        '<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>'
        f"<w:r><w:t>{text}</w:t></w:r></w:p>"
    )


def test_map_point_rule_b_resolves_when_left_side_is_the_unmapped_one():
    """Rule B specifically: the UNMAPPED side is on the LEFT (a trailing
    canonical artifact of the previous paragraph with no XML
    counterpart at all -- not necessarily a numbered heading; any
    legitimately-unresolvable rendered-only content works the same way),
    while the RIGHT side is already perfectly mapped on its own. The
    original strict check still wrongly refused this (`left is None`
    unconditionally returned `None`, even though the right side alone
    was already a perfectly good, mapped, editable anchor)."""
    body = "<w:p><w:r><w:t>Alpha</w:t></w:r></w:p><w:p><w:r><w:t>Beta gamma</w:t></w:r></w:p>"
    docx = read_docx(_build_docx(body))
    canonical_text = "Alpha 1\n\nBeta gamma"
    alignment = align_document(canonical_text, docx)
    offset = canonical_text.index("Beta")

    result = alignment.map_point(offset)
    assert result is not None
    xml_idx, side = result
    assert side == "before"
    assert docx.chars[xml_idx].char == "B"
    assert docx.chars[xml_idx].paragraph_index == 1


def test_map_point_resolves_numbered_heading_boundaries_across_many_clauses():
    """End-to-end reproduction of the reported bug at unit-test scale: 14
    `w:numPr`-numbered clauses (the literal 'N. ' label exists in the
    canonical text -- Extend always renders it -- but nowhere in the raw
    XML, which only carries numbering.xml's auto-number). Both the END of
    every clause (an ordinary end-of-clause sentence append) and the
    START of every clause (a whole-clause insert anchored at the
    previous clause's `anchor_char_end`, landing directly on the next
    label) must resolve via `map_point`, anchored in the CORRECT
    paragraph -- not merely non-None."""
    body = "".join(_numpr_paragraph(b) for b in _NUMBERED_CLAUSE_BODIES)
    docx = read_docx(_build_docx(body))
    canonical_text = "\n\n".join(f"{i + 1}. {b}" for i, b in enumerate(_NUMBERED_CLAUSE_BODIES))
    alignment = align_document(canonical_text, docx)

    spans = []
    pos = 0
    for i, b in enumerate(_NUMBERED_CLAUSE_BODIES):
        label = f"{i + 1}. {b}"
        start = canonical_text.index(label, pos)
        end = start + len(label)
        spans.append((start, end))
        pos = end

    failures = []
    for idx, (start, end) in enumerate(spans):
        end_result = alignment.map_point(end)
        if end_result is None:
            failures.append(f"clause {idx} end offset {end}: map_point -> None")
        else:
            xml_idx, side = end_result
            if docx.chars[xml_idx].paragraph_index != idx:
                failures.append(
                    f"clause {idx} end: landed in paragraph "
                    f"{docx.chars[xml_idx].paragraph_index}, expected {idx}"
                )
            if side != "after":
                failures.append(f"clause {idx} end: side={side!r}, expected 'after'")
            if docx.chars[xml_idx].char != ".":
                failures.append(f"clause {idx} end: anchored on {docx.chars[xml_idx].char!r}")

        start_result = alignment.map_point(start)
        if start_result is None:
            failures.append(f"clause {idx} start offset {start}: map_point -> None")
        else:
            xml_idx, side = start_result
            if docx.chars[xml_idx].paragraph_index != idx:
                failures.append(
                    f"clause {idx} start: landed in paragraph "
                    f"{docx.chars[xml_idx].paragraph_index}, expected {idx}"
                )
            if side != "before":
                failures.append(f"clause {idx} start: side={side!r}, expected 'before'")
            expected_char = _NUMBERED_CLAUSE_BODIES[idx][0]
            if docx.chars[xml_idx].char != expected_char:
                failures.append(
                    f"clause {idx} start: anchored on {docx.chars[xml_idx].char!r}, "
                    f"expected {expected_char!r}"
                )

    assert not failures, "\n".join(failures)


def test_map_point_refuses_numbered_boundary_with_real_unmapped_footnote_at_clause_end():
    """The relaxation must still refuse (return `None`) when the gap
    between a clause's end and the next numbered heading contains a REAL
    unmapped, non-whitespace XML char (a footnote reference) rather than
    just the invisible rendered number -- the relaxation is specifically
    for a legitimately-unresolvable rendered-only number, never a
    general "give up and allow it" rule."""
    body = (
        "<w:p><w:r><w:t>Term. This agreement starts today.</w:t></w:r>"
        '<w:r><w:footnoteReference w:id="1"/></w:r></w:p>'
    ) + _numpr_paragraph("Fees. The fee is due monthly.")
    docx = read_docx(_build_docx(body))
    canonical_text = "1. Term. This agreement starts today.\n\n2. Fees. The fee is due monthly."
    alignment = align_document(canonical_text, docx)
    end_offset = canonical_text.index("today.") + len("today.")
    # The near anchor (the final ".") must itself be mapped -- otherwise
    # a None result here would prove nothing about the guard this test
    # is actually targeting.
    assert (end_offset - 1) in alignment.canonical_to_xml
    assert alignment.map_point(end_offset) is None


def test_map_point_refuses_numbered_boundary_with_real_unmapped_footnote_at_clause_start():
    """Mirror of the above: the footnote sits between the next clause's
    own paragraph start and its first real mapped content, past the
    (also unmapped) rendered number -- still a real unmapped char, so
    the relaxation (rule C, anchoring forward past an invisible number)
    must refuse here too."""
    body = (
        "<w:p><w:r><w:t>Term. This agreement starts today.</w:t></w:r></w:p>"
        '<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>'
        '<w:r><w:footnoteReference w:id="1"/></w:r>'
        "<w:r><w:t>Fees. The fee is due monthly.</w:t></w:r></w:p>"
    )
    docx = read_docx(_build_docx(body))
    canonical_text = "1. Term. This agreement starts today.\n\n2. Fees. The fee is due monthly."
    alignment = align_document(canonical_text, docx)
    start_offset = canonical_text.index("2. Fees")
    # The "F" of "Fees" (what rule C would anchor on, were the footnote
    # not in the way) must itself be mapped -- otherwise a None result
    # here would prove nothing about the guard this test is targeting.
    fees_offset = canonical_text.index("Fees")
    assert fees_offset in alignment.canonical_to_xml
    assert alignment.map_point(start_offset) is None


def test_align_document_cleanup_false_recovers_dense_heading_mapping():
    """`diff_cleanupSemantic` (the default `diff()` behaviour) doesn't
    split tokens, but it DOES merge/absorb short "equal" runs sitting
    between two nearby edits into an adjacent edit region -- with DENSE
    numbering (several short headings, each contributing its own
    numbering-caused gap, with no distinguishing body text between them)
    this can swallow a short genuinely-equal heading like "Fees" whole,
    leaving it entirely unmapped even though it's real, shared content.
    `align_document` must not hit this (it diffs with `cleanup=False`
    and repairs the resulting off-by-a-few-chars artifacts via the slide
    helper), even though the default `diff()` call demonstrably does."""
    headings = ["Fees", "Term", "Notices", "End"]
    body = "".join(_numpr_paragraph(h) for h in headings)
    docx = read_docx(_build_docx(body))
    canonical_text = "\n\n".join(f"{i + 1}. {h}" for i, h in enumerate(headings))

    # Normalize exactly as `align_document` itself does, so `cleanup` is
    # the only variable between this comparison and the real call below
    # ("\n\n" and "\n" are different raw tokens; both collapse to a
    # single " " after normalization).
    norm_canon, canon_orig_pos = _normalize_for_align(canonical_text)
    norm_xml, _xml_orig_pos = _normalize_for_align(docx.text)

    # The default (cleanup=True) diff swallows "Fees" into a neighbouring
    # edit -- no "equal" op covers it at all.
    default_changes = diff(norm_canon, norm_xml, mode="word")
    fees_start = canonical_text.index("Fees")
    fees_end = fees_start + len("Fees")
    norm_fees_start = canon_orig_pos.index(fees_start)
    norm_fees_end = canon_orig_pos.index(fees_end)
    covered = any(
        c.op == "equal" and c.old_start <= norm_fees_start and c.old_end >= norm_fees_end
        for c in default_changes
    )
    assert not covered, "test fixture no longer demonstrates the absorption bug"

    # align_document's own alignment must still map every char of "Fees"
    # to the right paragraph.
    alignment = align_document(canonical_text, docx)
    for i, ch in enumerate("Fees"):
        canon_idx = fees_start + i
        xml_idx = alignment.canonical_to_xml.get(canon_idx)
        assert xml_idx is not None, f"'Fees'[{i}] unmapped"
        assert docx.chars[xml_idx].char == ch
        assert docx.chars[xml_idx].paragraph_index == 0
