"""DOCX writer + verify for native Word export (module 2 of the export
pipeline; module 1 is `docx_reader.py`, modules 3-4 build the selection/gate
and service/route layer on top of this).

Takes a `DocxDocument` (module 1's read of the original package) plus a set
of already non-overlap-checked `RedlineEdit`s (hunks expressed as
`DocxDocument.chars` index ranges) and produces a new `document.xml` with
real Word tracked-changes markup (`w:ins`/`w:del`), repackaged into the
original zip. `verify_round_trip` independently re-derives both the
reject-all and accept-all text of the produced XML and compares them against
ground truth before the caller is allowed to return the file.

No database, no network, no storage imports.
"""

from __future__ import annotations

import copy
import io
import re
import uuid
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime

from lxml import etree

from app.services.export.docx_reader import (
    DocxDocument,
    UnsupportedDocxError,
    XmlChar,
    read_docx,
)

# ---------------------------------------------------------------------------
# Namespaces
# ---------------------------------------------------------------------------

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_XML_NS = "http://www.w3.org/XML/1998/namespace"

_W = f"{{{_W_NS}}}"
_XML = f"{{{_XML_NS}}}"

AUTHOR = "Precedent Review"

# Mirrors docx_reader's own classification of run children, so run-splitting
# agrees exactly with how the reader counted `offset_in_run` slots.
_HIDDEN_RUN_CHILD_TAGS = {
    f"{_W}instrText",
    f"{_W}delInstrText",
    f"{_W}softHyphen",
    f"{_W}lastRenderedPageBreak",
    f"{_W}rPr",
    f"{_W}commentReference",
    f"{_W}proofErr",
    f"{_W}bookmarkStart",
    f"{_W}bookmarkEnd",
    f"{_W}commentRangeStart",
    f"{_W}commentRangeEnd",
    f"{_W}permStart",
    f"{_W}permEnd",
}
_TEXT_TAGS = (f"{_W}t", f"{_W}delText")
_ATOMIC_WIDTH_ONE_DEFAULT = 1  # tab/br/cr/noBreakHyphen/placeholder/unknown


class VerificationFailedError(Exception):
    """Raised by `verify_round_trip` when the produced XML does not
    round-trip to the expected reject-all/accept-all text exactly."""


# ---------------------------------------------------------------------------
# Public data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Hunk:
    xml_start: int
    xml_end: int
    deleted_text: str
    inserted_text: str


@dataclass(frozen=True)
class RedlineEdit:
    redline_id: uuid.UUID
    label: str
    hunks: list[Hunk]
    # Deviation from the plan handed down to this module: added so a redline
    # this module itself refuses to the appendix (defense in depth) still
    # has real text to render there instead of vanishing. Falls back to the
    # joined `inserted_text` of its hunks when left blank.
    proposed_text: str = ""


@dataclass(frozen=True)
class AppendixItem:
    redline_id: uuid.UUID
    label: str
    proposed_text: str


@dataclass(frozen=True)
class WriteResult:
    document_xml: bytes
    placed_redline_ids: list[uuid.UUID]
    appendix_redline_ids: list[uuid.UUID]


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------

_BREAK_RE = re.compile(r"\n+")


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _effective_proposed_text(edit: RedlineEdit) -> str:
    if edit.proposed_text:
        return edit.proposed_text
    return "".join(h.inserted_text for h in edit.hunks)


class _IdCounter:
    __slots__ = ("_next",)

    def __init__(self, start: int) -> None:
        self._next = start

    def next(self) -> int:
        value = self._next
        self._next += 1
        return value


def _max_existing_id(root: etree._Element) -> int:
    max_id = 0
    id_attr = f"{_W}id"
    for el in root.iter():
        val = el.get(id_attr)
        if val is None:
            continue
        try:
            n = int(val)
        except ValueError:
            continue
        if n > max_id:
            max_id = n
    return max_id


def _paragraph_bounds(chars: list[XmlChar], n_paragraphs: int) -> list[tuple[int, int]]:
    """Content-only [start, end) span for each paragraph, excluding the
    synthetic separator before/after it."""
    bounds: list[tuple[int, int]] = []
    para_start = 0
    for i, c in enumerate(chars):
        if c.run_index is None and c.char == "\n":
            bounds.append((para_start, i))
            para_start = i + 1
    bounds.append((para_start, len(chars)))
    if len(bounds) != n_paragraphs:
        raise AssertionError(
            f"paragraph bounds count {len(bounds)} != paragraph count {n_paragraphs}"
        )
    return bounds


def _touched_paragraphs(bounds: list[tuple[int, int]], xml_start: int, xml_end: int) -> list[int]:
    if xml_start == xml_end:
        for p, (s, e) in enumerate(bounds):
            if s <= xml_start <= e:
                return [p]
        return []
    touched = []
    for p, (s, e) in enumerate(bounds):
        if s < xml_end and e > xml_start:
            touched.append(p)
    return touched


def _is_whole_paragraph_span(
    bounds: list[tuple[int, int]], xml_start: int, xml_end: int, touched: list[int]
) -> bool:
    if not touched:
        return False
    first, last = touched[0], touched[-1]
    return xml_start == bounds[first][0] and xml_end == bounds[last][1]


def _mark_delete_range(touched: list[int], has_insertion: bool) -> tuple[int, int]:
    """Half-open [first, last_exclusive) range of paragraph indices whose
    own paragraph mark (pilcrow) gets stamped deleted for a whole-paragraph
    span. A pure delete marks every covered paragraph; a replace keeps the
    final (surviving) paragraph's own mark so the inserted content has a
    paragraph to live in."""
    first, last = touched[0], touched[-1]
    if has_insertion:
        return (first, last)
    return (first, last + 1)


# ---------------------------------------------------------------------------
# Run-splitting primitives
# ---------------------------------------------------------------------------


def _child_width(tag: str, text: str | None) -> int:
    if tag in _TEXT_TAGS:
        return len(text or "")
    if tag in _HIDDEN_RUN_CHILD_TAGS or tag == f"{_W}fldChar":
        return 0
    return _ATOMIC_WIDTH_ONE_DEFAULT


def _run_width(r_element: etree._Element) -> int:
    total = 0
    for child in r_element:
        if not isinstance(child.tag, str):
            continue
        total += _child_width(child.tag, child.text)
    return total


