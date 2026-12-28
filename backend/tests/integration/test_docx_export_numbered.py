"""Adversarial acceptance tests for native .docx export against AUTO-NUMBERED
clauses (module 3a/3b of the export pipeline).

Builds its own minimal, programmatically-generated fixtures (never real
contract documents, and never the `msa_styled`/`msa_runin` fixtures used by
`test_docx_export_e2e.py`) so the sweep can target numbering shapes the
other adversarial tests don't exercise directly:

  - Fixture A: headings AND sub-clauses numbered via DIRECT `<w:numPr>`
    (no literal "1.", "1.1." etc. anywhere in a `<w:t>` -- only in the
    canonical/rendered text, same technique as
    `test_mutation_full_document_auto_numbering_places_end_of_clause_appends`).
  - Fixture B: the same shape, but the numbering comes from a PARAGRAPH
    STYLE's own `w:pPr/w:numPr` (an inherited number), not a direct one on
    each paragraph -- a materially different code path for whether the
    writer's "every new paragraph gets an explicit numId=0 override"
    actually overrides inherited numbering too.
  - Fixture C: one clause whose label text ("Exhibit C. ...",
    "Appendix 3.1 ...") does not match `selection._LABEL_RE` at all.
    Appendixing that clause's edits is an acceptable outcome; silently
    producing wrong/corrupted content is not.

No database, no network, no LLM. Only this file is written to or modified;
nothing under `app/` is touched.
"""

from __future__ import annotations

import io
import re
import subprocess
import uuid
import zipfile
from dataclasses import dataclass

import pytest
from docx import Document
from lxml import etree

from app.services.export import selection
from app.services.export.docx_reader import (
    _normalize_for_align,
    align_document,
    read_docx,
)
from app.services.export.docx_writer import (
    VerificationFailedError,
    _accept_all,
    _expected_accept_text,
    _max_existing_id,
    repackage,
    verify_round_trip,
    write_docx,
)

_WNS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W = f"{{{_WNS}}}"


def _qn(tag: str) -> str:
    return f"{_W}{tag}"


# ---------------------------------------------------------------------------
# A plain, ORM-free stand-in for the real ingest pipeline's `ClauseDraft`,
# carrying only the attributes `_cand`/`_edit_classes` (copied below from
# `test_docx_export_e2e.py`) actually read.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FakeClause:
    ordinal: int
    title: str
    heading_text: str
    text: str
    char_start: int
    char_end: int
    # Ground-truth label length for each "\n\n"-separated paragraph of
    # `text` (0 for a paragraph with no label), known directly from how
    # the fixture was built -- used by the TEST's own content-verification
    # oracle below instead of `selection._evidenced_label_len`/`_LABEL_RE`,
    # so the oracle can still tell real content apart from a label on
    # fixture C's labels that `_LABEL_RE` itself is deliberately built NOT
    # to recognize (relying on the same regex the code under test uses
    # would make the oracle blind in exactly the cases it needs to check).
    label_lens: tuple[int, ...] = ()
    level: int = 1


# ---------------------------------------------------------------------------
# Fixture construction: a 3-section numbered document, built fresh with
# python-docx, then post-processed (strip the literal label text out of the
# run, attach numbering) exactly like the e2e suite's own numbering
# mutation test does to a real fixture.
# ---------------------------------------------------------------------------

_NUM_ID = 9001
_ABSTRACT_ID = 9001
_HEADING_STYLE_ID = "PrecedentNumHeading"
_SUB_STYLE_ID = "PrecedentNumSub"


def _add_multilevel_abstract_num(numbering_root: etree._Element) -> None:
    """Appends one abstractNum (ilvl 0 = "%1.", ilvl 1 = "%1.%2.", both
    plain decimal, default restart behaviour) plus the `w:num` that
    references it, so headings using it at ilvl 0 render 1., 2., 3. and
    each one's own sub-clauses at ilvl 1 restart at .1/.2 underneath it --
    a realistic multi-level numbered-contract shape."""
    abstract = etree.SubElement(numbering_root, _qn("abstractNum"))
    abstract.set(_qn("abstractNumId"), str(_ABSTRACT_ID))
    for ilvl, lvl_text in ((0, "%1."), (1, "%1.%2.")):
        lvl = etree.SubElement(abstract, _qn("lvl"))
        lvl.set(_qn("ilvl"), str(ilvl))
        etree.SubElement(lvl, _qn("start")).set(_qn("val"), "1")
        etree.SubElement(lvl, _qn("numFmt")).set(_qn("val"), "decimal")
        etree.SubElement(lvl, _qn("lvlText")).set(_qn("val"), lvl_text)
        etree.SubElement(lvl, _qn("lvlJc")).set(_qn("val"), "left")
    num = etree.SubElement(numbering_root, _qn("num"))
    num.set(_qn("numId"), str(_NUM_ID))
    etree.SubElement(num, _qn("abstractNumId")).set(_qn("val"), str(_ABSTRACT_ID))


def _add_numbered_styles(styles_root: etree._Element) -> None:
    """Two paragraph styles that each carry their OWN `w:numPr` inside
    their `w:pPr` (ilvl 0 / ilvl 1 of the same numId) -- fixture B's
    style-INHERITED numbering, as opposed to fixture A's direct numPr on
    each paragraph."""
    for style_id, ilvl in ((_HEADING_STYLE_ID, 0), (_SUB_STYLE_ID, 1)):
        style = etree.SubElement(styles_root, _qn("style"))
        style.set(_qn("type"), "paragraph")
        style.set(_qn("styleId"), style_id)
        etree.SubElement(style, _qn("name")).set(_qn("val"), style_id)
        etree.SubElement(style, _qn("basedOn")).set(_qn("val"), "Normal")
        ppr = etree.SubElement(style, _qn("pPr"))
        numpr = etree.SubElement(ppr, _qn("numPr"))
        etree.SubElement(numpr, _qn("ilvl")).set(_qn("val"), str(ilvl))
        etree.SubElement(numpr, _qn("numId")).set(_qn("val"), str(_NUM_ID))


def _ensure_ppr(p: etree._Element) -> etree._Element:
    ppr = p.find(_qn("pPr"))
    if ppr is None:
        ppr = etree.Element(_qn("pPr"))
        p.insert(0, ppr)
    return ppr


def _apply_direct_numpr(p: etree._Element, ilvl: int) -> None:
    ppr = _ensure_ppr(p)
    numpr = etree.SubElement(ppr, _qn("numPr"))
    etree.SubElement(numpr, _qn("ilvl")).set(_qn("val"), str(ilvl))
    etree.SubElement(numpr, _qn("numId")).set(_qn("val"), str(_NUM_ID))


def _apply_style_numpr(p: etree._Element, style_id: str) -> None:
    ppr = _ensure_ppr(p)
    pstyle = etree.Element(_qn("pStyle"))
    pstyle.set(_qn("val"), style_id)
    ppr.insert(0, pstyle)


def _strip_label(p: etree._Element, label_len: int) -> None:
    """Removes the leading `label_len` characters of this paragraph's own
    FIRST run's text -- simulating Word's auto-numbering, which is never
    present as literal text, only as rendered output the reader cannot
    see at all (see `docx_reader`'s total lack of `w:numPr` handling)."""
    t = p.find(f".//{_qn('t')}")
    assert t is not None and t.text and len(t.text) >= label_len
    t.text = t.text[label_len:]


def _section_texts(ordinal: int, odd_labels: bool) -> tuple[str, str, str, int, int, int]:
    """Returns (heading_text, sub1_text, sub2_text, heading_label_len,
    sub1_label_len, sub2_label_len) for one top-level section -- the
    label lengths are the exact number of leading characters that are
    "rendered-only" (present in the text below, stripped from the real
    XML run)."""
    if odd_labels:
        heading_label = f"Exhibit {chr(64 + ordinal)}. "
        sub1_label = f"Appendix {ordinal}.1 "
        sub2_label = f"Appendix {ordinal}.2 "
    else:
        heading_label = f"{ordinal}. "
        sub1_label = f"{ordinal}.1. "
        sub2_label = f"{ordinal}.2. "

    heading_text = f"{heading_label}Service Levels {ordinal}"
    sub1_text = (
        f"{sub1_label}Uptime: The Service shall maintain at least 99.9% availability "
        "measured monthly. Planned maintenance windows are excluded from this "
        "calculation."
    )
    sub2_text = (
        f"{sub2_label}Response Times: The Provider shall respond to Severity 1 "
        "incidents within one hour of notification. All other incidents shall be "
        "addressed within one business day."
    )
    return heading_text, sub1_text, sub2_text, len(heading_label), len(sub1_label), len(sub2_label)


def _build_fixture(
    *, style_inherited: bool, odd_last_section: bool
) -> tuple[bytes, str, list[FakeClause]]:
    """Builds a brand-new 3-section numbered .docx + its matching
    canonical text + `FakeClause` list (char offsets into the canonical
    text, mirroring the real ingest pipeline's `ClauseDraft` shape closely
    enough for `_cand`/`_edit_classes`/the label-aware content checker
    below).

    `odd_last_section=True` makes the THIRD section's labels
    ("Exhibit C. ...", "Appendix 3.1 ...") fall outside
    `selection._LABEL_RE` -- fixture C. Sections 1-2 always use ordinary
    digit labels so there is always a normal baseline to compare against,
    even in fixture C."""
    document = Document()
    numbering_root = document.part.numbering_part.element
    _add_multilevel_abstract_num(numbering_root)
    if style_inherited:
        _add_numbered_styles(document.styles.element)

    clauses: list[FakeClause] = []
    cursor = 0
    n_sections = 3
    for ordinal in range(1, n_sections + 1):
        odd = odd_last_section and ordinal == n_sections
        heading_text, sub1_text, sub2_text, h_len, s1_len, s2_len = _section_texts(ordinal, odd)

        p_heading = document.add_paragraph(heading_text)._p
        p_sub1 = document.add_paragraph(sub1_text)._p
        p_sub2 = document.add_paragraph(sub2_text)._p

        for p, label_len, ilvl in ((p_heading, h_len, 0), (p_sub1, s1_len, 1), (p_sub2, s2_len, 1)):
            _strip_label(p, label_len)
            if style_inherited:
                _apply_style_numpr(p, _HEADING_STYLE_ID if ilvl == 0 else _SUB_STYLE_ID)
            else:
                _apply_direct_numpr(p, ilvl)

        clause_text = heading_text + "\n\n" + sub1_text + "\n\n" + sub2_text + "\n\n"
        start = cursor
        end = start + len(clause_text)
        clauses.append(
            FakeClause(
                ordinal=ordinal,
                title=f"Service Levels {ordinal}",
                heading_text=heading_text,
                text=clause_text,
                char_start=start,
                char_end=end,
                label_lens=(h_len, s1_len, s2_len, 0),  # trailing "" from the final "\n\n"
            )
        )
        cursor = end

    canonical_text = "".join(c.text for c in clauses)
    assert canonical_text == "".join(c.text for c in clauses)  # sanity: offsets self-consistent

    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue(), canonical_text, clauses


