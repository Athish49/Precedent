"""Integration coverage for the heading-repair fix's actual effect on the
real DOCX export pipeline (``app/services/export/``, NOT touched by this
fix -- consumed here only as a read-only verifier).

The underlying bug (documented at length in
``tests/integration/test_docx_export_combined.py`` and reproduced directly
in ``tests/integration/test_docx_export_numbered.py::
test_rendered_pdf_heading_full_rewrite_unlabeled_cascades_later_clause_numbers``):
a full-clause rewrite whose ``replacement_text`` drops the clause's own
heading/number makes export's own ``selection.place_candidates`` refuse to
place the redline at all (Case A: the clause's own numbered heading
paragraph is among the unmatched labeled deletes) -- the whole redline goes
to the appendix instead, and on a flat/unnumbered clause (no Case-A
label-based refusal possible) the heading paragraph's own text would
instead be destroyed in place (the `test_docx_export_combined.py` finding).

This file runs `targeting.repair_heading` -- the upstream fix -- against
the SAME fixture/replacement shapes those two tests use, and confirms the
repaired text behaves correctly through the real export pipeline: the
previously-appendixed multi-paragraph headless rewrite now PLACES, and a
body-only edit's heading paragraph shows no tracked change of its own.
"""

from __future__ import annotations

import io
import uuid
import zipfile

import pytest
from lxml import etree

from app.core.diff.differ import diff as _diff
from app.services.export import selection
from app.services.export.docx_reader import align_document, read_docx
from app.services.export.docx_writer import (
    _accept_all,
    _max_existing_id,
    repackage,
    verify_round_trip,
    write_docx,
)
from app.services.redline import targeting
from tests.integration.test_docx_export_e2e import (
    _full_pipeline,
    family_index,  # noqa: F401 -- re-exported pytest fixture
    runin,  # noqa: F401
    styled,  # noqa: F401
)
from tests.integration.test_docx_export_numbered import (
    FakeClause,
    _build_fixture,
    _convert_to_pdf_text,  # noqa: F401 -- reused, see this module's own docstring
    _label_before,  # noqa: F401
    _pdftotext_available,
    _soffice_available,
    fixture_a,  # noqa: F401 -- re-exported pytest fixture, per the task's own instruction
    fixture_b,  # noqa: F401
)

# This file deliberately reuses a handful of `test_docx_export_numbered.py`'s
# own underscore-prefixed helpers (the PDF-render/accept-all/label-locate
# machinery), beyond the `fixture_a`/`fixture_b` pytest fixtures the task
# explicitly calls out -- duplicating a real `soffice`+`pdftotext` render
# pipeline a second time would be pure busywork with no coverage benefit;
# see this module's own docstring/the task report for why this one file is
# the deliberate exception to "never import private test helpers across
# files".
_RENDER_SKIP = pytest.mark.skipif(
    not (_soffice_available() and _pdftotext_available()),
    reason="soffice/pdftotext not available in this environment",
)


def _cand(
    clause: FakeClause, text: str, *, redline_id: uuid.UUID | None = None
) -> selection.RedlineCandidate:
    """Copied-and-adapted from `test_docx_export_numbered.py`'s own
    private `_cand` -- never imported across files (same policy that
    file's own docstring states), rebuilt here instead."""
    changes = _diff(clause.text, text, mode="word")
    import dataclasses

    return selection.RedlineCandidate(
        redline_id=redline_id or uuid.uuid4(),
        label=clause.title,
        status="accepted",
        is_insertion=False,
        proposed_text=text,
        clause_char_start=clause.char_start,
        clause_char_end=clause.char_end,
        clause_text=clause.text,
        replacement_text=text,
        stored_tracked_changes=tuple(dataclasses.asdict(c) for c in changes),
        heading_text=getattr(clause, "heading_text", None),
    )


# ---------------------------------------------------------------------------
# The documented bug case: a wholesale, headless rewrite of clause 1's own
# multi-paragraph (heading + 2 numbered sub-clauses) text, BEFORE vs. AFTER
# the upstream heading-repair fix.
# ---------------------------------------------------------------------------