def _split_run_at(r_element: etree._Element, split_offset: int) -> etree._Element | None:
    """Splits `r_element` in place: content for offsets [0, split_offset)
    stays; content for [split_offset, width) moves to a NEW sibling run
    (its own cloned `w:rPr`) inserted immediately after `r_element`.
    Returns the new run, or None if split_offset >= the run's width (there
    is nothing to move)."""
    children = [c for c in r_element if isinstance(c.tag, str)]
    cumulative = 0
    move_from_index: int | None = None
    split_text_child: etree._Element | None = None
    split_text_local_offset = 0

    for idx, child in enumerate(children):
        tag = child.tag
        width = _child_width(tag, child.text)
        if cumulative + width <= split_offset:
            cumulative += width
            continue
        if cumulative == split_offset:
            move_from_index = idx
        elif tag in _TEXT_TAGS:
            move_from_index = idx
            split_text_child = child
            split_text_local_offset = split_offset - cumulative
        else:
            raise ValueError("split offset falls inside an atomic (unsplittable) run child")
        break
    else:
        return None  # split_offset == total width: nothing to move

    new_run = etree.Element(f"{_W}r")
    rpr = r_element.find(f"{_W}rPr")
    if rpr is not None:
        new_run.append(copy.deepcopy(rpr))

    if split_text_child is not None:
        before_text = split_text_child.text or ""
        after_text = before_text[split_text_local_offset:]
        split_text_child.text = before_text[:split_text_local_offset]
        split_text_child.set(f"{_XML}space", "preserve")
        new_text_child = etree.Element(split_text_child.tag)
        new_text_child.set(f"{_XML}space", "preserve")
        new_text_child.text = after_text
        new_run.append(new_text_child)
        rest_start = move_from_index + 1  # type: ignore[operator]
    else:
        rest_start = move_from_index  # type: ignore[assignment]

    for child in children[rest_start:]:
        new_run.append(child)  # lxml reparents (moves) the element

    r_element.addnext(new_run)
    return new_run


def _extract_run_range_as_deletion(
    r_element: etree._Element,
    local_start: int,
    local_end: int,
    del_id: int,
    now: str,
) -> etree._Element | None:
    """Splits `r_element` so that exactly [local_start, local_end) becomes
    its own run wrapped in a fresh `<w:del>`, converting its `w:t`
    children to `w:delText`. `r_element` keeps [0, local_start) as the
    'before' piece, unchanged identity. Returns the new `<w:del>` element
    (or None if the range was empty)."""
    _split_run_at(r_element, local_end)  # leaves [local_end, width) as a tail sibling
    middle = _split_run_at(r_element, local_start)
    if middle is None:
        return None
    for t in middle.findall(f"{_W}t"):
        t.tag = f"{_W}delText"
        t.set(f"{_XML}space", "preserve")
    del_el = etree.Element(f"{_W}del")
    del_el.set(f"{_W}id", str(del_id))
    del_el.set(f"{_W}author", AUTHOR)
    del_el.set(f"{_W}date", now)
    middle.addprevious(del_el)
    del_el.append(middle)
    return del_el


def _insert_run_adjacent(
    *,
    before: etree._Element | None = None,
    after: etree._Element | None = None,
    text: str,
    rpr_source: etree._Element | None,
    ins_id: int,
    now: str,
) -> etree._Element:
    """Builds a fresh `<w:ins><w:r>...<w:t>text</w:t></w:r></w:ins>` and
    inserts it immediately before `before` or immediately after `after`
    (exactly one of the two must be given)."""
    new_r = etree.Element(f"{_W}r")
    if rpr_source is not None:
        new_r.append(copy.deepcopy(rpr_source))
    t_el = etree.Element(f"{_W}t")
    t_el.set(f"{_XML}space", "preserve")
    t_el.text = text
    new_r.append(t_el)

    ins_el = etree.Element(f"{_W}ins")
    ins_el.set(f"{_W}id", str(ins_id))
    ins_el.set(f"{_W}author", AUTHOR)
    ins_el.set(f"{_W}date", now)
    ins_el.append(new_r)

    if after is not None:
        after.addnext(ins_el)
    elif before is not None:
        before.addprevious(ins_el)
    else:
        raise ValueError("either before or after must be given")
    return ins_el


def _stamp_paragraph_mark(p_element: etree._Element, tag: str, mark_id: int, now: str) -> None:
    """Stamps p_element's own mark (pilcrow) as `<w:ins/>` or `<w:del/>`
    inside `<w:pPr>/<w:rPr>`, creating pPr/rPr if absent. Schema order:
    pPr first in p; the ins/del mark first inside rPr."""
    ppr = p_element.find(f"{_W}pPr")
    if ppr is None:
        ppr = etree.Element(f"{_W}pPr")
        p_element.insert(0, ppr)
    rpr = ppr.find(f"{_W}rPr")
    if rpr is None:
        rpr = etree.Element(f"{_W}rPr")
        # Schema order inside pPr: rPr comes before sectPr/pPrChange, not
        # after -- appending unconditionally would produce invalid XML on
        # a section-break paragraph or one already carrying a pPrChange.
        insert_at = len(ppr)
        for i, child in enumerate(ppr):
            if child.tag in (f"{_W}sectPr", f"{_W}pPrChange"):
                insert_at = i
                break
        ppr.insert(insert_at, rpr)
    mark = etree.Element(tag)
    mark.set(f"{_W}id", str(mark_id))
    mark.set(f"{_W}author", AUTHOR)
    mark.set(f"{_W}date", now)
    rpr.insert(0, mark)


# Schema order (CT_PPrBase) of the children that may legitimately precede
# `w:numPr` inside `w:pPr`. Used only to find where to insert a fresh
# `w:numPr` when none existed to replace in place.
_PPR_CHILDREN_BEFORE_NUMPR = (
    f"{_W}pStyle",
    f"{_W}keepNext",
    f"{_W}keepLines",
    f"{_W}pageBreakBefore",
    f"{_W}framePr",
    f"{_W}widowControl",
)


def _set_no_numbering(ppr: etree._Element) -> None:
    """Explicitly overrides `ppr`'s numbering to "no numbering"
    (`<w:numPr><w:numId w:val="0"/></w:numPr>`), replacing any existing
    `w:numPr` in place (preserving its schema position) rather than just
    removing it. An ABSENT `w:numPr` still falls through to the
    paragraph's own `w:pStyle`-referenced numbering if that style itself
    carries numbering in `styles.xml` -- only an explicit `numId=0`
    always means no numbering regardless of style. `numId="0"` is the
    standard OOXML sentinel Word itself writes when a user removes
    numbering from a paragraph via the UI, rather than leaving `w:numPr`
    absent."""
    numpr = etree.Element(f"{_W}numPr")
    numid = etree.SubElement(numpr, f"{_W}numId")
    numid.set(f"{_W}val", "0")

    existing = ppr.find(f"{_W}numPr")
    if existing is not None:
        existing.addprevious(numpr)
        ppr.remove(existing)
        return

    insert_at = 0
    for child in ppr:
        if child.tag in _PPR_CHILDREN_BEFORE_NUMPR:
            insert_at += 1
        else:
            break
    ppr.insert(insert_at, numpr)