@pytest.fixture(scope="module")
def fixture_a() -> tuple[bytes, str, list[FakeClause]]:
    return _build_fixture(style_inherited=False, odd_last_section=False)


@pytest.fixture(scope="module")
def fixture_b() -> tuple[bytes, str, list[FakeClause]]:
    return _build_fixture(style_inherited=True, odd_last_section=False)


@pytest.fixture(scope="module")
def fixture_c() -> tuple[bytes, str, list[FakeClause]]:
    return _build_fixture(style_inherited=False, odd_last_section=True)


# ---------------------------------------------------------------------------
# Copied-and-adapted helpers from `test_docx_export_e2e.py` (never import
# its private test helpers across files -- duplicated on purpose, per the
# task's "copy-and-adapt it into your own test file" instruction).
# ---------------------------------------------------------------------------


def _real_tracked_changes(old_text: str, new_text: str) -> tuple[dict, ...]:
    import dataclasses

    from app.core.diff.differ import diff as _diff

    changes = _diff(old_text, new_text, mode="word")
    return tuple(dataclasses.asdict(c) for c in changes)


def _cand(
    clause: FakeClause, text: str, *, status: str = "accepted", redline_id: uuid.UUID | None = None
) -> selection.RedlineCandidate:
    return selection.RedlineCandidate(
        redline_id=redline_id or uuid.uuid4(),
        label=clause.title,
        status=status,
        is_insertion=False,
        proposed_text=text,
        clause_char_start=clause.char_start,
        clause_char_end=clause.char_end,
        clause_text=clause.text,
        replacement_text=text,
        stored_tracked_changes=_real_tracked_changes(clause.text, text),
        heading_text=clause.heading_text,
    )


def _edit_classes(clause: FakeClause) -> dict[str, str]:
    text = clause.text
    heading = clause.heading_text or ""
    body_start = len(heading) + 2
    paras = text.split("\n\n")
    out: dict[str, str] = {}

    # Ground-truth label length of EACH paragraph (0 when absent), padded
    # to `len(paras)` -- used throughout below to skip past a numbered
    # fixture's own auto-number label when searching for "a real word/
    # sentence/digit inside the clause's prose", instead of accidentally
    # targeting the label itself (which has no XML counterpart at all and
    # so could only ever safely appendix, telling us nothing about how a
    # genuine prose edit behaves). Ground truth, not `selection._LABEL_RE`
    # /`_evidenced_label_len`, so this still behaves correctly on
    # fixture C's deliberately non-matching labels too.
    label_lens = list(clause.label_lens) + [0] * (len(paras) - len(clause.label_lens))
    first_body_label_len = label_lens[1] if len(paras) > 1 else 0
    content_start = body_start + first_body_label_len

    m = re.search(r"\d+", text[content_start:])
    if m:
        idx = content_start + m.start()
        bumped = str(int(m.group()) + 1)
        out["number_swap"] = text[:idx] + bumped + text[idx + len(m.group()) :]

    out["sentence_append"] = text.rstrip() + " This sentence was newly appended for testing.\n\n"

    first_para_break = text.find("\n\n", body_start)
    body_end = first_para_break if first_para_break != -1 else len(text)
    first_period = text.find(". ", content_start, body_end)
    if first_period != -1:
        # Keeps the first body paragraph's own label (unlike a flat
        # `text[:body_start] + ...`, which would also delete it) --
        # a real "delete this sentence" edit never removes the
        # paragraph's own auto-number along with it.
        out["sentence_delete"] = (
            text[: body_start + first_body_label_len] + text[first_period + 2 :]
        )

    out["full_rewrite"] = (
        text[:body_start] + "This clause has been completely rewritten for adversarial testing "
        "purposes with entirely new language.\n\n"
    )
    out["whole_delete"] = text[:body_start].rstrip() + "\n\n"

    if len(paras) > 2 and paras[1]:
        new_paras = list(paras)
        new_paras[1] = "This body paragraph was entirely replaced with new language."
        out["body_paragraph_full_replace"] = "\n\n".join(new_paras)
        # A SECOND variant of the same class that keeps the paragraph's
        # own label unchanged -- this is the shape that exercises
        # `selection._place_gap`'s labeled-delete/labeled-insert matching
        # (reusing the real numbered paragraph in place, via a genuine
        # "paired" op), which the unlabeled variant above never reaches
        # at all (it always goes through the no-matching-label delete
        # -then-anchor path instead).
        new_paras_labeled = list(paras)
        new_paras_labeled[1] = (
            paras[1][: label_lens[1]] + "This body paragraph was entirely replaced with new "
            "language, keeping its own label."
        )
        out["body_paragraph_full_replace_labeled"] = "\n\n".join(new_paras_labeled)

    real_body_idxs = [i for i, p in enumerate(paras) if p and i != 0]
    if len(real_body_idxs) >= 2:
        i1, i2 = real_body_idxs[0], real_body_idxs[-1]
        if i1 != i2:
            new_paras = list(paras)
            new_paras[i1] = new_paras[i1] + " Edit one."
            new_paras[i2] = new_paras[i2] + " Edit two."
            out["two_separate_edits"] = "\n\n".join(new_paras)

    if len(paras) >= 4:
        start = 1 if paras[0] == heading else 0
        if paras[start] and paras[start + 1]:
            # Merging two numbered sub-clauses into one paragraph drops
            # the SECOND one's own label (it no longer has its own
            # paragraph to carry a number on) -- keeping it as literal
            # mid-paragraph text ("...calculation. 1.2. Response
            # Times...") would be unrealistic AND would make the merge
            # unplaceable only because of a coincidental embedded label,
            # not because of anything this test actually wants to probe.
            next_label_len = label_lens[start + 1]
            merged_next = paras[start + 1][next_label_len:]
            out["paragraph_merge"] = "\n\n".join(
                paras[:start] + [paras[start] + " " + merged_next] + paras[start + 2 :]
            )
            mid = paras[start]
            mid_label_len = label_lens[start]
            split_region = mid[mid_label_len:]
            if ". " in split_region:
                i = mid_label_len + split_region.index(". ") + 2
                out["paragraph_split"] = "\n\n".join(
                    paras[:start] + [mid[:i], mid[i:]] + paras[start + 1 :]
                )
    return out


def _blank_paragraph_count(text: str) -> int:
    return sum(1 for line in text.split("\n") if not line.strip())


def _evidenced_labels_in_clause(clause: FakeClause) -> list[str]:
    """Every paragraph of `clause.text` (split on "\\n\\n", the same
    separator `_edit_classes` itself assumes) that carries a label, per
    the fixture's own GROUND TRUTH (`clause.label_lens`) -- deliberately
    NOT `selection._evidenced_label_len`/`_LABEL_RE`: fixture C exists
    specifically to probe a label shape that regex doesn't recognize, so
    an oracle built on the same regex would be blind exactly where it
    needs to see. These are stable across every `_edit_classes` output:
    none of them ever rewrites a kept paragraph's own leading label, only
    the content after it (or replaces the whole paragraph with brand-new,
    unlabeled text)."""
    paras = clause.text.split("\n\n")
    return [
        para[:label_len]
        for para, label_len in zip(paras, clause.label_lens, strict=False)
        if label_len
    ]


def _delabel_replacement_text(replacement_text: str, labels: list[str]) -> str:
    """Strips, from the START of each "\\n\\n"-separated paragraph of
    `replacement_text`, whichever (if any) of the clause's own known
    evidenced labels it begins with verbatim -- a brand-new paragraph
    `_edit_classes` substituted in (no label at all) is left untouched,
    exactly matching what the real exported "accepted" text would ever
    contain (an auto-number label never has an XML counterpart to begin
    with, so it can never appear in accepted text, kept or not)."""
    out_paras = []
    for para in replacement_text.split("\n\n"):
        matched = next((lab for lab in labels if para.startswith(lab)), None)
        out_paras.append(para[len(matched) :] if matched else para)
    return "\n\n".join(out_paras)


def _check_accepted_content_labeled(
    docx, alignment, clause: FakeClause, placement: selection.PlacementResult, replacement_text: str
) -> str | None:
    """Adapted from `test_docx_export_e2e._check_accepted_content`: the
    ONE change is that every paragraph's own label (if any -- taken from
    `clause.label_lens`/`_evidenced_labels_in_clause`, this fixture's own
    GROUND TRUTH set at construction time, deliberately NOT
    `selection._evidenced_label_len`/`_LABEL_RE` -- see
    `_evidenced_labels_in_clause`'s own docstring for why: fixture C's
    whole point is a label shape that regex doesn't recognize, so an
    oracle built on the same regex would be blind exactly where it needs
    to see) is stripped from `replacement_text` before comparing (the
    "accepted" side already excludes every label naturally -- a
    rendered-only label was never in the XML to begin with, so the writer
    can never emit it), instead of bailing out with "unverifiable" the
    instant the clause's first character doesn't map to a single real XML
    char (which is exactly what happens on every numbered fixture's
    clause, label or not -- see the task's own note on this). Still
    asserts REAL content equality, not just the blank-paragraph-count
    side check."""
    accepted = _expected_accept_text(docx, placement.edits, [])

    original_blanks = _blank_paragraph_count(docx.text)
    accepted_blanks = _blank_paragraph_count(accepted)
    if accepted_blanks != original_blanks:
        return (
            f"blank paragraph count changed: {original_blanks} -> {accepted_blanks} "
            "(a stray un-deleted paragraph remnant is the usual cause)"
        )

    text = clause.text
    start, end = clause.char_start, clause.char_end
    leading_ws = len(text) - len(text.lstrip())
    start += leading_ws
    end -= len(text) - len(text.rstrip())
    if start >= end:
        return "unverifiable: clause has no non-whitespace content"

    labels = _evidenced_labels_in_clause(clause)
    # Advance past the HEADING's own label specifically (the clause's
    # first paragraph, i.e. `clause.char_start` itself) for the slicing
    # boundary below -- the production code never maps that region to
    # any real XML char at all, so `canonical_to_xml.get(start)` would
    # otherwise always be `None` on a numbered fixture's heading. Ground
    # truth, not `selection._evidenced_label_len`, for the same reason as
    # `_evidenced_labels_in_clause` above.
    heading_label_len = clause.label_lens[0] if clause.label_lens else 0
    start += heading_label_len

    expected_text = _delabel_replacement_text(replacement_text, labels)

    xs = alignment.canonical_to_xml.get(start)
    last_xml = alignment.canonical_to_xml.get(end - 1)
    if xs is None or last_xml is None:
        return "unverifiable: clause's own outer characters don't map to single XML characters"
    xe = last_xml + 1
    pre, post = docx.text[:xs], docx.text[xe:]
    if not (accepted.startswith(pre) and accepted.endswith(post)):
        return "accepted text's untouched surroundings changed"
    middle = accepted[len(pre) : len(accepted) - len(post)] if post else accepted[len(pre) :]
    norm_middle = _normalize_for_align(middle)[0].strip()
    norm_expected = _normalize_for_align(expected_text)[0].strip()
    if norm_middle != norm_expected:
        return (
            f"accepted middle text != replacement_text:\n"
            f"  got:      {norm_middle!r}\n  expected: {norm_expected!r}"
        )
    return None