def test_headless_multiparagraph_rewrite_appendixes_before_repair(fixture_a):  # noqa: F811
    zip_bytes, canonical_text, clauses = fixture_a
    clause1 = clauses[0]
    headless_text = (
        "This clause has been completely rewritten with an entirely new "
        "heading-less paragraph of replacement language for adversarial "
        "testing purposes.\n\n"
    )
    cand = _cand(clause1, headless_text)

    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)
    placement = selection.place_candidates(docx, alignment, [cand])

    assert not placement.edits, "the UN-repaired headless rewrite is the documented bug case"
    assert len(placement.appendix) == 1


def test_headless_multiparagraph_rewrite_places_after_repair(fixture_a):  # noqa: F811
    """The SAME rewrite as above, run through `targeting.repair_heading`
    first -- the fix this task adds upstream of export. Once the
    clause's own heading is restored, export places the redline instead
    of appendixing it."""
    zip_bytes, canonical_text, clauses = fixture_a
    clause1 = clauses[0]
    headless_text = (
        "This clause has been completely rewritten with an entirely new "
        "heading-less paragraph of replacement language for adversarial "
        "testing purposes.\n\n"
    )
    repaired_text, warning = targeting.repair_heading(
        clause1.heading_text, clause1.text, headless_text
    )
    assert warning is None
    assert repaired_text.startswith(clause1.heading_text)

    cand = _cand(clause1, repaired_text)

    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)
    placement = selection.place_candidates(docx, alignment, [cand])

    assert placement.edits, "the repaired rewrite should place, not appendix"
    assert not placement.appendix

    wr = write_docx(docx, placement.edits, placement.appendix)
    assert cand.redline_id in wr.placed_redline_ids
    assert cand.redline_id not in wr.appendix_redline_ids


def test_headless_multiparagraph_rewrite_places_after_repair_style_inherited(fixture_b):  # noqa: F811
    """Same as above, on fixture B's style-inherited `w:numPr` shape."""
    zip_bytes, canonical_text, clauses = fixture_b
    clause1 = clauses[0]
    headless_text = (
        "This clause has been completely rewritten with an entirely new "
        "heading-less paragraph of replacement language for adversarial "
        "testing purposes.\n\n"
    )
    repaired_text, _ = targeting.repair_heading(clause1.heading_text, clause1.text, headless_text)

    cand = _cand(clause1, repaired_text)
    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)
    placement = selection.place_candidates(docx, alignment, [cand])

    assert placement.edits
    assert not placement.appendix


@_RENDER_SKIP
def test_later_clause_numbers_unaffected_by_repair_and_placement(fixture_a, tmp_path):  # noqa: F811
    """Clauses 2 and 3 (and their own sub-clauses) are never part of this
    redline at all -- placing the repaired clause 1 rewrite must not
    touch their own numbers. Rendered through the REAL accept-all -> PDF
    pipeline (not just an XML node count, which a tracked
    delete/insert pair would not move at all even if numbering broke) --
    the same `_label_before` oracle `test_docx_export_numbered.py`'s own
    numbering tests use."""
    zip_bytes, canonical_text, clauses = fixture_a
    clause1 = clauses[0]
    headless_text = (
        "This clause has been completely rewritten with an entirely new "
        "heading-less paragraph of replacement language for adversarial "
        "testing purposes.\n\n"
    )
    repaired_text, warning = targeting.repair_heading(
        clause1.heading_text, clause1.text, headless_text
    )
    assert warning is None
    cand = _cand(clause1, repaired_text)

    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)
    placement = selection.place_candidates(docx, alignment, [cand])
    assert placement.edits and not placement.appendix

    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert cand.redline_id in wr.placed_redline_ids

    original_root = etree.fromstring(
        zipfile.ZipFile(io.BytesIO(zip_bytes)).read(docx.document_part_path)
    )
    own_start = _max_existing_id(original_root) + 1
    exported_root = etree.fromstring(wr.document_xml)
    _accept_all(exported_root, own_start)
    accepted_xml = etree.tostring(
        exported_root, xml_declaration=True, encoding="UTF-8", standalone=True
    )
    accepted_bytes = repackage(zip_bytes, docx.document_part_path, accepted_xml)
    text = _convert_to_pdf_text(accepted_bytes, tmp_path, "heading_repair_later_clauses")

    # Clause 1's own rewrite is now placed and keeps its "1." label.
    assert _label_before(text, "Service Levels 1") == "1."
    # Clauses 2 and 3 (never touched by this redline) keep their own
    # top-level numbers AND their own sub-clause numbers -- no cascade.
    assert _label_before(text, "Service Levels 2") == "2."
    assert _label_before(text, "Service Levels 3") == "3."
    clause2_region = text[text.index("Service Levels 2") : text.index("Service Levels 3")]
    assert _label_before(clause2_region, "Uptime: The Service shall maintain") == "2.1."
    assert _label_before(clause2_region, "Response Times: The Provider") == "2.2."
    assert _label_before(text, "Uptime: The Service shall maintain", occurrence="last") == "3.1."
    assert _label_before(text, "Response Times: The Provider", occurrence="last") == "3.2."