def _clone_ppr_for_new_paragraph(anchor_ppr: etree._Element | None) -> etree._Element:
    """Clones `anchor_ppr` for a brand-new paragraph, UNCONDITIONALLY
    overriding its numbering to "no numbering" (`numId=0`) -- never
    silently inheriting auto-numbering from either a direct `w:numPr` or
    a `w:pStyle`-referenced numbered style. A newly inserted paragraph
    picking up the next clause's live auto-number (e.g. by cloning its
    numbered heading's `pPr`) would start rendering as that number and
    silently renumber every clause after it; the only way to avoid both
    that and plain double-numbering (when the inserted text already
    carries its own literal number) is to always make the override
    explicit, regardless of what the inserted text looks like."""
    if anchor_ppr is None:
        new_ppr = etree.Element(f"{_W}pPr")
        _set_no_numbering(new_ppr)
        return new_ppr
    new_ppr = copy.deepcopy(anchor_ppr)
    for tag in (f"{_W}sectPr", f"{_W}pPrChange"):
        el = new_ppr.find(tag)
        if el is not None:
            new_ppr.remove(el)
    # An explicit numId=0 override, not a bare removal: removing w:numPr
    # alone isn't enough to stop numbering, because Word can ALSO number
    # a paragraph via its paragraph STYLE (w:pStyle referencing a style
    # in styles.xml that itself carries numbering) -- an absent w:numPr
    # still falls through to that style-inherited numbering, while an
    # explicit numId=0 always wins regardless of style.
    _set_no_numbering(new_ppr)
    # Strip any ins/del/moveFrom/moveTo on the cloned mark -- a new
    # paragraph's mark is set fresh by the caller.
    rpr = new_ppr.find(f"{_W}rPr")
    if rpr is not None:
        for tag in (f"{_W}ins", f"{_W}del", f"{_W}moveFrom", f"{_W}moveTo", f"{_W}rPrChange"):
            el = rpr.find(tag)
            if el is not None:
                rpr.remove(el)
    return new_ppr


def _new_paragraph_with_text(
    anchor_ppr: etree._Element | None,
    anchor_rpr: etree._Element | None,
    text: str,
    *,
    id_counter: _IdCounter,
    now: str,
) -> etree._Element:
    new_ppr = _clone_ppr_for_new_paragraph(anchor_ppr)
    p = etree.Element(f"{_W}p")
    p.append(new_ppr)
    _stamp_paragraph_mark(p, f"{_W}ins", id_counter.next(), now)

    ins_el = etree.Element(f"{_W}ins")
    ins_el.set(f"{_W}id", str(id_counter.next()))
    ins_el.set(f"{_W}author", AUTHOR)
    ins_el.set(f"{_W}date", now)
    r = etree.Element(f"{_W}r")
    if anchor_rpr is not None:
        r.append(copy.deepcopy(anchor_rpr))
    t = etree.Element(f"{_W}t")
    t.set(f"{_XML}space", "preserve")
    t.text = text
    r.append(t)
    ins_el.append(r)
    p.append(ins_el)
    return p


# ---------------------------------------------------------------------------
# Run-segment grouping for a deletion span
# ---------------------------------------------------------------------------


def _run_segments(chars: list[XmlChar], start: int, end: int) -> list[tuple[int, int, int, int]]:
    """Groups chars[start:end] into contiguous (paragraph_index, run_index,
    local_start, local_end) segments, skipping synthetic separators."""
    segments: list[tuple[int, int, int, int]] = []
    cur_p: int | None = None
    cur_r: int | None = None
    seg_start = 0
    prev_offset = 0
    for i in range(start, end):
        c = chars[i]
        if c.run_index is None:
            if cur_r is not None:
                segments.append((cur_p, cur_r, seg_start, prev_offset + 1))  # type: ignore[arg-type]
                cur_p = cur_r = None
            continue
        if cur_r is None or c.run_index != cur_r or c.paragraph_index != cur_p:
            if cur_r is not None:
                segments.append((cur_p, cur_r, seg_start, prev_offset + 1))  # type: ignore[arg-type]
            cur_p, cur_r = c.paragraph_index, c.run_index
            seg_start = c.offset_in_run
        prev_offset = c.offset_in_run
    if cur_r is not None:
        segments.append((cur_p, cur_r, seg_start, prev_offset + 1))  # type: ignore[arg-type]
    return segments


# ---------------------------------------------------------------------------
# Insertion-anchor resolution (pure insertions, Hunk.xml_start == xml_end)
# ---------------------------------------------------------------------------


@dataclass
class _InsertAnchor:
    kind: str  # "run" | "empty_paragraph"
    paragraph_index: int
    run_element: etree._Element | None = None
    local_offset: int = 0
    anchor_before: bool = False  # True: new content goes before run_element
    is_para_start: bool = False
    is_para_end: bool = False


def _resolve_insert_anchor(
    work: DocxDocument, bounds: list[tuple[int, int]], offset: int
) -> _InsertAnchor | None:
    chars = work.chars
    n = len(chars)
    left = chars[offset - 1] if offset > 0 else None
    right = chars[offset] if offset < n else None

    left_is_sep = left is not None and left.run_index is None and left.char == "\n"
    right_is_sep = right is not None and right.run_index is None and right.char == "\n"
    is_para_start = offset == 0 or left_is_sep
    is_para_end = offset == n or right_is_sep

    def _editable(c: XmlChar | None) -> bool:
        return c is not None and c.editable

    # Prefer a real, editable run on whichever side is adjacent and usable.
    if right is not None and right.run_index is not None and _editable(right):
        paragraph_index = right.paragraph_index
        run_element = work.paragraphs[paragraph_index].runs[right.run_index].element
        return _InsertAnchor(
            kind="run",
            paragraph_index=paragraph_index,
            run_element=run_element,
            local_offset=right.offset_in_run,
            anchor_before=True,
            is_para_start=is_para_start,
            is_para_end=is_para_end,
        )
    if left is not None and left.run_index is not None and _editable(left):
        paragraph_index = left.paragraph_index
        run_element = work.paragraphs[paragraph_index].runs[left.run_index].element
        return _InsertAnchor(
            kind="run",
            paragraph_index=paragraph_index,
            run_element=run_element,
            local_offset=left.offset_in_run + 1,
            anchor_before=False,
            is_para_start=is_para_start,
            is_para_end=is_para_end,
        )
    # No usable run on either side -- an empty paragraph (no runs at all),
    # or doc-edge against only non-editable content. A neighbouring
    # separator's own `paragraph_index` names the paragraph AFTER it, not
    # necessarily the (possibly empty) paragraph this offset actually
    # sits inside -- e.g. between two separators that bracket a
    # zero-length middle paragraph, `right`'s separator points past it
    # entirely. Look the real owning paragraph up via `bounds` instead.
    touched = _touched_paragraphs(bounds, offset, offset)
    if not touched:
        return None
    paragraph_index = touched[0]
    if work.paragraphs[paragraph_index].runs:
        return None  # has runs, but none editable/adjacent -- refuse
    return _InsertAnchor(
        kind="empty_paragraph",
        paragraph_index=paragraph_index,
        is_para_start=True,
        is_para_end=True,
    )


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


@dataclass
class _HunkPlan:
    hunk: Hunk
    touched: list[int]
    whole: bool
    anchor: _InsertAnchor | None = None  # for pure insertions only