# ---------------------------------------------------------------------------
# The sweep: every edit class against every clause in fixtures A, B, C.
# ---------------------------------------------------------------------------


def _run_sweep(fixture_name: str, zip_bytes: bytes, canonical_text: str, clauses: list[FakeClause]):
    from collections import Counter

    per_class: dict[str, Counter] = {}
    crashes: list[str] = []
    wrong_content: list[str] = []

    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)

    for clause in clauses:
        for cls, new_text in _edit_classes(clause).items():
            cand = _cand(clause, new_text)
            placement = selection.place_candidates(docx, alignment, [cand])
            outcome: str
            if not placement.edits:
                outcome = "selection_appendix"
            else:
                try:
                    wr = write_docx(docx, placement.edits, placement.appendix)
                    verify_round_trip(docx, placement.edits, placement.appendix, wr)
                    outcome = "writer_appendix" if wr.appendix_redline_ids else "placed"
                    if outcome == "placed":
                        problem = _check_accepted_content_labeled(
                            docx, alignment, clause, placement, new_text
                        )
                        if problem is not None:
                            outcome = "wrong_content"
                            wrong_content.append(
                                f"{fixture_name} #{clause.ordinal} {cls}: {problem}"
                            )
                except VerificationFailedError:
                    outcome = "crash"
                except Exception:  # noqa: BLE001 -- any crash is reportable, never silent
                    outcome = "crash"
            per_class.setdefault(cls, Counter())[outcome] += 1
            if outcome == "crash":
                crashes.append(f"{fixture_name} #{clause.ordinal} {cls}")

    return per_class, crashes, wrong_content


def test_sweep_fixture_a_direct_numpr(fixture_a, capsys):
    zip_bytes, canonical_text, clauses = fixture_a
    per_class, crashes, wrong_content = _run_sweep("fixture_a", zip_bytes, canonical_text, clauses)
    with capsys.disabled():
        print("\n--- fixture A (direct numPr): placed/appendix/wrong per class ---")
        for cls, counts in sorted(per_class.items()):
            total = sum(counts.values())
            print(
                f"{cls:28s} placed={counts['placed']:2d} "
                f"sel_appx={counts['selection_appendix']:2d} "
                f"wr_appx={counts['writer_appendix']:2d} "
                f"wrong={counts['wrong_content']:2d} / {total}"
            )
        if wrong_content:
            print("--- wrong_content details ---")
            for line in wrong_content:
                print(line)
    assert crashes == []
    assert wrong_content == []
    for cls in ("number_swap", "sentence_append"):
        counts = per_class[cls]
        assert counts["placed"] == sum(counts.values()), f"{cls}: {counts}"


def test_sweep_fixture_b_style_inherited_numpr(fixture_b, capsys):
    zip_bytes, canonical_text, clauses = fixture_b
    per_class, crashes, wrong_content = _run_sweep("fixture_b", zip_bytes, canonical_text, clauses)
    with capsys.disabled():
        print("\n--- fixture B (style-inherited numPr): placed/appendix/wrong per class ---")
        for cls, counts in sorted(per_class.items()):
            total = sum(counts.values())
            print(
                f"{cls:28s} placed={counts['placed']:2d} "
                f"sel_appx={counts['selection_appendix']:2d} "
                f"wr_appx={counts['writer_appendix']:2d} "
                f"wrong={counts['wrong_content']:2d} / {total}"
            )
        if wrong_content:
            print("--- wrong_content details ---")
            for line in wrong_content:
                print(line)
    assert crashes == []
    assert wrong_content == []
    for cls in ("number_swap", "sentence_append"):
        counts = per_class[cls]
        assert counts["placed"] == sum(counts.values()), f"{cls}: {counts}"


def test_sweep_fixture_c_unmatched_label_regex(fixture_c, capsys):
    """Fixture C's third section uses labels ("Exhibit C. ...",
    "Appendix 3.1 ...") outside `selection._LABEL_RE`. Going to the
    appendix for that section is fine; a "placed" outcome must still be
    verified as real, correct content -- never a silent pass."""
    zip_bytes, canonical_text, clauses = fixture_c
    per_class, crashes, wrong_content = _run_sweep("fixture_c", zip_bytes, canonical_text, clauses)
    with capsys.disabled():
        print("\n--- fixture C (one unmatched-label section): placed/appendix/wrong per class ---")
        for cls, counts in sorted(per_class.items()):
            total = sum(counts.values())
            print(
                f"{cls:28s} placed={counts['placed']:2d} "
                f"sel_appx={counts['selection_appendix']:2d} "
                f"wr_appx={counts['writer_appendix']:2d} "
                f"wrong={counts['wrong_content']:2d} / {total}"
            )
        if wrong_content:
            print("--- wrong_content details ---")
            for line in wrong_content:
                print(line)
    assert crashes == []
    assert wrong_content == []
    # The first two (ordinary-labeled) sections must be fully unaffected by
    # the third section's odd labels -- still place cleanly.
    for cls in ("number_swap", "sentence_append"):
        counts = per_class[cls]
        assert counts["placed"] >= 2, f"{cls}: {counts}"


def test_label_regex_sanity_odd_labels_truly_unmatched():
    """Sanity check on fixture C's own premise: `selection._LABEL_RE` must
    NOT match "Exhibit C. ..." or "Appendix 3.1 ..." (otherwise fixture C
    would silently degrade into fixture A's ordinary case, testing
    nothing new)."""
    assert selection._LABEL_RE.match("Exhibit C. Service Levels 3") is None
    assert selection._LABEL_RE.match("Appendix 3.1 Uptime: ...") is None
    # And the ordinary digit labels DO match, as a control.
    assert selection._LABEL_RE.match("3. Service Levels 3") is not None
    assert selection._LABEL_RE.match("3.1. Uptime: ...") is not None


def test_fixture_a_heading_number_region_is_unmapped(fixture_a):
    """Sanity check on fixture A's own premise: each heading's own number
    region has no literal XML counterpart at all."""
    zip_bytes, canonical_text, clauses = fixture_a
    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)
    for clause in clauses:
        start = clause.char_start
        end = start + len(f"{clause.ordinal}. ")
        assert alignment.map_range(start, end) is None


def _new_paragraph_numid(document_xml: bytes, needle: str) -> str | None:
    """Finds the `<w:p>` whose own text contains `needle` and returns its
    `w:pPr/w:numPr/w:numId` value, or `None` if it has no `numPr` at
    all."""
    root = etree.fromstring(document_xml)
    for p in root.iter(_qn("p")):
        full = "".join(t.text or "" for t in p.findall(f".//{_qn('t')}"))
        if needle in full:
            num_pr = p.find(f"{_qn('pPr')}/{_qn('numPr')}")
            if num_pr is None:
                return None
            num_id = num_pr.find(_qn("numId"))
            return num_id.get(_qn("val")) if num_id is not None else None
    raise AssertionError(f"no paragraph contains {needle!r}")


@pytest.mark.parametrize("fixture_name", ["fixture_a", "fixture_b"])
def test_new_paragraph_gets_explicit_numid_zero_override(fixture_name, request):
    """The writer's `_clone_ppr_for_new_paragraph` is documented to
    UNCONDITIONALLY stamp a brand-new paragraph with an explicit
    `numId=0` override, specifically so it never silently inherits live
    auto-numbering from a neighbour -- regardless of whether that
    neighbour's OWN numbering came from a direct `w:numPr` (fixture A) or
    from a paragraph STYLE's `w:pPr/w:numPr` (fixture B, a materially
    different code path: the override has to beat an INHERITED number,
    not just a direct one). Inserts a brand-new, unnumbered clause right
    after clause 1's own end (same anchor shape as the e2e suite's own
    numbering mutation test) and asserts the new paragraph's own numId is
    the explicit "0" sentinel, on BOTH fixtures."""
    zip_bytes, canonical_text, clauses = request.getfixturevalue(fixture_name)
    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)
    clause1 = clauses[0]

    new_clause_text = "This is a brand new unnumbered clause inserted for the test."
    insert_cand = selection.RedlineCandidate(
        redline_id=uuid.uuid4(),
        label="New clause",
        status="accepted",
        is_insertion=True,
        proposed_text=new_clause_text,
        anchor_kind="adjacent_family",
        anchor_char_start=clause1.char_end,
        anchor_char_end=clause1.char_end,
    )
    placement = selection.place_candidates(docx, alignment, [insert_cand])
    assert placement.edits and not placement.appendix
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert insert_cand.redline_id in wr.placed_redline_ids

    num_id = _new_paragraph_numid(wr.document_xml, new_clause_text)
    assert num_id == "0", (
        f"{fixture_name}: new paragraph's own numId was {num_id!r}, not the explicit "
        "'0' no-numbering override -- it could silently inherit live auto-numbering "
        "from a neighbouring paragraph"
    )


# ---------------------------------------------------------------------------
# Rendered verification: export one PLACED edit in fixture A, materialize
# an "accept all" version, convert to PDF via LibreOffice, and confirm no
# doubled label and no unaffected-area renumbering.
# ---------------------------------------------------------------------------