# ---------------------------------------------------------------------------
# Body-only edit: the heading paragraph itself shows no tracked change at
# all once repair runs, confirming the repair is idempotent/no-op on text
# that already keeps its own heading, all the way through to the real
# diff the export pipeline's own tracked-changes rely on.
# ---------------------------------------------------------------------------


def test_body_only_edit_heading_paragraph_shows_no_tracked_change(fixture_a):  # noqa: F811
    zip_bytes, canonical_text, clauses = fixture_a
    clause1 = clauses[0]
    # A body-only edit that ALREADY keeps the heading -- repair_heading
    # must be a no-op here (case 1), so the heading paragraph's own
    # content is never touched by the diff export renders tracked
    # changes from.
    already_fine_text = clause1.text.replace("99.9%", "99.99%")
    repaired_text, warning = targeting.repair_heading(
        clause1.heading_text, clause1.text, already_fine_text
    )
    assert warning is None
    assert repaired_text == already_fine_text

    changes = _diff(clause1.text, repaired_text, mode="word")
    heading_len = len(clause1.heading_text)
    for change in changes:
        if change.op == "equal":
            continue
        if change.old_start == -1:
            continue
        assert change.old_start >= heading_len, (
            f"body-only edit produced a tracked change inside the heading: {change!r}"
        )


def test_build_fixture_helper_importable_directly():
    """Sanity check that this file's own reuse of
    `test_docx_export_numbered`'s fixtures/helpers is wired correctly --
    `_build_fixture` is importable and produces the expected shape."""
    zip_bytes, canonical_text, clauses = _build_fixture(
        style_inherited=False, odd_last_section=False
    )
    assert len(clauses) == 3
    assert clauses[0].heading_text == "1. Service Levels 1"


# ---------------------------------------------------------------------------
# Real fixtures: msa_styled.docx / msa_runin.docx, via the REAL ingest
# pipeline's own `ClauseDraft` data (`styled`/`runin`/`family_index`
# fixtures, reused from `test_docx_export_e2e.py` -- same reuse policy as
# this module's own docstring states).
# ---------------------------------------------------------------------------


def _real_cand(clause, text: str, *, redline_id: uuid.UUID | None = None):
    return _cand(clause, text, redline_id=redline_id)


def test_msa_styled_headless_rewrite_places_after_repair(styled):  # noqa: F811
    result, zip_bytes = styled
    clause = next(
        c for c in result.clauses if c.heading_text and "Service Levels" in c.heading_text
    )
    assert clause.heading_text is not None
    headless_text = "Supplier shall maintain at least 99.99% uptime, measured monthly."
    repaired_text, warning = targeting.repair_heading(
        clause.heading_text, clause.text, headless_text
    )
    assert warning is None
    assert repaired_text.startswith(clause.heading_text)

    cand = _real_cand(clause, repaired_text)
    placement, wr, _final_bytes = _full_pipeline(zip_bytes, result.document.text, [cand])
    assert placement.edits and not placement.appendix
    assert cand.redline_id in wr.placed_redline_ids


def test_msa_runin_headless_rewrite_places_after_repair(runin):  # noqa: F811
    result, zip_bytes = runin
    clause = next(
        c for c in result.clauses if c.heading_text and "Service Levels" in c.heading_text
    )
    assert clause.heading_text is not None
    headless_text = "Supplier shall maintain at least 99.99% uptime, measured monthly."
    repaired_text, warning = targeting.repair_heading(
        clause.heading_text, clause.text, headless_text
    )
    assert warning is None
    assert repaired_text.startswith(clause.heading_text)

    cand = _real_cand(clause, repaired_text)
    placement, wr, _final_bytes = _full_pipeline(zip_bytes, result.document.text, [cand])
    assert placement.edits and not placement.appendix
    assert cand.redline_id in wr.placed_redline_ids