def _validate_hunk(
    work: DocxDocument, bounds: list[tuple[int, int]], hunk: Hunk
) -> _HunkPlan | None:
    n = len(work.chars)
    if not (0 <= hunk.xml_start <= hunk.xml_end <= n):
        return None

    if hunk.xml_start == hunk.xml_end:
        # Pure insertion.
        anchor = _resolve_insert_anchor(work, bounds, hunk.xml_start)
        if anchor is None:
            return None
        if hunk.deleted_text:
            return None
        if "\n" in hunk.inserted_text:
            if not (anchor.is_para_start or anchor.is_para_end):
                return None
        return _HunkPlan(hunk=hunk, touched=[anchor.paragraph_index], whole=False, anchor=anchor)

    # Deletion / replace.
    joined = "".join(c.char for c in work.chars[hunk.xml_start : hunk.xml_end])
    if joined != hunk.deleted_text:
        return None

    touched = _touched_paragraphs(bounds, hunk.xml_start, hunk.xml_end)
    if not touched:
        return None
    whole = _is_whole_paragraph_span(bounds, hunk.xml_start, hunk.xml_end, touched)

    for c in work.chars[hunk.xml_start : hunk.xml_end]:
        if c.run_index is None:
            if not (c.char == "\n" and whole):
                return None  # unmapped placeholder, or a stray separator
            continue
        if not c.editable:
            return None

    # Table consistency: touched paragraphs must be uniformly in- or
    # out-of-table (never a mix), and a whole-paragraph delete must never
    # delete a table cell's last remaining paragraph mark.
    in_table_flags = {work.paragraphs[p].in_table_cell for p in touched}
    if len(in_table_flags) > 1:
        return None
    if whole:
        mark_first, mark_last_exclusive = _mark_delete_range(touched, bool(hunk.inserted_text))
        for p in range(mark_first, mark_last_exclusive):
            if work.paragraphs[p].is_last_paragraph_in_cell:
                return None

    if "\n" in hunk.inserted_text:
        # A paragraph-break insert is only valid exactly at a paragraph
        # boundary: either the hunk's own end coincides with the end of
        # its last touched paragraph (the new break starts right after
        # the surviving inline text), or its start coincides with the
        # start of its first touched paragraph (the new break ends right
        # before the surviving inline text). This does NOT require
        # `whole` -- a partial replace that happens to end (or start)
        # exactly at a paragraph edge is a legitimate end-anchored (or
        # start-anchored) break insert even though it doesn't consume
        # every paragraph it touches wholesale.
        first, last = touched[0], touched[-1]
        end_anchored = hunk.xml_end == bounds[last][1]
        start_anchored = hunk.xml_start == bounds[first][0]
        if not (end_anchored or start_anchored):
            return None

    return _HunkPlan(hunk=hunk, touched=touched, whole=whole, anchor=None)


def _validate_redline(
    work: DocxDocument, bounds: list[tuple[int, int]], edit: RedlineEdit
) -> list[_HunkPlan] | None:
    if not edit.hunks:
        return None
    plans: list[_HunkPlan] = []
    sorted_hunks = sorted(edit.hunks, key=lambda h: h.xml_start)
    prev_end = -1
    for h in sorted_hunks:
        if h.xml_start < prev_end:
            return None  # internal overlap
        prev_end = max(prev_end, h.xml_end if h.xml_end > h.xml_start else h.xml_start)
        plan = _validate_hunk(work, bounds, h)
        if plan is None:
            return None
        plans.append(plan)
    return plans


# ---------------------------------------------------------------------------
# Applying hunks
# ---------------------------------------------------------------------------


def _apply_delete_or_replace(
    work: DocxDocument,
    bounds: list[tuple[int, int]],
    plan: _HunkPlan,
    id_counter: _IdCounter,
    now: str,
) -> None:
    hunk = plan.hunk
    touched = plan.touched

    segments = _run_segments(work.chars, hunk.xml_start, hunk.xml_end)
    # The inserted text should inherit the formatting of whichever deleted
    # run contributed the MOST characters to the span -- not blindly the
    # paragraph's first run, which can be a completely differently-styled
    # run-in lead-in (e.g. a bold "Term." before the clause body) when the
    # actual replacement text sits later in the same paragraph.
    dominant_rpr: etree._Element | None = None
    if segments:
        best = max(segments, key=lambda s: s[3] - s[2])
        dominant_rpr = work.paragraphs[best[0]].runs[best[1]].rpr_element

    last_del_el: etree._Element | None = None
    for p_idx, r_idx, local_start, local_end in segments:
        r_element = work.paragraphs[p_idx].runs[r_idx].element
        del_el = _extract_run_range_as_deletion(
            r_element, local_start, local_end, id_counter.next(), now
        )
        if del_el is not None:
            last_del_el = del_el

    if plan.whole:
        mark_first, mark_last_exclusive = _mark_delete_range(touched, bool(hunk.inserted_text))
        for p in range(mark_first, mark_last_exclusive):
            _stamp_paragraph_mark(work.paragraphs[p].element, f"{_W}del", id_counter.next(), now)

    if not hunk.inserted_text:
        return

    first, last = touched[0], touched[-1]
    # `dominant_rpr` can legitimately be None (the dominant deleted run
    # simply has no rPr of its own) -- only fall back to the paragraph's
    # first run when there was no dominant run to find at all.
    anchor_rpr = dominant_rpr
    if not segments and work.paragraphs[touched[0]].runs:
        anchor_rpr = work.paragraphs[touched[0]].runs[0].rpr_element

    if "\n" not in hunk.inserted_text:
        if plan.whole:
            # Surviving paragraph is `last`; insert at the very start of
            # its (now emptied) content.
            target_p = work.paragraphs[last].element
            ppr = target_p.find(f"{_W}pPr")
            insert_index = list(target_p).index(ppr) + 1 if ppr is not None else 0
            new_r = etree.Element(f"{_W}r")
            if anchor_rpr is not None:
                new_r.append(copy.deepcopy(anchor_rpr))
            t_el = etree.Element(f"{_W}t")
            t_el.set(f"{_XML}space", "preserve")
            t_el.text = hunk.inserted_text
            new_r.append(t_el)
            ins_el = etree.Element(f"{_W}ins")
            ins_el.set(f"{_W}id", str(id_counter.next()))
            ins_el.set(f"{_W}author", AUTHOR)
            ins_el.set(f"{_W}date", now)
            ins_el.append(new_r)
            target_p.insert(insert_index, ins_el)
        else:
            if last_del_el is None:
                raise AssertionError("replace hunk produced no deletion to anchor insertion to")
            _insert_run_adjacent(
                after=last_del_el,
                text=hunk.inserted_text,
                rpr_source=anchor_rpr,
                ins_id=id_counter.next(),
                now=now,
            )
        return

    # Multi-paragraph insert as part of a replace: end-anchored or
    # start-anchored (validated already).
    chunks = _BREAK_RE.split(hunk.inserted_text)
    end_anchored = hunk.xml_end == bounds[last][1]
    if end_anchored:
        anchor_para_idx = last
        inline_text = chunks[0]
        new_paragraph_texts = chunks[1:]
        inline_mode = "end"
    else:
        anchor_para_idx = first
        inline_text = chunks[-1]
        new_paragraph_texts = chunks[:-1]
        inline_mode = "start"

    anchor_p_element = work.paragraphs[anchor_para_idx].element
    anchor_ppr = anchor_p_element.find(f"{_W}pPr")
    anchor_rpr_for_runs = dominant_rpr
    if not segments and work.paragraphs[anchor_para_idx].runs:
        anchor_rpr_for_runs = work.paragraphs[anchor_para_idx].runs[0].rpr_element

    if inline_text:
        if inline_mode == "end":
            if last_del_el is not None:
                _insert_run_adjacent(
                    after=last_del_el,
                    text=inline_text,
                    rpr_source=anchor_rpr_for_runs,
                    ins_id=id_counter.next(),
                    now=now,
                )
            else:
                ppr = anchor_ppr
                insert_index = list(anchor_p_element).index(ppr) + 1 if ppr is not None else 0
                new_r = etree.Element(f"{_W}r")
                if anchor_rpr_for_runs is not None:
                    new_r.append(copy.deepcopy(anchor_rpr_for_runs))
                t_el = etree.Element(f"{_W}t")
                t_el.set(f"{_XML}space", "preserve")
                t_el.text = inline_text
                new_r.append(t_el)
                ins_el = etree.Element(f"{_W}ins")
                ins_el.set(f"{_W}id", str(id_counter.next()))
                ins_el.set(f"{_W}author", AUTHOR)
                ins_el.set(f"{_W}date", now)
                ins_el.append(new_r)
                anchor_p_element.insert(insert_index, ins_el)
        else:
            ppr = anchor_ppr
            insert_index = list(anchor_p_element).index(ppr) + 1 if ppr is not None else 0
            new_r = etree.Element(f"{_W}r")
            if anchor_rpr_for_runs is not None:
                new_r.append(copy.deepcopy(anchor_rpr_for_runs))
            t_el = etree.Element(f"{_W}t")
            t_el.set(f"{_XML}space", "preserve")
            t_el.text = inline_text
            new_r.append(t_el)
            ins_el = etree.Element(f"{_W}ins")
            ins_el.set(f"{_W}id", str(id_counter.next()))
            ins_el.set(f"{_W}author", AUTHOR)
            ins_el.set(f"{_W}date", now)
            ins_el.append(new_r)
            anchor_p_element.insert(insert_index, ins_el)

    if inline_mode == "end":
        prev_element = anchor_p_element
        for text in new_paragraph_texts:
            new_p = _new_paragraph_with_text(
                anchor_ppr, anchor_rpr_for_runs, text, id_counter=id_counter, now=now
            )
            prev_element.addnext(new_p)
            prev_element = new_p
    else:
        for text in new_paragraph_texts:
            new_p = _new_paragraph_with_text(
                anchor_ppr, anchor_rpr_for_runs, text, id_counter=id_counter, now=now
            )
            anchor_p_element.addprevious(new_p)