def _soffice_available() -> bool:
    try:
        subprocess.run(["soffice", "--version"], capture_output=True, timeout=15, check=False)
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def _pdftotext_available() -> bool:
    try:
        subprocess.run(["pdftotext", "-v"], capture_output=True, timeout=15, check=False)
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def _convert_to_pdf_text(docx_bytes: bytes, tmp_path, name: str) -> str:
    docx_path = tmp_path / f"{name}.docx"
    docx_path.write_bytes(docx_bytes)
    proc = subprocess.run(
        ["soffice", "--headless", "--convert-to", "pdf", "--outdir", str(tmp_path), str(docx_path)],
        capture_output=True,
        timeout=90,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    pdf_path = tmp_path / f"{name}.pdf"
    assert pdf_path.exists()
    text_proc = subprocess.run(
        # "-layout" preserves each paragraph's own hanging-indent number at
        # the true start of its line (pdftotext's default mode can emit a
        # wrapped word of a hanging-indent paragraph BEFORE the paragraph's
        # own body text, which breaks the label-adjacency checks below).
        ["pdftotext", "-layout", str(pdf_path), "-"],
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert text_proc.returncode == 0, text_proc.stderr.decode(errors="replace")
    # Collapse pdftotext's own line-wrap whitespace (soft line breaks
    # inside a paragraph, which fall at different columns depending on
    # unrelated layout noise -- never meaningful structure here) down to
    # single spaces, so a substring check isn't at the mercy of exactly
    # where a sentence happened to wrap on the rendered page.
    return re.sub(r"\s+", " ", text_proc.stdout.decode(errors="replace"))


@pytest.mark.skipif(
    not (_soffice_available() and _pdftotext_available()),
    reason="soffice/pdftotext not available in this environment",
)
def test_rendered_pdf_no_doubled_label_and_unaffected_numbering_unchanged(fixture_a, tmp_path):
    """Appends a sentence to clause 1 (a `sentence_append`, which never
    adds or removes a paragraph) and confirms, in the RENDERED PDF text of
    the accept-all version:

    (a) clause 1's own heading number ("1.") is not doubled ("1. 1.");
    (b) clauses 2 and 3's numbers (and their sub-clauses') are completely
    unaffected -- `sentence_append` legitimately changes nothing about
    paragraph count, so unlike `paragraph_merge`/`paragraph_split`/
    `whole_delete`, there is no scenario where downstream renumbering
    would be correct Word behaviour here."""
    zip_bytes, canonical_text, clauses = fixture_a
    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)

    baseline_text = _convert_to_pdf_text(zip_bytes, tmp_path, "baseline")
    for expected in ("1.", "2.", "3.", "1.1.", "1.2.", "2.1.", "2.2.", "3.1.", "3.2."):
        assert baseline_text.count(expected) >= 1, f"baseline missing {expected!r}"

    clause1 = clauses[0]
    new_text = clause1.text.rstrip() + " Appended under auto-numbering.\n\n"
    cand = _cand(clause1, new_text, redline_id=uuid.uuid4())

    placement = selection.place_candidates(docx, alignment, [cand])
    assert placement.edits and not placement.appendix
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert cand.redline_id in wr.placed_redline_ids

    final_bytes = repackage(zip_bytes, docx.document_part_path, wr.document_xml)

    # Materialize an all-accepted version (per the task: via the same
    # mechanism `verify_round_trip` itself uses internally).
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

    accepted_pdf_text = _convert_to_pdf_text(accepted_bytes, tmp_path, "accepted")

    assert "Appended under auto-numbering" in accepted_pdf_text

    for expected in ("1.", "2.", "3.", "1.1.", "1.2.", "2.1.", "2.2.", "3.1.", "3.2."):
        baseline_count = baseline_text.count(expected)
        accepted_count = accepted_pdf_text.count(expected)
        assert accepted_count == baseline_count, (
            f"rendered occurrences of {expected!r} changed after a sentence_append edit "
            f"that never added/removed a paragraph: {baseline_count} -> {accepted_count} "
            "(expected unchanged -- no doubled label, no stray renumbering)"
        )

    # And nothing immediately resembling a doubled label ("1. 1.",
    # "1.2. 1.2.") shows up anywhere in the rendered text -- matches a
    # multi-level label (e.g. "1.2.") as a whole, not just a single
    # digit group, and requires a non-digit/non-"." boundary on both
    # sides so it can't match a run of three+ consecutive same-valued
    # labels as two separate overlapping "doubles".
    assert not re.search(r"(?<![\d.])(\d+(?:\.\d+)*\.)\s+\1(?![\d.])", accepted_pdf_text), (
        "a doubled numbered label was found in the rendered accept-all PDF text"
    )

    del final_bytes  # kept for clarity of what was produced; not otherwise asserted on


# ---------------------------------------------------------------------------
# Rendered-PDF checks for the remaining edit classes: `sentence_append`
# above can never produce a doubled label or shift a sibling's number (it
# never adds/removes a paragraph) -- it is a weak witness on its own for
# "numbering survives edits". The classes below DO add/remove paragraphs,
# which is exactly where a rendered label can legitimately shift (correct
# Word behaviour) or illegitimately shift/double (a bug) -- only the
# rendered PDF, never the label-stripping content checker above, can tell
# the two apart.
# ---------------------------------------------------------------------------


def _label_before(text: str, anchor_phrase: str, *, occurrence: str = "first") -> str | None:
    """Returns the numbered-label-shaped token (e.g. "1.2.") immediately
    preceding `anchor_phrase` in whitespace-collapsed rendered PDF text
    (as `_convert_to_pdf_text` returns it), or `None` if no such label
    sits directly before it (either genuinely unlabeled, or nothing
    precedes it at all)."""
    idx = text.find(anchor_phrase) if occurrence == "first" else text.rfind(anchor_phrase)
    if idx == -1:
        raise AssertionError(f"anchor phrase {anchor_phrase!r} not found in rendered text")
    m = re.search(r"(\d+(?:\.\d+)*\.)\s*$", text[:idx])
    return m.group(1) if m else None


def _render_accepted_pdf(
    zip_bytes: bytes,
    canonical_text: str,
    cand: selection.RedlineCandidate,
    tmp_path,
    name: str,
) -> str:
    """Runs the full `place_candidates -> write_docx -> verify_round_trip`
    pipeline for one candidate, materializes an accept-all version (via
    `docx_writer._accept_all`, the same mechanism `verify_round_trip`
    itself uses internally), and returns its rendered, whitespace
    -collapsed PDF text."""
    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)
    placement = selection.place_candidates(docx, alignment, [cand])
    assert placement.edits and not placement.appendix, (
        f"{name}: expected a placed edit, got appendix={placement.appendix}"
    )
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
    return _convert_to_pdf_text(accepted_bytes, tmp_path, name)


_RENDER_SKIP = pytest.mark.skipif(
    not (_soffice_available() and _pdftotext_available()),
    reason="soffice/pdftotext not available in this environment",
)


@_RENDER_SKIP
@pytest.mark.parametrize("fixture_name", ["fixture_a", "fixture_b"])
def test_rendered_pdf_full_rewrite_unlabeled_replacement_text(fixture_name, request, tmp_path):
    """`full_rewrite` keeps the heading's own label but replaces BOTH
    sub-clauses with one brand-new, UNLABELED paragraph -- the realistic
    shape for playbook-generated replacement language, which carries no
    numbering of its own. Both sub-numbered paragraphs disappear entirely
    (there is no surviving numbered sibling in this clause to mis-render),
    so the only things to check are: the heading's own number is
    unchanged, the new paragraph is genuinely unlabeled, and clauses 2/3
    (whose own paragraph counts never changed) are completely
    unaffected."""
    zip_bytes, canonical_text, clauses = request.getfixturevalue(fixture_name)
    clause1 = clauses[0]
    new_text = _edit_classes(clause1)["full_rewrite"]
    cand = _cand(clause1, new_text, redline_id=uuid.uuid4())
    text = _render_accepted_pdf(
        zip_bytes, canonical_text, cand, tmp_path, f"{fixture_name}_full_rewrite"
    )

    assert _label_before(text, "Service Levels 1") == "1."
    assert _label_before(text, "This clause has been completely rewritten") is None
    assert _label_before(text, "Service Levels 2") == "2."
    assert _label_before(text, "Service Levels 3") == "3."
    assert _label_before(text, "Uptime: The Service shall maintain", occurrence="first") == "2.1."
    assert _label_before(text, "Uptime: The Service shall maintain", occurrence="last") == "3.1."


@_RENDER_SKIP
@pytest.mark.parametrize("fixture_name", ["fixture_a", "fixture_b"])
def test_rendered_pdf_body_paragraph_full_replace_labeled_sibling_unaffected(
    fixture_name, request, tmp_path
):
    """The LABELED variant of `body_paragraph_full_replace` keeps its own
    paragraph's original label/numPr (going through `selection._place_gap`'s
    matched-label path, which edits the numbered paragraph in place rather
    than deleting it outright) -- the untouched sibling sub-clause's own
    number must be completely unaffected."""
    zip_bytes, canonical_text, clauses = request.getfixturevalue(fixture_name)
    clause1 = clauses[0]
    new_text = _edit_classes(clause1)["body_paragraph_full_replace_labeled"]
    cand = _cand(clause1, new_text, redline_id=uuid.uuid4())
    text = _render_accepted_pdf(
        zip_bytes, canonical_text, cand, tmp_path, f"{fixture_name}_full_replace_labeled"
    )

    assert _label_before(text, "Service Levels 1") == "1."
    assert _label_before(text, "This body paragraph was entirely replaced") == "1.1."
    assert _label_before(text, "Response Times: The Provider", occurrence="first") == "1.2."
    assert _label_before(text, "Service Levels 2") == "2."
    assert _label_before(text, "Service Levels 3") == "3."