_WNS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _heading_paragraph_index(clause, alignment, docx) -> int:
    xs = alignment.canonical_to_xml.get(clause.char_start)
    if xs is None:
        pytest.skip("heading start does not map to an XML char on this fixture")
    return docx.chars[xs].paragraph_index


def _nth_paragraph_element(exported_root, index: int):
    paragraphs = list(exported_root.iter(f"{_WNS}p"))
    assert index < len(paragraphs), "paragraph count changed unexpectedly after export"
    return paragraphs[index]


def _has_tracked_change(p_element) -> bool:
    return bool(p_element.findall(f".//{_WNS}ins") + p_element.findall(f".//{_WNS}del"))


def _retained_text(p_element) -> str:
    """Concatenated text of every `w:t` in *p_element* that is NOT a
    descendant of a `w:ins`/`w:del` -- i.e. text export left literally
    untouched (not re-emitted as a tracked change at all), in document
    order. Only meaningful for a SMALL, partial edit where some runs
    genuinely pass through unchanged -- see `_visible_text` below for
    why a wholesale paragraph rewrite needs a different check."""
    parts: list[str] = []
    for t in p_element.iter(f"{_WNS}t"):
        ancestor = t.getparent()
        tracked = False
        while ancestor is not None:
            if ancestor.tag in (f"{_WNS}ins", f"{_WNS}del"):
                tracked = True
                break
            ancestor = ancestor.getparent()
        if not tracked:
            parts.append(t.text or "")
    return "".join(parts)


def _visible_text(p_element) -> str:
    """Concatenated text of every `w:t` in *p_element* that is NOT a
    descendant of a `w:del` -- i.e. what a reader sees in this paragraph
    once every tracked change is accepted (plain text and `w:ins` text
    both count; only `w:delText`'s own parent `w:del` is excluded).

    Before `selection._heading_body_split_hunk` existed, a WHOLESALE
    rewrite of a run-in clause made `write_docx` delete and re-insert the
    heading's own text rather than leave it as a literally untouched run
    (observed directly against the real msa_runin fixture) -- `_visible_
    text`'s content-level check was needed because `_retained_text`
    below didn't suffice for that case. With the fix in place, the
    heading's own run for a run-in wholesale rewrite IS left literally
    untouched (see the `_retained_text` assertion in the test below) --
    this helper is kept for the styled-fixture tests, which still only
    need the weaker "paragraph reads as the heading once accepted"
    guarantee."""
    parts: list[str] = []
    for t in p_element.iter(f"{_WNS}t"):
        ancestor = t.getparent()
        deleted = False
        while ancestor is not None:
            if ancestor.tag == f"{_WNS}del":
                deleted = True
                break
            ancestor = ancestor.getparent()
        if not deleted:
            parts.append(t.text or "")
    return "".join(parts)


def test_msa_styled_heading_paragraph_untouched_after_headless_repair(styled):  # noqa: F811
    """Starting from a HEADLESS body-only rewrite (the actual bug input,
    not text that already has its heading), repair it, export, and check
    the real exported paragraph XML -- not a string diff -- for the
    clause's own heading paragraph: no `w:ins`/`w:del` descendants at
    all. The companion test right below proves this check would actually
    fail on the UN-repaired input, so it isn't vacuous."""
    result, zip_bytes = styled
    clause = next(
        c for c in result.clauses if c.heading_text and "Service Levels" in c.heading_text
    )
    headless_text = "Supplier shall maintain at least 99.99% uptime, measured monthly."
    repaired_text, warning = targeting.repair_heading(
        clause.heading_text, clause.text, headless_text
    )
    assert warning is None
    assert repaired_text.startswith(clause.heading_text)

    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    heading_index = _heading_paragraph_index(clause, alignment, docx)

    cand = _real_cand(clause, repaired_text)
    placement = selection.place_candidates(docx, alignment, [cand])
    assert placement.edits and not placement.appendix
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)

    exported_root = etree.fromstring(wr.document_xml)
    heading_p = _nth_paragraph_element(exported_root, heading_index)
    assert not _has_tracked_change(heading_p), (
        "the restored heading paragraph must carry no w:ins/w:del at all"
    )
    # Pin the paragraph identity itself, not just "no tracked change
    # anywhere nearby": the styled heading is its own whole paragraph,
    # so its visible text must be EXACTLY the heading -- this fails if
    # `_heading_paragraph_index` ever resolved to the wrong paragraph.
    assert _visible_text(heading_p) == clause.heading_text