def _place_text_run(
    text: str,
    *,
    after: etree._Element | None,
    before: etree._Element | None,
    rpr_source: etree._Element | None,
    id_counter: _IdCounter,
    now: str,
) -> etree._Element:
    return _insert_run_adjacent(
        after=after,
        before=before,
        text=text,
        rpr_source=rpr_source,
        ins_id=id_counter.next(),
        now=now,
    )


def _apply_pure_insertion(
    work: DocxDocument,
    plan: _HunkPlan,
    id_counter: _IdCounter,
    now: str,
) -> etree._Element:
    """Applies a single pure-insertion Hunk (its `inserted_text` may
    already be the concatenation of several redlines that anchored at the
    exact same point, merged by `write_docx` before this is called --
    see the comment there for why that merge happens instead of chaining
    repeated `addnext` calls). Returns the last top-level element created
    (a `<w:ins>` or `<w:p>`)."""
    hunk = plan.hunk
    anchor = plan.anchor
    assert anchor is not None

    if anchor.kind == "run":
        assert anchor.run_element is not None
        rpr_source = anchor.run_element.find(f"{_W}rPr")
    elif work.paragraphs[anchor.paragraph_index].runs:
        rpr_source = work.paragraphs[anchor.paragraph_index].runs[0].rpr_element
    else:
        rpr_source = None

    # A brand-new paragraph (for a paragraph-break insert) should NOT
    # necessarily match the exact anchor run's formatting -- at a
    # paragraph START, that's the paragraph's FIRST run, which in a
    # run-in clause can be a differently-styled lead-in (e.g. a bold
    # "Term."). Use whichever run in the anchor paragraph contributes the
    # most characters instead, same fix as the replace-hunk formatting.
    paragraph_runs = work.paragraphs[anchor.paragraph_index].runs
    new_paragraph_rpr_source = (
        max(paragraph_runs, key=lambda r: len(r.text)).rpr_element if paragraph_runs else None
    )

    def _place_in_empty_paragraph(text: str) -> etree._Element:
        p_element = work.paragraphs[anchor.paragraph_index].element
        ppr = p_element.find(f"{_W}pPr")
        insert_index = list(p_element).index(ppr) + 1 if ppr is not None else 0
        new_r = etree.Element(f"{_W}r")
        t_el = etree.Element(f"{_W}t")
        t_el.set(f"{_XML}space", "preserve")
        t_el.text = text
        new_r.append(t_el)
        ins_el = etree.Element(f"{_W}ins")
        ins_el.set(f"{_W}id", str(id_counter.next()))
        ins_el.set(f"{_W}author", AUTHOR)
        ins_el.set(f"{_W}date", now)
        ins_el.append(new_r)
        p_element.insert(insert_index, ins_el)
        return ins_el

    if "\n" not in hunk.inserted_text:
        text = hunk.inserted_text
        if anchor.kind == "empty_paragraph":
            return _place_in_empty_paragraph(text)
        assert anchor.run_element is not None
        _split_run_at(anchor.run_element, anchor.local_offset)
        return _place_text_run(
            text,
            after=anchor.run_element,
            before=None,
            rpr_source=rpr_source,
            id_counter=id_counter,
            now=now,
        )

    # Multi-paragraph insertion at a paragraph boundary.
    chunks = _BREAK_RE.split(hunk.inserted_text)
    p_element = work.paragraphs[anchor.paragraph_index].element
    ppr = p_element.find(f"{_W}pPr")

    if anchor.is_para_end:
        inline_text = chunks[0]
        new_texts = chunks[1:]
        if inline_text:
            if anchor.kind == "run" and anchor.run_element is not None and not anchor.anchor_before:
                last = _place_text_run(
                    inline_text,
                    after=anchor.run_element,
                    before=None,
                    rpr_source=rpr_source,
                    id_counter=id_counter,
                    now=now,
                )
            else:
                last = _place_in_empty_paragraph(inline_text)
        else:
            last = p_element
        prev_element = p_element
        for text in new_texts:
            new_p = _new_paragraph_with_text(
                ppr, new_paragraph_rpr_source, text, id_counter=id_counter, now=now
            )
            prev_element.addnext(new_p)
            prev_element = new_p
            last = new_p
        return last
    else:
        inline_text = chunks[-1]
        new_texts = chunks[:-1]
        if inline_text:
            if anchor.kind == "run" and anchor.run_element is not None and anchor.anchor_before:
                last = _place_text_run(
                    inline_text,
                    after=None,
                    before=anchor.run_element,
                    rpr_source=rpr_source,
                    id_counter=id_counter,
                    now=now,
                )
            else:
                last = _place_in_empty_paragraph(inline_text)
        else:
            last = p_element
        for text in new_texts:
            new_p = _new_paragraph_with_text(
                ppr, new_paragraph_rpr_source, text, id_counter=id_counter, now=now
            )
            p_element.addprevious(new_p)
            last = new_p
        return last