@_RENDER_SKIP
@pytest.mark.parametrize("fixture_name", ["fixture_a", "fixture_b"])
def test_rendered_pdf_body_paragraph_full_replace_unlabeled_sibling_shifts(
    fixture_name, request, tmp_path
):
    """FIXED: replacing a numbered sub-clause with UNLABELED replacement
    text (the unlabeled variant of `body_paragraph_full_replace`) used to
    delete the ORIGINAL numbered paragraph outright and insert a
    brand-new `numId=0` paragraph in its place, which silently shifted
    the next (untouched) sub-clause's own rendered number down by one.
    `selection._place_gap`'s new Case B now edits the existing numbered
    paragraph's body text IN PLACE instead: the original "1.1." label is
    preserved on the new (itself unlabeled) replacement text, and the
    untouched sibling's own number is never disturbed."""
    zip_bytes, canonical_text, clauses = request.getfixturevalue(fixture_name)
    clause1 = clauses[0]
    new_text = _edit_classes(clause1)["body_paragraph_full_replace"]
    cand = _cand(clause1, new_text, redline_id=uuid.uuid4())
    text = _render_accepted_pdf(
        zip_bytes, canonical_text, cand, tmp_path, f"{fixture_name}_full_replace_unlabeled"
    )

    # FIXED: the edited paragraph now shows its OLD label ("1.1.") in
    # front of the new, unlabeled replacement text -- the deliberate
    # trade-off of Case B (preserve every surrounding clause's numbering
    # at the cost of the replaced paragraph still displaying its old
    # number even though the approved text doesn't mention one).
    assert (
        _label_before(text, "This body paragraph was entirely replaced with new language.")
        == "1.1."
    )
    # FIXED: this untouched sibling's own number is no longer disturbed.
    assert _label_before(text, "Response Times: The Provider", occurrence="first") == "1.2."
    assert _label_before(text, "Service Levels 2") == "2."
    assert _label_before(text, "Service Levels 3") == "3."


@_RENDER_SKIP
@pytest.mark.parametrize("fixture_name", ["fixture_a", "fixture_b"])
def test_rendered_pdf_paragraph_split_keeps_both_labels_correct(fixture_name, request, tmp_path):
    """`paragraph_split` keeps the FIRST half of the split sub-clause on
    its own original (still-numbered) paragraph and inserts the second
    half as a brand-new, unlabeled paragraph right after it -- unlike the
    unlabeled `body_paragraph_full_replace` case above, the original
    numbered paragraph is edited IN PLACE, never deleted, so the
    untouched next sub-clause must NOT shift."""
    zip_bytes, canonical_text, clauses = request.getfixturevalue(fixture_name)
    clause1 = clauses[0]
    new_text = _edit_classes(clause1)["paragraph_split"]
    cand = _cand(clause1, new_text, redline_id=uuid.uuid4())
    text = _render_accepted_pdf(
        zip_bytes, canonical_text, cand, tmp_path, f"{fixture_name}_paragraph_split"
    )

    assert _label_before(text, "Service Levels 1") == "1."
    assert _label_before(text, "Uptime: The Service shall maintain", occurrence="first") == "1.1."
    assert _label_before(text, "Planned maintenance windows are excluded") is None
    assert _label_before(text, "Response Times: The Provider", occurrence="first") == "1.2."
    assert _label_before(text, "Service Levels 2") == "2."
    assert _label_before(text, "Service Levels 3") == "3."


@_RENDER_SKIP
@pytest.mark.parametrize("fixture_name", ["fixture_a", "fixture_b"])
def test_rendered_pdf_whole_delete_removes_both_sub_labels_siblings_unaffected(
    fixture_name, request, tmp_path
):
    """`whole_delete` removes BOTH of clause 1's numbered sub-clauses
    entirely -- there is no surviving numbered sibling left in clause 1 to
    mis-render, so this only needs to confirm clauses 2 and 3 (and their
    own sub-clauses) are completely unaffected."""
    zip_bytes, canonical_text, clauses = request.getfixturevalue(fixture_name)
    clause1 = clauses[0]
    new_text = _edit_classes(clause1)["whole_delete"]
    cand = _cand(clause1, new_text, redline_id=uuid.uuid4())
    text = _render_accepted_pdf(
        zip_bytes, canonical_text, cand, tmp_path, f"{fixture_name}_whole_delete"
    )

    assert _label_before(text, "Service Levels 1") == "1."
    assert "Uptime" not in text.split("Service Levels 2")[0]
    assert _label_before(text, "Service Levels 2") == "2."
    assert _label_before(text, "Uptime: The Service shall maintain", occurrence="first") == "2.1."
    assert _label_before(text, "Service Levels 3") == "3."
    assert _label_before(text, "Uptime: The Service shall maintain", occurrence="last") == "3.1."


@_RENDER_SKIP
@pytest.mark.parametrize("fixture_name", ["fixture_a", "fixture_b"])
def test_rendered_pdf_new_clause_insertion_unnumbered_siblings_unaffected(
    fixture_name, request, tmp_path
):
    """Rendered-PDF counterpart of `test_new_paragraph_gets_explicit_numid_zero_override`:
    confirms the numId=0 override actually renders with no visible number
    at all (not just the right XML attribute), and that it doesn't disturb
    clause 1's own surviving sub-clause numbers or clauses 2/3."""
    zip_bytes, canonical_text, clauses = request.getfixturevalue(fixture_name)
    clause1 = clauses[0]
    new_clause_text = "This is a brand new unnumbered clause inserted for the test."
    cand = selection.RedlineCandidate(
        redline_id=uuid.uuid4(),
        label="New clause",
        status="accepted",
        is_insertion=True,
        proposed_text=new_clause_text,
        anchor_kind="adjacent_family",
        anchor_char_start=clause1.char_end,
        anchor_char_end=clause1.char_end,
    )
    text = _render_accepted_pdf(
        zip_bytes, canonical_text, cand, tmp_path, f"{fixture_name}_new_clause_insertion"
    )

    assert _label_before(text, "Service Levels 1") == "1."
    assert _label_before(text, "Uptime: The Service shall maintain", occurrence="first") == "1.1."
    assert _label_before(text, "Response Times: The Provider", occurrence="first") == "1.2."
    assert _label_before(text, new_clause_text) is None
    assert _label_before(text, "Service Levels 2") == "2."
    assert _label_before(text, "Service Levels 3") == "3."


@_RENDER_SKIP
def test_rendered_pdf_heading_full_rewrite_unlabeled_cascades_later_clause_numbers(tmp_path):
    """FIXED: a wholesale rewrite of clause 1 that replaces its own
    numbered HEADING paragraph (not just a sub-clause body paragraph)
    with completely unlabeled replacement text used to delete all three
    of clause 1's own numbered paragraphs outright and insert one
    brand-new `numId=0` paragraph in their place -- since the deleted
    heading was the FIRST live member of the shared ilvl-0 numbered
    list, every later top-level clause (and its own sub-clauses) shifted
    down by one.

    `selection._place_gap`'s new Case A now refuses this redline outright
    (the clause's own numbered heading paragraph is among the unmatched
    labeled deletes, with no clean correspondence to guess at) -- the
    whole redline goes to the appendix instead of being placed, so
    clause 1's own paragraphs (and clauses 2/3 and their own sub-numbers,
    which were never touched by this redline to begin with) are
    completely unchanged in the rendered PDF: no cascade."""
    zip_bytes, canonical_text, clauses = _build_fixture(
        style_inherited=False, odd_last_section=False
    )
    clause1 = clauses[0]
    new_text = (
        "This clause has been completely rewritten with an entirely new "
        "heading-less paragraph of replacement language for adversarial "
        "testing purposes.\n\n"
    )
    cand = _cand(clause1, new_text, redline_id=uuid.uuid4())

    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)
    placement = selection.place_candidates(docx, alignment, [cand])
    assert not placement.edits, "Case A should refuse to place this redline at all"
    assert len(placement.appendix) == 1
    assert placement.appendix[0].redline_id == cand.redline_id

    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert cand.redline_id not in wr.placed_redline_ids
    assert cand.redline_id in wr.appendix_redline_ids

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
    text = _convert_to_pdf_text(
        accepted_bytes, tmp_path, "heading_full_rewrite_unlabeled_appendixed"
    )

    # Nothing was placed -- clause 1's own original heading/sub-clauses
    # (and their numbers) are completely unchanged, and the rewritten
    # text never appears anywhere outside the appendix's own plain-text
    # listing of the proposed (not applied) replacement.
    assert _label_before(text, "Service Levels 1", occurrence="first") == "1."
    assert _label_before(text, "Uptime: The Service shall maintain", occurrence="first") == "1.1."
    assert _label_before(text, "Response Times: The Provider", occurrence="first") == "1.2."

    # Clauses 2 and 3 (and their own, never-edited sub-clauses) are
    # completely unaffected -- no cascade.
    assert _label_before(text, "Service Levels 2") == "2."
    assert _label_before(text, "Service Levels 3") == "3."
    # Clause 2's own sub-clauses, sliced to the region strictly between
    # "Service Levels 2" and "Service Levels 3" so the generic "first"/
    # "last" occurrence helper can't accidentally match clause 1's or
    # clause 3's own identical body text instead.
    clause2_region = text[text.index("Service Levels 2") : text.index("Service Levels 3")]
    assert _label_before(clause2_region, "Uptime: The Service shall maintain") == "2.1."
    assert _label_before(clause2_region, "Response Times: The Provider") == "2.2."
    assert _label_before(text, "Uptime: The Service shall maintain", occurrence="last") == "3.1."
    assert _label_before(text, "Response Times: The Provider", occurrence="last") == "3.2."


# ---------------------------------------------------------------------------
# Case C: unequal labeled-delete/unlabeled-insert counts, with a labeled
# sibling that genuinely survives untouched later in the same clause --
# ambiguous (no clean 1:1 correspondence to transfer a deleted number's
# identity to), so the whole redline must appendix rather than guess.
# ---------------------------------------------------------------------------


def _build_three_sub_fixture() -> tuple[bytes, str, FakeClause]:
    """One heading + THREE numbered sub-clauses (direct `w:numPr`, same
    technique as fixture A) -- `fixture_a`/`fixture_b`'s own clauses only
    ever carry two sub-clauses each, which isn't enough to exercise a
    surviving THIRD sibling for the Case C test below."""
    document = Document()
    numbering_root = document.part.numbering_part.element
    _add_multilevel_abstract_num(numbering_root)

    heading_label = "1. "
    sub_labels = ("1.1. ", "1.2. ", "1.3. ")
    heading_text = f"{heading_label}Service Levels 1"
    sub_texts = (
        f"{sub_labels[0]}Uptime: The Service shall maintain at least 99.9% availability.",
        f"{sub_labels[1]}Response Times: The Provider shall respond within one hour.",
        f"{sub_labels[2]}Support: The Provider shall provide support during business hours.",
    )

    p_heading = document.add_paragraph(heading_text)._p
    _strip_label(p_heading, len(heading_label))
    _apply_direct_numpr(p_heading, 0)

    sub_ps = [document.add_paragraph(t)._p for t in sub_texts]
    for p, label in zip(sub_ps, sub_labels, strict=True):
        _strip_label(p, len(label))
        _apply_direct_numpr(p, 1)

    clause_text = heading_text + "\n\n" + "\n\n".join(sub_texts) + "\n\n"
    label_lens = (
        len(heading_label),
        len(sub_labels[0]),
        len(sub_labels[1]),
        len(sub_labels[2]),
        0,  # trailing "" from the final "\n\n"
    )
    clause = FakeClause(
        ordinal=1,
        title="Service Levels 1",
        heading_text=heading_text,
        text=clause_text,
        char_start=0,
        char_end=len(clause_text),
        label_lens=label_lens,
    )

    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue(), clause_text, clause