def test_msa_styled_heading_paragraph_shows_tracked_change_when_unrepaired(styled):  # noqa: F811
    """Negative control for the test above: the SAME headless rewrite,
    run through export WITHOUT the heading-repair fix, does leave a
    tracked change (w:ins and/or w:del) inside the heading paragraph --
    proving the assertion above is not vacuously true for this fixture."""
    result, zip_bytes = styled
    clause = next(
        c for c in result.clauses if c.heading_text and "Service Levels" in c.heading_text
    )
    headless_text = "Supplier shall maintain at least 99.99% uptime, measured monthly."

    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    heading_index = _heading_paragraph_index(clause, alignment, docx)

    cand = _real_cand(clause, headless_text)
    placement = selection.place_candidates(docx, alignment, [cand])
    assert placement.edits and not placement.appendix, (
        "this fixture's un-repaired headless rewrite is expected to place "
        "(in-place corruption), not appendix -- re-check this assumption "
        "if it ever appendixes instead"
    )
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)

    exported_root = etree.fromstring(wr.document_xml)
    heading_p = _nth_paragraph_element(exported_root, heading_index)
    assert _has_tracked_change(heading_p), (
        "expected the UN-repaired headless rewrite to leave a tracked "
        "change inside the heading paragraph -- the documented bug"
    )


def test_msa_runin_wholesale_rewrite_accepted_text_has_heading_after_repair(runin):  # noqa: F811
    """Run-in shape, WHOLESALE rewrite (the whole clause replaced, not a
    small in-body edit): heading and body share one physical paragraph.
    This pins the exact below-threshold regime
    `_heading_body_split_hunk` (`app.services.export.selection`) targets
    -- a wholesale body rewrite that keeps the heading verbatim still
    scores BELOW `paragraph_diff._SIMILARITY_THRESHOLD` against the old
    paragraph, so `diff_paragraphs` itself must still return exactly one
    `delete_paragraph` + one `insert_paragraph` (NOT a `paired` op) for
    this clause/replacement pair; if a future wording tweak ever moved
    this onto the already-working `paired` path, this assertion is what
    would catch that silently changing what this test actually exercises.

    With the fix, the heading's own run is left completely untouched
    (same `rPr` identity as the source document, still bold) -- not
    merely "the accepted text starts with the heading" (a wholesale
    rewrite). Only the body is tracked as a separate change: the ``w:del``
    holds exactly the old body, and the ``w:ins`` holds the new body."""
    result, zip_bytes = runin
    clause = next(
        c for c in result.clauses if c.heading_text and "Service Levels" in c.heading_text
    )
    headless_text = "Supplier shall maintain at least 99.99% uptime, measured monthly."
    repaired_text, warning = targeting.repair_heading(
        clause.heading_text, clause.text, headless_text
    )
    assert warning is None
    assert repaired_text.startswith(clause.heading_text)

    # Pin the below-threshold regime this fix targets.
    from app.services.export.paragraph_diff import diff_paragraphs

    ops = diff_paragraphs(clause.text, repaired_text)
    assert [op.kind for op in ops] == ["delete_paragraph", "insert_paragraph"], (
        "expected this clause/replacement pair to stay in the below-"
        "threshold delete+insert regime this fix targets, got "
        f"{[op.kind for op in ops]!r} -- if a wording tweak moved this "
        "onto the already-working `paired` path, this test no longer "
        "exercises `_heading_body_split_hunk` at all"
    )

    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    heading_index = _heading_paragraph_index(clause, alignment, docx)
    original_root = etree.fromstring(
        zipfile.ZipFile(io.BytesIO(zip_bytes)).read(docx.document_part_path)
    )
    original_heading_p = _nth_paragraph_element(original_root, heading_index)
    original_heading_run = next(iter(original_heading_p.iter(f"{_WNS}r")))
    original_heading_rpr = original_heading_run.find(f"{_WNS}rPr")
    assert original_heading_rpr is not None
    assert original_heading_rpr.find(f"{_WNS}b") is not None, (
        "expected the source fixture's own heading run to be bold -- "
        "otherwise this test can't tell a preserved bold run apart from "
        "a lost one"
    )

    cand = _real_cand(clause, repaired_text)
    placement = selection.place_candidates(docx, alignment, [cand])
    assert placement.edits and not placement.appendix
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)

    exported_root = etree.fromstring(wr.document_xml)
    heading_p = _nth_paragraph_element(exported_root, heading_index)

    visible = _visible_text(heading_p)
    assert visible.startswith(clause.heading_text), (
        f"expected the accepted-text of this paragraph to start with the heading, got "
        f"{visible[:60]!r}"
    )

    retained = _retained_text(heading_p)
    assert retained.startswith(clause.heading_text), (
        "expected the heading's own run to be left LITERALLY untouched "
        f"(no w:ins/w:del at all) -- retained text was {retained[:60]!r}"
    )

    # The heading run's own rPr must be unchanged (bold preserved).
    heading_runs = [
        r
        for r in heading_p.iter(f"{_WNS}r")
        if r.getparent().tag not in (f"{_WNS}ins", f"{_WNS}del")
    ]
    assert heading_runs, "expected at least one literally-untouched run in the heading paragraph"
    heading_run = heading_runs[0]
    heading_rpr = heading_run.find(f"{_WNS}rPr")
    assert heading_rpr is not None and heading_rpr.find(f"{_WNS}b") is not None, (
        "expected the heading's own run to keep its original bold formatting"
    )
    assert etree.tostring(heading_rpr) == etree.tostring(original_heading_rpr), (
        "expected the heading run's rPr to be byte-identical to the source document's"
    )

    # No w:ins/w:del anywhere in the paragraph contains the heading text.
    for tracked in heading_p.iter(f"{_WNS}ins", f"{_WNS}del"):
        tracked_text = "".join(t.text or "" for t in tracked.iter(f"{_WNS}t", f"{_WNS}delText"))
        assert clause.heading_text not in tracked_text, (
            f"expected no tracked change to contain the heading text, found it in {tracked_text!r}"
        )

    # The w:del holds exactly the old body; the w:ins holds exactly the
    # new body, with the body run's own (non-bold) rPr, not the
    # heading's.
    old_body = clause.text[len(clause.heading_text) :].lstrip(". ").rstrip()
    del_els = heading_p.findall(f"{_WNS}del")
    assert len(del_els) == 1
    del_text = "".join(t.text or "" for t in del_els[0].iter(f"{_WNS}delText"))
    assert del_text == old_body

    ins_els = heading_p.findall(f"{_WNS}ins")
    assert len(ins_els) == 1
    ins_text = "".join(t.text or "" for t in ins_els[0].iter(f"{_WNS}t"))
    assert ins_text == headless_text
    # The inserted body run's own rPr must be the BODY run's (not bold),
    # not the heading's own bold rPr.
    ins_run = next(iter(ins_els[0].iter(f"{_WNS}r")))
    ins_rpr = ins_run.find(f"{_WNS}rPr")
    original_body_run = original_heading_p.findall(f"{_WNS}r")[1]
    original_body_rpr = original_body_run.find(f"{_WNS}rPr")
    assert (ins_rpr is None) == (original_body_rpr is None)
    if ins_rpr is not None:
        assert ins_rpr.find(f"{_WNS}b") is None, (
            "expected the inserted body text to NOT inherit the heading's bold formatting"
        )