# ---------------------------------------------------------------------------
# Appendix
# ---------------------------------------------------------------------------


def _make_ins_paragraph(id_counter: _IdCounter, now: str, text: str) -> etree._Element:
    p = etree.Element(f"{_W}p")
    ppr = etree.SubElement(p, f"{_W}pPr")
    rpr = etree.SubElement(ppr, f"{_W}rPr")
    mark = etree.Element(f"{_W}ins")
    mark.set(f"{_W}id", str(id_counter.next()))
    mark.set(f"{_W}author", AUTHOR)
    mark.set(f"{_W}date", now)
    rpr.insert(0, mark)

    ins = etree.SubElement(p, f"{_W}ins")
    ins.set(f"{_W}id", str(id_counter.next()))
    ins.set(f"{_W}author", AUTHOR)
    ins.set(f"{_W}date", now)
    r = etree.SubElement(ins, f"{_W}r")
    parts = text.split("\n")
    for i, part in enumerate(parts):
        if i > 0:
            etree.SubElement(r, f"{_W}br")
        t = etree.SubElement(r, f"{_W}t")
        t.set(f"{_XML}space", "preserve")
        t.text = part
    return p


def _build_appendix_section(
    body: etree._Element, id_counter: _IdCounter, now: str, items: list[AppendixItem]
) -> None:
    if not items:
        return
    body_sect_pr = body.find(f"{_W}sectPr")
    heading = _make_ins_paragraph(id_counter, now, "Items requiring manual review")
    paragraphs = [heading]
    for item in items:
        text = f"{item.label}\n{item.proposed_text}" if item.proposed_text else item.label
        paragraphs.append(_make_ins_paragraph(id_counter, now, text))
    if body_sect_pr is not None:
        for p in paragraphs:
            body_sect_pr.addprevious(p)
    else:
        for p in paragraphs:
            body.append(p)


# ---------------------------------------------------------------------------
# write_docx
# ---------------------------------------------------------------------------


def write_docx(
    docx: DocxDocument,
    edits: list[RedlineEdit],
    appendix: list[AppendixItem],
) -> WriteResult:
    work = read_docx(docx.zip_bytes)  # fresh tree; same indices, never mutate caller's docx
    root = work.tree.getroot()
    body = root.find(f"{_W}body")
    if body is None:
        raise UnsupportedDocxError("main document part has no <w:body>")

    id_counter = _IdCounter(_max_existing_id(root) + 1)
    now = _now_iso()
    bounds = _paragraph_bounds(work.chars, len(work.paragraphs))

    placed_ids: list[uuid.UUID] = []
    # Seeded with items the caller already decided were appendix-only, per
    # the WriteResult contract ("includes items passed in as already-
    # appendix AND any RedlineEdit this module itself refused").
    appendix_ids: list[uuid.UUID] = [a.redline_id for a in appendix]
    appendix_items: list[AppendixItem] = list(appendix)

    accepted: list[tuple[RedlineEdit, list[_HunkPlan]]] = []
    for edit in edits:
        plans = _validate_redline(work, bounds, edit)
        if plans is None:
            appendix_ids.append(edit.redline_id)
            appendix_items.append(
                AppendixItem(
                    redline_id=edit.redline_id,
                    label=edit.label,
                    proposed_text=_effective_proposed_text(edit),
                )
            )
            continue
        placed_ids.append(edit.redline_id)
        accepted.append((edit, plans))

    flat: list[tuple[RedlineEdit, _HunkPlan]] = []
    for edit, plans in accepted:
        for plan in plans:
            flat.append((edit, plan))

    # Multiple pure insertions anchored at the exact same point can't be
    # applied one at a time via repeated `addnext` off the same anchor --
    # the second call's `addnext` lands right after the anchor too,
    # ahead of the first call's result, silently reversing the intended
    # order. Instead, merge every same-point group (ordered by
    # redline_id, the locked tiebreak) into ONE combined Hunk up front;
    # `_apply_pure_insertion` then places it as a single ordinary
    # (possibly multi-chunk) insertion.
    by_point: dict[int, list[tuple[RedlineEdit, _HunkPlan]]] = {}
    other_items: list[tuple[RedlineEdit, _HunkPlan]] = []
    for edit, plan in flat:
        if plan.hunk.xml_start == plan.hunk.xml_end:
            by_point.setdefault(plan.hunk.xml_start, []).append((edit, plan))
        else:
            other_items.append((edit, plan))

    merged: list[tuple[RedlineEdit, _HunkPlan]] = list(other_items)
    for point, group in by_point.items():
        group.sort(key=lambda ep: str(ep[0].redline_id))
        if len(group) == 1:
            merged.append(group[0])
            continue
        combined_text = "".join(ep[1].hunk.inserted_text for ep in group)
        combined_hunk = Hunk(
            xml_start=point, xml_end=point, deleted_text="", inserted_text=combined_text
        )
        base_edit, base_plan = group[0]
        combined_plan = _HunkPlan(
            hunk=combined_hunk, touched=base_plan.touched, whole=False, anchor=base_plan.anchor
        )
        merged.append((base_edit, combined_plan))

    # Global descending order: deletions/replaces before insertions at the
    # same xml_start (per the locked plan).
    def _sort_key(item: tuple[RedlineEdit, _HunkPlan]) -> tuple[int, int, str]:
        edit, plan = item
        is_insertion = plan.hunk.xml_start == plan.hunk.xml_end
        return (-plan.hunk.xml_start, 1 if is_insertion else 0, str(edit.redline_id))

    merged.sort(key=_sort_key)

    for _edit, plan in merged:
        if plan.hunk.xml_start < plan.hunk.xml_end:
            _apply_delete_or_replace(work, bounds, plan, id_counter, now)
        else:
            _apply_pure_insertion(work, plan, id_counter, now)

    _build_appendix_section(body, id_counter, now, appendix_items)

    document_xml = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)

    return WriteResult(
        document_xml=document_xml,
        placed_redline_ids=placed_ids,
        appendix_redline_ids=appendix_ids,
    )