def test_case_c_unequal_counts_with_surviving_sibling_appendixes(tmp_path):
    """Deletes TWO of clause 1's three numbered sub-clauses (1.1. and
    1.2., both labeled) and inserts only ONE unlabeled replacement
    paragraph -- an unequal 2:1 correspondence -- while the THIRD
    numbered sub-clause (1.3.) survives completely untouched right after
    the gap. There is no clean way to decide which (if either) deleted
    number's identity the new paragraph should inherit, and leaving it
    ambiguous risks exactly the kind of silent misnumbering this whole
    fix exists to prevent -- `selection._place_gap`'s Case C refuses the
    whole redline (appendix) instead of guessing."""
    zip_bytes, canonical_text, clause = _build_three_sub_fixture()
    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)

    new_text = (
        clause.heading_text
        + "\n\n"
        + "One unlabeled paragraph replacing two sub-clauses."
        + "\n\n"
        + "1.3. Support: The Provider shall provide support during business hours."
        + "\n\n"
    )
    cand = _cand(clause, new_text, redline_id=uuid.uuid4())

    # Sanity check on this test's own premise: the paragraph diff really
    # does produce two unmatched labeled deletes, one unlabeled insert,
    # and the third sub-clause surviving as an unchanged "paired" op --
    # not some other shape that would be testing nothing new.
    ops = selection.diff_paragraphs(clause.text, new_text)
    kinds = [(op.kind, op.old_para_index, op.new_para_index) for op in ops]
    assert kinds == [
        ("paired", 0, 0),
        ("delete_paragraph", 1, None),
        ("delete_paragraph", 2, None),
        ("insert_paragraph", None, 1),
        ("paired", 3, 2),
    ], kinds

    placement = selection.place_candidates(docx, alignment, [cand])
    assert not placement.edits, "Case C should refuse an ambiguous unequal-count correspondence"
    assert len(placement.appendix) == 1
    assert placement.appendix[0].redline_id == cand.redline_id

    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert cand.redline_id in wr.appendix_redline_ids
    assert cand.redline_id not in wr.placed_redline_ids

    # Not corrupted, not crashed -- the original document (and its own
    # numbering) is completely unchanged.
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
    if _soffice_available() and _pdftotext_available():
        text = _convert_to_pdf_text(accepted_bytes, tmp_path, "case_c_surviving_sibling")
        assert _label_before(text, "Service Levels 1") == "1."
        assert (
            _label_before(text, "Uptime: The Service shall maintain", occurrence="first") == "1.1."
        )
        assert _label_before(text, "Response Times: The Provider", occurrence="first") == "1.2."
        assert (
            _label_before(
                text,
                "Support: The Provider shall provide support during business hours",
                occurrence="first",
            )
            == "1.3."
        )


def test_case_c_survivor_between_two_unmatched_deletes_appendixes():
    """A trickier Case C shape: "1.1." and "1.3." are BOTH deleted with no
    matching-label insert of their own, while "1.2." (sitting physically
    BETWEEN them in the original numbered list) is matched by an
    IDENTICAL leading label and kept in place via `_place_gap`'s own
    same-label matching loop (never reaching the labeled/unlabeled
    Case A-C logic itself). "1.2." is still at genuine risk: once "1.1."
    (the list's own FIRST live member) is deleted, "1.2." would become
    the new first live member and silently render as "1.1." instead of
    its own stored "1.2." -- even though "1.3." (the LATER of the two
    unmatched deletes) is the one Case C's own ambiguity is nominally
    "about". The survivor check must compare against the FIRST unmatched
    labeled delete's own position (here, "1.1." at index 1), not the
    last ("1.3." at index 3), or it would miss this."""
    zip_bytes, canonical_text, clause = _build_three_sub_fixture()
    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)

    new_text = (
        clause.heading_text
        + "\n\n"
        + "1.2. Completely unrelated replacement language with no shared vocabulary "
        "whatsoever for testing purposes only zzz qqq xyz."
        + "\n\n"
        + "A brand new unrelated paragraph with no number at all for sub one replacement."
        + "\n\n"
    )
    cand = _cand(clause, new_text, redline_id=uuid.uuid4())

    # Sanity check on this test's own premise: "1.1." and "1.3." both end
    # up as unmatched plain deletes, "1.2." is resolved via the
    # SAME-LABEL matching loop (never even reaching `ops` as its own
    # "delete_paragraph"/"insert_paragraph" entry -- it disappears from
    # `diff_paragraphs`'s own output into a single "delete_paragraph" at
    # index 2 that `_place_gap`'s matching loop, not Case A-C, resolves).
    ops = selection.diff_paragraphs(clause.text, new_text)
    kinds = [(op.kind, op.old_para_index, op.new_para_index) for op in ops]
    assert kinds == [
        ("paired", 0, 0),
        ("delete_paragraph", 1, None),
        ("delete_paragraph", 2, None),
        ("delete_paragraph", 3, None),
        ("insert_paragraph", None, 1),
        ("insert_paragraph", None, 2),
    ], kinds

    placement = selection.place_candidates(docx, alignment, [cand])
    assert not placement.edits, (
        "Case C should refuse -- '1.2.' genuinely survives this redline's own "
        "deletions and is at risk of misrendering as '1.1.'"
    )
    assert len(placement.appendix) == 1
    assert placement.appendix[0].redline_id == cand.redline_id

    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert cand.redline_id in wr.appendix_redline_ids


# ---------------------------------------------------------------------------
# Case A, extended: the clause's own numbered heading is among the
# unmatched labeled deletes even when NOT every delete in the gap is
# itself labeled (an un-numbered body paragraph alongside it), and even
# when the heading is deleted ALONE in its own gap (no insert there at
# all) while its own body survives elsewhere as a directly-paired
# paragraph.
# ---------------------------------------------------------------------------


def _build_heading_plus_plain_body_fixture() -> tuple[bytes, str, FakeClause]:
    """One numbered HEADING paragraph plus one ORDINARY, never-numbered
    body paragraph (no `w:numPr` on it at all) -- a common contract
    shape (a numbered heading introducing plain prose) that
    `fixture_a`/`fixture_b`/`_build_three_sub_fixture` don't exercise:
    every one of THEIR own body paragraphs is itself numbered too."""
    document = Document()
    numbering_root = document.part.numbering_part.element
    _add_multilevel_abstract_num(numbering_root)

    heading_label = "1. "
    heading_text = f"{heading_label}Introduction"
    body_text = (
        "This Agreement governs the relationship between the parties and shall "
        "remain confidential at all times."
    )

    p_heading = document.add_paragraph(heading_text)._p
    _strip_label(p_heading, len(heading_label))
    _apply_direct_numpr(p_heading, 0)
    document.add_paragraph(body_text)  # deliberately NO numPr at all

    clause_text = heading_text + "\n\n" + body_text + "\n\n"
    clause = FakeClause(
        ordinal=1,
        title="Introduction",
        heading_text=heading_text,
        text=clause_text,
        char_start=0,
        char_end=len(clause_text),
        label_lens=(len(heading_label), 0, 0),
    )

    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue(), clause_text, clause


def test_case_a_labeled_heading_plus_unlabeled_body_dissimilar_appendixes():
    """The labeled/unlabeled Case A-C logic must NOT require every delete
    in the gap to itself be labeled: here only the HEADING carries a
    label at all (the body never did, even before this redline) and
    BOTH are deleted and replaced by one, wholly dissimilar, unlabeled
    paragraph. The heading's own number is still at risk the exact same
    way -- `all_groups_labeled`-style purity gating would wrongly skip
    Case A here (the body's own "group" isn't labeled), so this must be
    judged on the HEADING's own group alone."""
    zip_bytes, canonical_text, clause = _build_heading_plus_plain_body_fixture()
    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)

    new_text = (
        "This clause has been entirely rewritten with completely different "
        "content zzz qqq xyz uniqueness markers for adversarial testing.\n\n"
    )
    cand = _cand(clause, new_text, redline_id=uuid.uuid4())

    ops = selection.diff_paragraphs(clause.text, new_text)
    kinds = [(op.kind, op.old_para_index, op.new_para_index) for op in ops]
    assert kinds == [
        ("delete_paragraph", 0, None),
        ("delete_paragraph", 1, None),
        ("insert_paragraph", None, 0),
    ], kinds

    placement = selection.place_candidates(docx, alignment, [cand])
    assert not placement.edits
    assert len(placement.appendix) == 1
    assert placement.appendix[0].redline_id == cand.redline_id

    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert cand.redline_id in wr.appendix_redline_ids


def test_case_a_heading_deleted_alone_while_similar_body_pairs_appendixes():
    """Same clause shape as above, but the BODY is similar enough to the
    new replacement text to pair DIRECTLY (via `diff_paragraphs`'s own
    paragraph alignment) -- so the heading ends up deleted entirely
    ALONE, in its OWN gap with no insert at all sitting next to it. Case
    A must still catch this (checked unconditionally on every labeled
    delete, not just when an insert is also present in that same gap):
    the heading's own number still vanishes from the live list while the
    clause conceptually still exists (its own body survives, edited in
    place) -- the exact shape Case D's "pure deletion, nothing survives"
    exception does NOT cover, since the clause as a whole is NOT wholly
    deleted here."""
    zip_bytes, canonical_text, clause = _build_heading_plus_plain_body_fixture()
    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)

    new_text = (
        "This Agreement governs the relationship between the parties and shall "
        "remain strictly confidential at all times, updated.\n\n"
    )
    cand = _cand(clause, new_text, redline_id=uuid.uuid4())

    ops = selection.diff_paragraphs(clause.text, new_text)
    kinds = [(op.kind, op.old_para_index, op.new_para_index) for op in ops]
    assert kinds == [
        ("delete_paragraph", 0, None),
        ("paired", 1, 0),
    ], kinds

    placement = selection.place_candidates(docx, alignment, [cand])
    assert not placement.edits
    assert len(placement.appendix) == 1
    assert placement.appendix[0].redline_id == cand.redline_id

    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert cand.redline_id in wr.appendix_redline_ids