def test_msa_runin_wholesale_rewrite_accepted_text_missing_heading_when_unrepaired(
    runin,  # noqa: F811
):
    """Negative control for the test above: without the fix, the
    accepted text is missing the heading -- proving the assertion above
    isn't vacuously true for this fixture."""
    result, zip_bytes = runin
    clause = next(
        c for c in result.clauses if c.heading_text and "Service Levels" in c.heading_text
    )
    headless_text = "Supplier shall maintain at least 99.99% uptime, measured monthly."

    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    heading_index = _heading_paragraph_index(clause, alignment, docx)

    cand = _real_cand(clause, headless_text)
    placement = selection.place_candidates(docx, alignment, [cand])
    assert placement.edits and not placement.appendix
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)

    exported_root = etree.fromstring(wr.document_xml)
    heading_p = _nth_paragraph_element(exported_root, heading_index)
    visible = _visible_text(heading_p)
    assert not visible.startswith(clause.heading_text), (
        "expected the UN-repaired headless rewrite's accepted text to be "
        "missing the heading -- the documented bug"
    )


def test_msa_runin_small_body_edit_keeps_heading_as_a_literally_untouched_run(runin):  # noqa: F811
    """Distinct from the wholesale-rewrite tests above: a SMALL in-body
    edit actually exercises the repair (the model drops the heading on a
    one-word body edit -- a headless input, not text that already has
    its heading) and is NOT rewritten wholesale by `write_docx` here --
    the heading's own run passes through literally untouched (confirmed
    directly against this fixture's XML), so `_retained_text` (not just
    `_visible_text`) must also start with the heading."""
    result, zip_bytes = runin
    clause = next(
        c for c in result.clauses if c.heading_text and "Service Levels" in c.heading_text
    )
    headless_body = (
        clause.text[len(clause.heading_text) :].lstrip(". \n").replace("99.9%", "99.99%")
    )
    repaired_text, warning = targeting.repair_heading(
        clause.heading_text, clause.text, headless_body
    )
    assert warning is None
    assert repaired_text == clause.text.replace("99.9%", "99.99%")

    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    heading_index = _heading_paragraph_index(clause, alignment, docx)

    cand = _real_cand(clause, repaired_text)
    placement = selection.place_candidates(docx, alignment, [cand])
    assert placement.edits and not placement.appendix
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)

    exported_root = etree.fromstring(wr.document_xml)
    heading_p = _nth_paragraph_element(exported_root, heading_index)
    retained = _retained_text(heading_p)
    assert retained.startswith(clause.heading_text), (
        f"expected the heading's own run to pass through literally "
        f"untouched for a small body-only edit, got {retained[:60]!r}"
    )