# ---------------------------------------------------------------------------
# repackage
# ---------------------------------------------------------------------------


def repackage(original_zip_bytes: bytes, document_part_path: str, new_document_xml: bytes) -> bytes:
    """Writes every entry of `original_zip_bytes` byte-for-byte unchanged
    except `document_part_path`, which is replaced with `new_document_xml`."""
    src = zipfile.ZipFile(io.BytesIO(original_zip_bytes))
    out_buf = io.BytesIO()
    with zipfile.ZipFile(out_buf, "w", zipfile.ZIP_DEFLATED) as out:
        for info in src.infolist():
            data = new_document_xml if info.filename == document_part_path else src.read(info)
            out.writestr(info, data)
    return out_buf.getvalue()


# ---------------------------------------------------------------------------
# verify_round_trip
# ---------------------------------------------------------------------------


def _is_own_id(val: str | None, own_start: int) -> bool:
    if val is None:
        return False
    try:
        n = int(val)
    except ValueError:
        return False
    return n >= own_start


def _resolve_paragraph_marks_for_reject(root: etree._Element, own_start: int) -> None:
    """Must run BEFORE the generic content-level w:ins/w:del unwrap below:
    a paragraph-mark stamp lives as a bare <w:ins/>/<w:del/> inside
    pPr/rPr, and the generic content loops would otherwise match and
    consume it themselves (as if it were an ordinary content wrapper)
    before this dedicated logic -- which needs to see it intact -- ever
    runs, silently turning a rejected newly-inserted paragraph into an
    orphaned blank paragraph instead of removing it outright."""
    id_attr = f"{_W}id"
    for p in list(root.iter(f"{_W}p")):
        rpr = p.find(f"{_W}pPr/{_W}rPr")
        if rpr is None:
            continue
        ins_mark = rpr.find(f"{_W}ins")
        if ins_mark is not None and _is_own_id(ins_mark.get(id_attr), own_start):
            parent = p.getparent()
            if parent is not None:
                parent.remove(p)
            continue
        del_mark = rpr.find(f"{_W}del")
        if del_mark is not None and _is_own_id(del_mark.get(id_attr), own_start):
            rpr.remove(del_mark)


def _reject_all(root: etree._Element, own_start: int) -> None:
    """Mutates `root` in place: deletes every element carrying one of OUR
    OWN `w:ins` wrappers (and whole paragraphs stamped as ours at the
    pPr/rPr mark level), restores every `w:del` wrapper of ours back to
    plain text (dropping the wrapper), leaving pre-existing tracked
    changes completely untouched."""
    id_attr = f"{_W}id"

    _resolve_paragraph_marks_for_reject(root, own_start)

    # Un-delete: replace each of our <w:del> elements with its children,
    # converting w:delText back to w:t.
    for del_el in root.iter(f"{_W}del"):
        if not _is_own_id(del_el.get(id_attr), own_start):
            continue
        for t in del_el.iter(f"{_W}delText"):
            t.tag = f"{_W}t"
        parent = del_el.getparent()
        idx = list(parent).index(del_el)
        for child in list(del_el):
            parent.insert(idx, child)
            idx += 1
        parent.remove(del_el)

    # Un-insert: drop each of our <w:ins> elements (and their content)
    # entirely.
    for ins_el in list(root.iter(f"{_W}ins")):
        if ins_el.getparent() is None:
            continue  # already removed as a descendant of a removed ins
        if not _is_own_id(ins_el.get(id_attr), own_start):
            continue
        ins_el.getparent().remove(ins_el)


def _resolve_paragraph_marks_for_accept(root: etree._Element, own_start: int) -> None:
    """Must run BEFORE the generic content-level w:ins/w:del unwrap below,
    for the same reason as `_resolve_paragraph_marks_for_reject`: the
    generic loops would otherwise consume a bare pPr/rPr mark element
    themselves before this dedicated merge-forward logic ever gets to act
    on it. Moved content can still carry its own unresolved content-level
    w:ins/w:del into the paragraph it merges into -- the generic pass
    below runs on the whole tree afterward and resolves those too."""
    id_attr = f"{_W}id"
    for p in list(root.iter(f"{_W}p")):
        rpr = p.find(f"{_W}pPr/{_W}rPr")
        if rpr is None:
            continue
        del_mark = rpr.find(f"{_W}del")
        if del_mark is not None and _is_own_id(del_mark.get(id_attr), own_start):
            _merge_paragraph_forward(p)
            continue
        ins_mark = rpr.find(f"{_W}ins")
        if ins_mark is not None and _is_own_id(ins_mark.get(id_attr), own_start):
            rpr.remove(ins_mark)


def _accept_all(root: etree._Element, own_start: int) -> None:
    """Mutates `root` in place: keeps inserted content (dropping the
    `w:ins` wrapper), drops deleted content (and its `w:del` wrapper)
    entirely, for OUR OWN ids only."""
    id_attr = f"{_W}id"

    _resolve_paragraph_marks_for_accept(root, own_start)

    for del_el in list(root.iter(f"{_W}del")):
        if del_el.getparent() is None:
            continue
        if not _is_own_id(del_el.get(id_attr), own_start):
            continue
        del_el.getparent().remove(del_el)

    for ins_el in list(root.iter(f"{_W}ins")):
        if ins_el.getparent() is None:
            continue
        if not _is_own_id(ins_el.get(id_attr), own_start):
            continue
        parent = ins_el.getparent()
        idx = list(parent).index(ins_el)
        for child in list(ins_el):
            parent.insert(idx, child)
            idx += 1
        parent.remove(ins_el)


def _merge_paragraph_forward(p: etree._Element) -> None:
    """Accepting a deleted paragraph mark merges `p`'s surviving content
    into the following `<w:p>` (the normal case: the mark deletion means
    this paragraph break disappears, joining `p` onto whatever comes
    next), then removes `p`. If `p` is the very last paragraph in its
    container (nothing to merge forward into -- only reachable for a
    pure whole-paragraph delete of the document's/cell's final
    paragraph), merges backward into the PRECEDING paragraph instead, so
    accepting doesn't silently discard a genuine remaining character."""
    parent = p.getparent()
    if parent is None:
        return
    siblings = [c for c in parent if c.tag == f"{_W}p"]
    idx = siblings.index(p)
    content = [c for c in p if c.tag != f"{_W}pPr"]
    if idx + 1 < len(siblings):
        next_p = siblings[idx + 1]
        insert_at = 1 if next_p.find(f"{_W}pPr") is not None else 0
        for i, child in enumerate(content):
            next_p.insert(insert_at + i, child)
    elif idx - 1 >= 0:
        prev_p = siblings[idx - 1]
        for child in content:
            prev_p.append(child)
    parent.remove(p)