# ---------------------------------------------------------------------------
# Case B, extended: an unlabeled replacement paragraph that happens to
# start with an ordinary English word `_LABEL_RE`'s own permissive
# single-letter roman-numeral branch would misread as a label fragment
# ("Customer" starts with "C", one of i/v/x/l/c/d/m) -- `_insert_looks_
# labeled`'s own stricter `_INSERT_LABEL_RE` must NOT be fooled by this,
# or Case B would silently never engage on exactly this kind of
# everyday replacement text.
# ---------------------------------------------------------------------------


@_RENDER_SKIP
@pytest.mark.parametrize("fixture_name", ["fixture_a", "fixture_b"])
def test_case_b_unlabeled_insert_starting_with_ordinary_word_still_engages(
    fixture_name, request, tmp_path
):
    """Asserts the RENDERED numbering, not just "placed, not appendixed"
    -- the old, buggy delete-and-anchor path ALSO places this redline
    (it was never appendix-only bug, only a mis-numbering one), so a
    test that stops at `placement.edits and not placement.appendix`
    would pass on the backup code too and catch nothing. Only the
    rendered label actually tells Case B's in-place edit (label kept on
    "1.1.") apart from the old behaviour (sibling silently shifts to
    "1.1.")."""
    zip_bytes, canonical_text, clauses = request.getfixturevalue(fixture_name)
    clause1 = clauses[0]

    paras = clause1.text.split("\n\n")
    new_paras = list(paras)
    new_paras[1] = (
        "Customer shall receive an entirely new, unrelated paragraph of replacement language here."
    )
    new_text = "\n\n".join(new_paras)
    cand = _cand(clause1, new_text, redline_id=uuid.uuid4())

    ops = selection.diff_paragraphs(clause1.text, new_text)
    kinds = [(op.kind, op.old_para_index, op.new_para_index) for op in ops]
    assert kinds == [
        ("paired", 0, 0),
        ("delete_paragraph", 1, None),
        ("insert_paragraph", None, 1),
        ("paired", 2, 2),
    ], kinds

    text = _render_accepted_pdf(
        zip_bytes, canonical_text, cand, tmp_path, f"{fixture_name}_case_b_ordinary_word"
    )

    assert _label_before(text, "Customer shall receive") == "1.1."
    assert _label_before(text, "Response Times: The Provider", occurrence="first") == "1.2."
    assert _label_before(text, "Service Levels 2") == "2."
    assert _label_before(text, "Service Levels 3") == "3."


# ---------------------------------------------------------------------------
# Case C, widened: an insert exists in the gap but its OWN label is a
# "near miss" against the deleted paragraph's real label (e.g. "1.1" vs
# the real "1.1.") -- `_insert_looks_labeled` correctly classifies it as
# labeled on its own narrower contract, so it's excluded from the
# unlabeled-insert pool and Case B never pairs it -- but it is just as
# dangerous as no label at all, since it still silently reproduces the
# bug if left to Case D.
# ---------------------------------------------------------------------------


@_RENDER_SKIP
@pytest.mark.parametrize("fixture_name", ["fixture_a", "fixture_b"])
def test_near_miss_insert_label_still_appendixes(fixture_name, request, tmp_path):
    """The insert's own text starts with "1.1" (no trailing period) --
    `_insert_looks_labeled` correctly says this IS a label-shaped token
    (via `_INSERT_LABEL_RE`'s `\\d+[.)]`-free bare-digit-group branch),
    so it is never counted as "unlabeled" and Case B's exact-count
    pairing never engages. Without the widened Case C check, this would
    fall straight through to the old, unsafe Case D path -- refusing
    (appendix) is the only safe outcome, since there's no clean 1:1
    correspondence between the near-miss label and the deleted "1.1."'s
    own identity to transfer."""
    zip_bytes, canonical_text, clauses = request.getfixturevalue(fixture_name)
    clause1 = clauses[0]
    paras = clause1.text.split("\n\n")
    new_paras = list(paras)
    new_paras[1] = "1.1 Uptime rewritten body text with a near-matching but not identical label."
    new_text = "\n\n".join(new_paras)
    cand = _cand(clause1, new_text, redline_id=uuid.uuid4())

    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)
    placement = selection.place_candidates(docx, alignment, [cand])
    assert not placement.edits, "the near-miss label must still appendix, not place"
    assert len(placement.appendix) == 1
    assert placement.appendix[0].redline_id == cand.redline_id

    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert cand.redline_id in wr.appendix_redline_ids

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
    text = _convert_to_pdf_text(accepted_bytes, tmp_path, f"{fixture_name}_near_miss_label")

    # Nothing placed -- clause 1's own original numbering (and the
    # untouched "1.2." sibling in particular) is completely unchanged.
    assert _label_before(text, "Service Levels 1") == "1."
    assert _label_before(text, "Uptime: The Service shall maintain", occurrence="first") == "1.1."
    assert _label_before(text, "Response Times: The Provider", occurrence="first") == "1.2."
    assert _label_before(text, "Service Levels 2") == "2."
    assert _label_before(text, "Service Levels 3") == "3."


# ---------------------------------------------------------------------------
# Case A, narrowed: a clause consisting of EXACTLY one paragraph (it IS
# the heading, with no sub-clauses of its own to protect) swapped 1:1
# for DISSIMILAR unlabeled replacement text -- the routine
# `toggle_fallback`/`jump_to_rung` fallback-switch shape. With no
# surviving sibling at risk at all, this must PLACE (via Case B's own
# in-place-edit mechanism), not appendix.
# ---------------------------------------------------------------------------


def _build_single_paragraph_then_multi_fixture() -> tuple[bytes, str, list[FakeClause]]:
    """Section 1 is a single-paragraph numbered clause (just its own
    heading, no sub-clauses at all) sharing the SAME numbered list as
    section 2 (heading + two numbered sub-clauses) -- lets a test
    confirm that editing section 1's own single paragraph never
    disturbs section 2's own numbers, which live in the same shared
    ilvl-0/ilvl-1 sequence."""
    document = Document()
    numbering_root = document.part.numbering_part.element
    _add_multilevel_abstract_num(numbering_root)

    heading1_label = "1. "
    heading1_text = (
        f"{heading1_label}Non-Disparagement. Neither party shall make disparaging "
        "statements about the other."
    )
    p1 = document.add_paragraph(heading1_text)._p
    _strip_label(p1, len(heading1_label))
    _apply_direct_numpr(p1, 0)
    clause1_text = heading1_text + "\n\n"
    clause1 = FakeClause(
        ordinal=1,
        title="Non-Disparagement",
        heading_text=heading1_text,
        text=clause1_text,
        char_start=0,
        char_end=len(clause1_text),
        label_lens=(len(heading1_label), 0),
    )

    heading2_text, sub1_text, sub2_text, h_len, s1_len, s2_len = _section_texts(2, False)
    p2 = document.add_paragraph(heading2_text)._p
    p2_sub1 = document.add_paragraph(sub1_text)._p
    p2_sub2 = document.add_paragraph(sub2_text)._p
    for p, label_len, ilvl in ((p2, h_len, 0), (p2_sub1, s1_len, 1), (p2_sub2, s2_len, 1)):
        _strip_label(p, label_len)
        _apply_direct_numpr(p, ilvl)
    clause2_text = heading2_text + "\n\n" + sub1_text + "\n\n" + sub2_text + "\n\n"
    start2 = len(clause1_text)
    clause2 = FakeClause(
        ordinal=2,
        title="Service Levels 2",
        heading_text=heading2_text,
        text=clause2_text,
        char_start=start2,
        char_end=start2 + len(clause2_text),
        label_lens=(h_len, s1_len, s2_len, 0),
    )

    buf = io.BytesIO()
    document.save(buf)
    canonical_text = clause1_text + clause2_text
    return buf.getvalue(), canonical_text, [clause1, clause2]


@_RENDER_SKIP
def test_single_paragraph_clause_dissimilar_unlabeled_swap_places(tmp_path):
    zip_bytes, canonical_text, clauses = _build_single_paragraph_then_multi_fixture()
    clause1 = clauses[0]
    new_text = (
        "This clause has been entirely rewritten with completely different content "
        "zzz qqq xyz uniqueness markers for adversarial testing purposes only.\n\n"
    )
    cand = _cand(clause1, new_text, redline_id=uuid.uuid4())

    ops = selection.diff_paragraphs(clause1.text, new_text)
    kinds = [(op.kind, op.old_para_index, op.new_para_index) for op in ops]
    assert kinds == [("delete_paragraph", 0, None), ("insert_paragraph", None, 0)], kinds

    text = _render_accepted_pdf(
        zip_bytes, canonical_text, cand, tmp_path, "single_para_dissimilar_swap"
    )

    assert _label_before(text, "This clause has been entirely rewritten") == "1."
    assert _label_before(text, "Service Levels 2") == "2."
    assert _label_before(text, "Uptime: The Service shall maintain", occurrence="first") == "2.1."
    assert _label_before(text, "Response Times: The Provider", occurrence="first") == "2.2."


# ---------------------------------------------------------------------------
# `_place_paired_paragraph`, extended: SIMILAR old/new text (paired by
# `diff_paragraphs`'s own token-similarity matching, never reaching
# `_place_gap` at all) where the new side carries NO label of its own --
# the common `toggle_fallback`/`jump_to_rung` shape of a small wording
# tweak with the leading number simply dropped. The old behaviour
# refused this identically to a genuinely-different label; the fix
# restores the old label onto the new text instead.
# ---------------------------------------------------------------------------


@_RENDER_SKIP
def test_single_paragraph_clause_similar_unlabeled_swap_places(tmp_path):
    """Same fixture as the dissimilar-swap test above, but the
    replacement text is SIMILAR enough to the original to be paired
    DIRECTLY by `diff_paragraphs` -- this exercises `_place_paired_
    paragraph`'s own label-restoration path, never `_place_gap`'s Case
    B at all."""
    zip_bytes, canonical_text, clauses = _build_single_paragraph_then_multi_fixture()
    clause1 = clauses[0]
    new_text = (
        "Neither party shall disparage the other party in any public or private communication.\n\n"
    )
    cand = _cand(clause1, new_text, redline_id=uuid.uuid4())

    ops = selection.diff_paragraphs(clause1.text, new_text)
    kinds = [(op.kind, op.old_para_index, op.new_para_index) for op in ops]
    assert kinds == [("paired", 0, 0)], kinds

    text = _render_accepted_pdf(
        zip_bytes, canonical_text, cand, tmp_path, "single_para_similar_swap"
    )

    assert _label_before(text, "Neither party shall disparage") == "1."
    assert _label_before(text, "Service Levels 2") == "2."
    assert _label_before(text, "Uptime: The Service shall maintain", occurrence="first") == "2.1."
    assert _label_before(text, "Response Times: The Provider", occurrence="first") == "2.2."