# ---------------------------------------------------------------------------
# Multi-paragraph headless rewrite with TWO unlabelled replacement
# paragraphs (not just one) -- report which shape places vs. appendixes.
# ---------------------------------------------------------------------------


def test_headless_rewrite_with_two_unlabelled_paragraphs(fixture_a):  # noqa: F811
    zip_bytes, canonical_text, clauses = fixture_a
    clause1 = clauses[0]
    headless_text = (
        "This clause has been completely rewritten for adversarial testing "
        "purposes.\n\n"
        "A second, entirely new unlabelled paragraph follows it.\n\n"
    )
    repaired_text, warning = targeting.repair_heading(
        clause1.heading_text, clause1.text, headless_text
    )
    assert warning is None
    assert repaired_text.startswith(clause1.heading_text)

    cand = _cand(clause1, repaired_text)
    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)
    placement = selection.place_candidates(docx, alignment, [cand])

    # Measured directly (not guessed, and not explained by a claim about
    # `selection.py`'s own internals that this test doesn't verify): a
    # clause with 3 labelled paragraphs (heading + 2 numbered
    # sub-clauses) replaced by 1 restored heading + 2 UNlabelled body
    # paragraphs PLACES here, empirically, on this fixture. This is the
    # actual, confirmed outcome -- if a future `selection.py` change
    # makes this appendix instead, this assertion is meant to catch that
    # regression rather than silently accept either outcome.
    assert placement.edits and not placement.appendix, (
        f"expected this repaired 3-labelled-paragraph clause replaced by a "
        f"1-heading + 2-unlabelled-paragraph redline to PLACE, got "
        f"edits={len(placement.edits)} appendix={len(placement.appendix)}"
    )
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert cand.redline_id in wr.placed_redline_ids


def test_headless_rewrite_preserving_original_labelled_subclauses_places(fixture_a):  # noqa: F811
    """Distinct from the unlabelled-paragraph variant above: here the
    model keeps both sub-clauses' OWN literal "1.1."/"1.2." labels
    verbatim (as the two real msa fixtures' bodies normally do) and only
    drops clause 1's own top-level heading line -- the narrowest,
    most realistic form of the bug."""
    zip_bytes, canonical_text, clauses = fixture_a
    clause1 = clauses[0]
    body_only = clause1.text[len(clause1.heading_text) + 2 :]  # strip "<heading>\n\n"
    assert body_only.startswith("1.1.")
    # A real (non-degenerate) edit, not just a byte-identical round trip --
    # export rejects/short-circuits a truly no-op candidate, which would
    # make this test pass without actually exercising placement.
    body_only = body_only.replace("99.9%", "99.99%")

    repaired_text, warning = targeting.repair_heading(clause1.heading_text, clause1.text, body_only)
    assert warning is None
    assert repaired_text == clause1.text.replace("99.9%", "99.99%")

    cand = _cand(clause1, repaired_text)
    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)
    placement = selection.place_candidates(docx, alignment, [cand])

    assert placement.edits and not placement.appendix
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert cand.redline_id in wr.placed_redline_ids