def _extract_text_via_reader(docx_template: DocxDocument, mutated_root: etree._Element) -> str:
    """Re-serializes `mutated_root` and feeds it back through `read_docx`
    (reusing the reader's own walk semantics, never a bespoke extractor),
    using the same zip shell as `docx_template`."""
    new_xml = etree.tostring(mutated_root, xml_declaration=True, encoding="UTF-8", standalone=True)
    new_zip = repackage(docx_template.zip_bytes, docx_template.document_part_path, new_xml)
    return read_docx(new_zip).text


def _expected_accept_text(
    docx: DocxDocument,
    placed: list[RedlineEdit],
    appendix_items: list[AppendixItem],
) -> str:
    """Computed purely from Hunk/AppendixItem data against `docx.text` --
    never by re-reading the writer's own XML output."""
    bounds = _paragraph_bounds(docx.chars, len(docx.paragraphs))
    text_list = list(docx.text)

    # Pure insertions (xml_start == xml_end) sharing the exact same point
    # must combine into ONE splice, in the same deterministic order the
    # writer itself uses (ascending redline_id) -- otherwise re-splicing
    # at the same raw point twice silently reverses them. Deletions/
    # replaces never share a start with each other (non-overlap), but can
    # still coincide with an insertion point; everything is merged into a
    # single list of operations and processed in one global descending-
    # start pass so indices stay valid exactly as they do in the real
    # writer (deletions before insertions at an exact tie, matching
    # `write_docx`'s own sort key).
    insertion_groups: dict[int, list[tuple[RedlineEdit, Hunk]]] = {}
    delete_ops: list[Hunk] = []
    for edit in placed:
        for h in edit.hunks:
            if h.xml_start == h.xml_end:
                insertion_groups.setdefault(h.xml_start, []).append((edit, h))
            else:
                delete_ops.append(h)

    operations: list[tuple[int, int, str, str]] = []  # (point, tiebreak, kind, text)
    for h in delete_ops:
        operations.append((h.xml_start, 0, "del", ""))
    for point, group in insertion_groups.items():
        ordered = sorted(group, key=lambda eh: str(eh[0].redline_id))
        # Collapse "\n+" AFTER joining the group's raw text, not per
        # member hunk -- a trailing "\n" on one member immediately
        # followed by a leading "\n" on the next (sharing this exact
        # point) forms a single two-newline run only once concatenated,
        # and must still collapse to one paragraph boundary, the same as
        # `_apply_pure_insertion` does on the group's already-merged Hunk.
        raw_combined = "".join(h.inserted_text for _, h in ordered)
        combined = _BREAK_RE.sub("\n", raw_combined)
        operations.append((point, 1, "ins", combined))

    operations.sort(key=lambda op: (-op[0], op[1]))

    del_by_start = {h.xml_start: h for h in delete_ops}
    for point, _tiebreak, kind, combined in operations:
        if kind == "ins":
            text_list[point:point] = list(combined)
            continue
        h = del_by_start[point]
        touched = _touched_paragraphs(bounds, h.xml_start, h.xml_end)
        # A "\n\n"-style break is ONE paragraph boundary, not two chars --
        # collapse runs of newlines the same way the writer does before
        # splicing, so the independent expectation agrees with what a
        # genuine paragraph-boundary insert actually produces.
        inserted = _BREAK_RE.sub("\n", h.inserted_text)
        text_list[h.xml_start : h.xml_end] = list(inserted)
        if touched and _is_whole_paragraph_span(bounds, h.xml_start, h.xml_end, touched):
            if not h.inserted_text:
                # Decide which separator to drop from the CURRENT list
                # state at `h.xml_start`, not from the original (fixed)
                # `bounds`/`len(docx.chars)` structure -- a separate
                # adjacent whole-paragraph delete processed earlier
                # (descending order means a LATER paragraph) can already
                # have consumed "the separator after this span" by the
                # time we get here (e.g. "A\nB\nC" with B and C each
                # deleted by their own hunk: deleting C first already
                # removes the B/C separator, so B's own removal must
                # fall back to the one before it -- A/B's -- instead of
                # re-deriving a now-stale "separator follows" position
                # from the original document).
                sep = h.xml_start
                if sep < len(text_list):
                    del text_list[sep]
                elif sep > 0:
                    del text_list[sep - 1]

    result = "".join(text_list)

    if appendix_items:
        parts = [result, "Items requiring manual review"]
        for item in appendix_items:
            if item.proposed_text:
                parts.append(f"{item.label}\n{item.proposed_text}")
            else:
                parts.append(item.label)
        result = "\n".join(parts)
    return result


def verify_round_trip(
    docx: DocxDocument,
    edits: list[RedlineEdit],
    appendix: list[AppendixItem],
    write_result: WriteResult,
) -> None:
    root = etree.fromstring(
        write_result.document_xml, parser=etree.XMLParser(resolve_entities=False)
    )
    original_root = etree.fromstring(
        zipfile.ZipFile(io.BytesIO(docx.zip_bytes)).read(docx.document_part_path),
        parser=etree.XMLParser(resolve_entities=False),
    )
    own_start = _max_existing_id(original_root) + 1

    placed_set = set(write_result.placed_redline_ids)
    appendix_set = set(write_result.appendix_redline_ids)
    if placed_set & appendix_set:
        raise VerificationFailedError("a redline_id appears in both placed and appendix")
    # appendix_set can be a strict superset of `edits`' ids (it also carries
    # already-appendix items that were never RedlineEdits at all); every
    # edit must still land in exactly one of the two buckets.
    all_input_ids = {e.redline_id for e in edits}
    if not all_input_ids <= (placed_set | appendix_set):
        raise VerificationFailedError("some input redline was neither placed nor appendixed")
    if not placed_set <= all_input_ids:
        raise VerificationFailedError("placed_redline_ids contains an id not among the input edits")

    # Reject-all.
    reject_root = copy.deepcopy(root)
    _reject_all(reject_root, own_start)
    reject_text = _extract_text_via_reader(docx, reject_root)
    if reject_text != docx.text:
        raise VerificationFailedError(
            "reject-all round trip did not reproduce the original document text exactly"
        )

    # Accept-all.
    placed_edits = [e for e in edits if e.redline_id in placed_set]
    appendix_items = list(appendix) + [
        AppendixItem(
            redline_id=e.redline_id, label=e.label, proposed_text=_effective_proposed_text(e)
        )
        for e in edits
        if e.redline_id in appendix_set and e.redline_id not in {a.redline_id for a in appendix}
    ]
    expected_accept_text = _expected_accept_text(docx, placed_edits, appendix_items)

    accept_root = copy.deepcopy(root)
    _accept_all(accept_root, own_start)
    accept_text = _extract_text_via_reader(docx, accept_root)
    if accept_text != expected_accept_text:
        raise VerificationFailedError(
            "accept-all round trip did not match the independently computed expectation"
        )