@_RENDER_SKIP
@pytest.mark.parametrize("fixture_name", ["fixture_a", "fixture_b"])
def test_paired_subclause_similar_text_label_dropped_places(fixture_name, request, tmp_path):
    """A sub-clause's own wording is tweaked slightly (similar enough to
    pair directly) and the new text simply never mentions its own
    leading number -- `_place_paired_paragraph` must restore the old
    "1.1." label onto the new wording rather than refuse."""
    zip_bytes, canonical_text, clauses = request.getfixturevalue(fixture_name)
    clause1 = clauses[0]
    paras = clause1.text.split("\n\n")
    new_paras = list(paras)
    new_paras[1] = (
        "Uptime: The Service shall maintain at least 99.9% availability measured "
        "monthly. Planned maintenance windows are excluded from this calculation, "
        "updated for clarity."
    )
    new_text = "\n\n".join(new_paras)
    cand = _cand(clause1, new_text, redline_id=uuid.uuid4())

    ops = selection.diff_paragraphs(clause1.text, new_text)
    kinds = [(op.kind, op.old_para_index, op.new_para_index) for op in ops]
    assert kinds == [("paired", 0, 0), ("paired", 1, 1), ("paired", 2, 2)], kinds

    text = _render_accepted_pdf(
        zip_bytes, canonical_text, cand, tmp_path, f"{fixture_name}_paired_subclause_label_dropped"
    )

    assert _label_before(text, "Uptime: The Service shall maintain") == "1.1."
    assert _label_before(text, "Response Times: The Provider", occurrence="first") == "1.2."
    assert _label_before(text, "Service Levels 2") == "2."
    assert _label_before(text, "Service Levels 3") == "3."


@_RENDER_SKIP
@pytest.mark.parametrize("fixture_name", ["fixture_a", "fixture_b"])
def test_paired_heading_similar_text_label_dropped_places(fixture_name, request, tmp_path):
    """The clause's own HEADING paragraph (not a sub-clause) keeps its
    title's own wording (similar enough to pair directly) but drops its
    leading number, alongside a small additional wording tweak in that
    SAME paragraph -- `_place_paired_paragraph` must restore the "1."
    label rather than refuse, exactly as for a sub-clause."""
    zip_bytes, canonical_text, clauses = request.getfixturevalue(fixture_name)
    clause1 = clauses[0]
    paras = clause1.text.split("\n\n")
    new_paras = list(paras)
    new_paras[0] = "Service Levels 1, as amended and restated for clarity"
    new_text = "\n\n".join(new_paras)
    cand = _cand(clause1, new_text, redline_id=uuid.uuid4())

    ops = selection.diff_paragraphs(clause1.text, new_text)
    kinds = [(op.kind, op.old_para_index, op.new_para_index) for op in ops]
    assert kinds == [("paired", 0, 0), ("paired", 1, 1), ("paired", 2, 2)], kinds

    text = _render_accepted_pdf(
        zip_bytes, canonical_text, cand, tmp_path, f"{fixture_name}_paired_heading_label_dropped"
    )

    assert _label_before(text, "Service Levels 1, as amended") == "1."
    assert _label_before(text, "Uptime: The Service shall maintain", occurrence="first") == "1.1."
    assert _label_before(text, "Response Times: The Provider", occurrence="first") == "1.2."
    assert _label_before(text, "Service Levels 2") == "2."
    assert _label_before(text, "Service Levels 3") == "3."


@_RENDER_SKIP
@pytest.mark.parametrize("fixture_name", ["fixture_a", "fixture_b"])
def test_whole_clause_all_labels_dropped_one_paragraph_edited_places(
    fixture_name, request, tmp_path
):
    """The realistic `toggle_fallback`/`jump_to_rung` fallback-switch
    shape: EVERY paragraph in the clause (heading and both sub-clauses)
    drops its own leading number in the new text, and only ONE of the
    three paragraphs (1.2) actually changes its wording ("Severity" ->
    "Priority"). The heading and 1.1 pair with IDENTICAL text and must
    produce no tracked change at all; 1.2 pairs with different text and
    must restore its "1.2." label via `_place_paired_paragraph`'s
    label-restore path (not `_place_gap`'s Case B, since nothing here is
    a delete+insert -- `diff_paragraphs` pairs all three directly)."""
    zip_bytes, canonical_text, clauses = request.getfixturevalue(fixture_name)
    clause1 = clauses[0]
    paras = clause1.text.split("\n\n")
    assert len(paras) == 4 and paras[3] == ""
    new_paras = [
        "Service Levels 1",
        (
            "Uptime: The Service shall maintain at least 99.9% availability measured "
            "monthly. Planned maintenance windows are excluded from this calculation."
        ),
        (
            "Response Times: The Provider shall respond to Priority 1 incidents within "
            "one hour of notification. All other incidents shall be addressed within "
            "one business day."
        ),
        "",
    ]
    new_text = "\n\n".join(new_paras)
    cand = _cand(clause1, new_text, redline_id=uuid.uuid4())

    ops = selection.diff_paragraphs(clause1.text, new_text)
    kinds = [(op.kind, op.old_para_index, op.new_para_index) for op in ops]
    assert kinds == [("paired", 0, 0), ("paired", 1, 1), ("paired", 2, 2)], kinds

    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)
    placement = selection.place_candidates(docx, alignment, [cand])
    assert placement.edits and not placement.appendix, (
        f"{fixture_name}: expected a placed edit, got appendix={placement.appendix}"
    )
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert cand.redline_id in wr.placed_redline_ids

    # Every <w:ins>/<w:del> in the exported document must hold real
    # text -- none is a bare marker with no content (a construction bug
    # in the label-restore path could emit a zero-width <w:ins> for the
    # unchanged heading/1.1 paragraphs it never actually touches).
    # Deleted runs are always retagged `<w:delText>`, never `<w:t>`
    # (`docx_writer.py` retags every deleted run's text element) -- both
    # must be checked for real content, not just `<w:t>`.
    root = etree.fromstring(wr.document_xml)
    for tag in ("ins", "del"):
        for el in root.iter(f"{_W}{tag}"):
            if el.getparent() is not None and el.getparent().tag == f"{_W}rPr":
                continue  # a paragraph mark's own rPr, not a text-run change
            run_text = "".join(t.text or "" for t in el.iter(f"{_W}t", f"{_W}delText"))
            assert run_text, f"empty <w:{tag}> with no text content: {etree.tostring(el)!r}"

    # Only the 1.2 paragraph (wording actually changed) should carry any
    # tracked change at all -- the heading and 1.1 paired with identical
    # text and must be untouched.
    ins_del_texts = [
        "".join(t.text or "" for t in el.iter(f"{_W}t", f"{_W}delText"))
        for el in root.iter()
        if el.tag in (f"{_W}ins", f"{_W}del")
        and not (el.getparent() is not None and el.getparent().tag == f"{_W}rPr")
    ]
    joined = " ".join(ins_del_texts)
    assert "Severity" in joined or "Priority" in joined
    assert "Service Levels 1" not in joined
    assert "99.9%" not in joined or "Planned maintenance" not in joined

    text = _render_accepted_pdf(
        zip_bytes, canonical_text, cand, tmp_path, f"{fixture_name}_all_labels_dropped_one_edited"
    )
    clause1_text = text[: text.index("Service Levels 2")]
    clause2_text = text[text.index("Service Levels 2") : text.index("Service Levels 3")]
    clause3_text = text[text.index("Service Levels 3") :]

    assert _label_before(text, "Service Levels 1") == "1."
    assert _label_before(text, "Uptime: The Service shall maintain", occurrence="first") == "1.1."
    assert _label_before(text, "Response Times: The Provider", occurrence="first") == "1.2."
    assert "Priority 1 incidents" in clause1_text
    assert "Severity 1" not in clause1_text
    assert _label_before(text, "Service Levels 2") == "2."
    assert _label_before(text, "Service Levels 3") == "3."
    # Clauses 2 and 3 -- never touched by this redline -- keep their own
    # correct numbers AND their original, unedited "Severity 1" wording.
    assert "Severity 1" in clause2_text
    assert "Severity 1" in clause3_text
    assert _label_before(clause2_text, "Uptime: The Service shall maintain") == "2.1."
    assert _label_before(clause2_text, "Response Times: The Provider") == "2.2."
    assert _label_before(clause3_text, "Uptime: The Service shall maintain") == "3.1."
    assert _label_before(clause3_text, "Response Times: The Provider") == "3.2."


@pytest.mark.parametrize("fixture_name", ["fixture_a", "fixture_b"])
def test_whole_clause_all_labels_dropped_no_wording_change_appendixes(fixture_name, request):
    """Companion to the test above: every label in the clause is dropped
    (heading + both sub-clauses), but UNLIKE that test, no paragraph's
    wording actually changes at all. `_place_paired_paragraph`'s label-
    restore path produces nothing but zero-width bookkeeping ops for
    every paragraph -- after `_place_ordinary_redline` filters those
    out (so the writer never sees a content-free `<w:ins>`/`<w:del>`),
    there is nothing left to place at all, so the whole redline must go
    to the appendix rather than being reported as placed with zero real
    hunks."""
    zip_bytes, canonical_text, clauses = request.getfixturevalue(fixture_name)
    clause1 = clauses[0]
    paras = clause1.text.split("\n\n")
    assert len(paras) == 4 and paras[3] == ""

    def _strip_label(p: str) -> str:
        m = selection._LABEL_RE.match(p)
        return p[m.end() :] if m is not None and m.end() > 0 else p

    new_paras = [_strip_label(paras[0]), _strip_label(paras[1]), _strip_label(paras[2]), ""]
    new_text = "\n\n".join(new_paras)
    cand = _cand(clause1, new_text, redline_id=uuid.uuid4())

    ops = selection.diff_paragraphs(clause1.text, new_text)
    kinds = [(op.kind, op.old_para_index, op.new_para_index) for op in ops]
    assert kinds == [("paired", 0, 0), ("paired", 1, 1), ("paired", 2, 2)], kinds

    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)
    placement = selection.place_candidates(docx, alignment, [cand])
    assert placement.appendix and not placement.edits, (
        f"{fixture_name}: expected appendix (nothing real to place), "
        f"got edits={placement.edits}, appendix={placement.appendix}"
    )
