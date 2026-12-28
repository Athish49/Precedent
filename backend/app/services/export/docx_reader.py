"""DOCX reader + aligner for native Word export (module 1 of the export
pipeline; agents 2-4 build the writer/renderer on top of this).

Reads a real .docx package into a flat, character-indexed model of its main
story (``DocxDocument``), then aligns that model's text against the
pipeline's canonical text (``align_document`` / ``Alignment``) so later
modules can translate a canonical ``[char_start, char_end)`` span -- the
units every clause, redline and diff hunk in this codebase is expressed in
-- into real positions inside the underlying OOXML tree.

No database, no network, no storage imports.
"""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass, replace

from lxml import etree

from app.core.diff.differ import Change, diff
from app.services.document_processing.mapping import _normalize_ws

# ---------------------------------------------------------------------------
# Namespaces
# ---------------------------------------------------------------------------

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_RELS_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

_W = f"{{{_W_NS}}}"
_MC = f"{{{_MC_NS}}}"

_RELS_NSMAP = {"rel": _RELS_NS}

# Textless inline objects: emit one non-editable U+FFFC placeholder char
# and never descend into their subtree for char purposes. This covers both
# "give every textless inline object a placeholder" (footnote/endnote refs)
# and "a text box's / AlternateContent's nested text is walked separately
# and never spliced into the main chars sequence at all" (w:pict/w:drawing/
# w:object/mc:AlternateContent) -- the run-level walk below never descends
# into any of these elements' children, so their whole subtree (including
# any wps:txbx/w:txbxContent inside a drawing) is excluded wholesale, not
# just marked non-editable.
_PLACEHOLDER_TAGS = {
    f"{_W}footnoteReference",
    f"{_W}endnoteReference",
    f"{_W}pict",
    f"{_W}drawing",
    f"{_W}object",
    f"{_MC}AlternateContent",
}

# Inline containers that are transparent wrappers: descend into them with
# the same editability state, contributing no char of their own.
_TRANSPARENT_INLINE_TAGS = {
    f"{_W}smartTag",
    f"{_W}customXml",
    f"{_W}dir",
    f"{_W}bdo",
}

# Run children that are silently dropped: never visible text, never even a
# placeholder (hidden field code, soft hyphen, cached page-break hint).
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

# Paragraph-level markers that carry no content of their own: always
# silently skipped, never even a placeholder.
_IGNORABLE_CONTAINER_TAGS = {
    f"{_W}pPr",
    f"{_W}bookmarkStart",
    f"{_W}bookmarkEnd",
    f"{_W}commentRangeStart",
    f"{_W}commentRangeEnd",
    f"{_W}permStart",
    f"{_W}permEnd",
    f"{_W}proofErr",
    f"{_W}moveFromRangeStart",
    f"{_W}moveFromRangeEnd",
    f"{_W}moveToRangeStart",
    f"{_W}moveToRangeEnd",
}


class UnsupportedDocxError(Exception):
    """Raised when a .docx package cannot be safely read for export."""


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class XmlChar:
    char: str
    paragraph_index: int
    # None for either a synthetic inter-paragraph separator (char == "\n")
    # or an unanticipated paragraph-level element's placeholder
    # (char == "\ufffc"); a *synthetic separator* specifically means
    # `run_index is None and char == "\n"` -- that combination (not
    # `run_index is None` alone) is what Alignment treats as exempt
    # structure rather than unaccounted-for content.
    run_index: int | None
    offset_in_run: int
    editable: bool


@dataclass(frozen=True)
class DocxRun:
    element: etree._Element
    rpr_element: etree._Element | None
    text: str


@dataclass(frozen=True)
class DocxParagraph:
    element: etree._Element
    runs: list[DocxRun]
    in_table_cell: bool
    is_last_paragraph_in_cell: bool


@dataclass(frozen=True)
class DocxDocument:
    zip_bytes: bytes
    document_part_path: str
    tree: etree._ElementTree
    paragraphs: list[DocxParagraph]
    chars: list[XmlChar]
    text: str


# ---------------------------------------------------------------------------
# Alignment
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Alignment:
    """Maps canonical-text offsets to positions in a `DocxDocument`'s
    `chars` list (which is index-for-index identical to offsets into
    `DocxDocument.text`, since every XmlChar is exactly one character).

    `canonical_text` and `xml_chars` are carried alongside
    `canonical_to_xml` (a deviation from the plan's single-field sketch,
    confirmed with the advisor) because `map_range`/`map_point` need the
    raw text to classify whitespace and the XmlChar list to check
    `editable`/`run_index` -- a dict alone cannot answer those questions.
    """

    canonical_to_xml: dict[int, int]
    canonical_text: str
    xml_chars: tuple[XmlChar, ...]

    def _is_synthetic_separator(self, xml_idx: int) -> bool:
        xc = self.xml_chars[xml_idx]
        return xc.run_index is None and xc.char == "\n"

    def _whitespace_run_contains_separator(self, idx: int) -> bool:
        """True if the maximal run of whitespace-or-synthetic-separator
        XmlChars containing `idx` holds a synthetic paragraph separator.
        Used to reject a whitespace-only `map_range` call whose single real
        anchor char happens to sit in the same collapsed-whitespace run as
        a paragraph break (a structural "merge paragraphs" edit, not a
        plain space deletion -- see advisor review)."""
        n = len(self.xml_chars)
        i = idx
        while i >= 0:
            if self._is_synthetic_separator(i):
                return True
            if not self.xml_chars[i].char.isspace():
                break
            i -= 1
        i = idx + 1
        while i < n:
            if self._is_synthetic_separator(i):
                return True
            if not self.xml_chars[i].char.isspace():
                break
            i += 1
        return False

    def map_range(self, start: int, end: int) -> tuple[int, int] | None:
        if start < 0 or end > len(self.canonical_text) or start >= end:
            return None

        anchors: list[tuple[int, int, bool]] = []
        for offset in range(start, end):
            c = self.canonical_text[offset]
            is_ws = c.isspace()
            xml_idx = self.canonical_to_xml.get(offset)
            if xml_idx is not None and (
                self._is_synthetic_separator(xml_idx)
                or (is_ws and self._whitespace_run_contains_separator(xml_idx))
            ):
                # A synthetic paragraph separator is structure, not content:
                # never a usable anchor, mapped or not. Nor is a real
                # whitespace char that sits in the same collapsed run as a
                # separator (e.g. a trailing XML space right before a
                # paragraph break) -- treating that as an ordinary mapped
                # space would misrepresent a paragraph-merge edit as a
                # one-space deletion, at whichever edge of the range it
                # falls (not just when the whole range is whitespace-only).
                xml_idx = None
            if xml_idx is None:
                if is_ws:
                    continue
                return None
            anchors.append((offset, xml_idx, is_ws))

        if not anchors:
            return None

        for (_, a, _), (_, b, _) in zip(anchors, anchors[1:], strict=False):
            if b <= a:
                return None

        for _, xml_idx, _ in anchors:
            if not self.xml_chars[xml_idx].editable:
                return None

        first_xml = anchors[0][1]
        last_xml = anchors[-1][1]
        mapped_xml_set = {a[1] for a in anchors}

        for xi in range(first_xml, last_xml + 1):
            if xi in mapped_xml_set:
                continue
            if self._is_synthetic_separator(xi):
                continue
            xc = self.xml_chars[xi]
            if xc.char.isspace() and xc.editable:
                continue
            return None

        return (first_xml, last_xml + 1)

    def _xml_whitespace_only_to_boundary(self, near_xml_idx: int, *, forward: bool) -> bool:
        """True if, walking from `near_xml_idx` away from the near anchor
        (forward if `near_xml_idx` is a LEFT anchor, backward if it's a
        RIGHT anchor), every `XmlChar` encountered before either a
        synthetic paragraph separator or the document edge is whitespace.
        A real unmapped non-whitespace char (e.g. a footnote/drawing
        placeholder) along the way refuses. The separator check must come
        before the `isspace()` check: the separator's own `char` is `"\\n"`,
        which is itself whitespace, so checking in the wrong order would
        just skip over it as "more whitespace" instead of recognizing it
        as the boundary."""
        n = len(self.xml_chars)
        step = 1 if forward else -1
        i = near_xml_idx + step
        while 0 <= i < n:
            xc = self.xml_chars[i]
            if self._is_synthetic_separator(i):
                return True
            if not xc.char.isspace():
                return False
            i += step
        return True

    def _corroborate_boundary_neighbor(
        self, near_idx: int, near_off: int, *, near_is_left: bool
    ) -> bool:
        """Defends the one-sided relaxation below against a coincidental
        single-char match (e.g. a lone "." that happens to line up by
        chance): the canonical char one step further away from the gap
        than `near_off` (skipping whitespace) must independently map to
        the XML char one step further away than `near_idx` (also skipping
        whitespace) -- or both sides must agree the document edge comes
        first. Never consults the far (unmapped) side at all."""
        if near_is_left:
            c_off = near_off - 1
            while c_off >= 0 and self.canonical_text[c_off].isspace():
                c_off -= 1
            x_idx = near_idx - 1
            while x_idx >= 0 and self.xml_chars[x_idx].char.isspace():
                x_idx -= 1
            if c_off < 0:
                return x_idx < 0
            if x_idx < 0:
                return False
            return self.canonical_to_xml.get(c_off) == x_idx
        else:
            n = len(self.canonical_text)
            c_off = near_off + 1
            while c_off < n and self.canonical_text[c_off].isspace():
                c_off += 1
            m = len(self.xml_chars)
            x_idx = near_idx + 1
            while x_idx < m and self.xml_chars[x_idx].char.isspace():
                x_idx += 1
            if c_off >= n:
                return x_idx >= m
            if x_idx >= m:
                return False
            return self.canonical_to_xml.get(c_off) == x_idx

    def _relax_unmapped_paragraph_edge(
        self,
        offset: int,
        left_off: int,
        right_off: int,
        left: int | str | None,
        right: int | str | None,
    ) -> tuple[int, str] | None:
        """Handles a `map_point` gap where one side is a real, mapped,
        editable anchor and the other side is unresolved (`None`) because
        the next/previous paragraph's own leading text is a rendered-only
        `w:numPr` number with no literal counterpart anywhere in the XML
        -- never for arbitrary unmapped content. Two independent shapes:

        A/B: `offset` sits in a whitespace-only gap that genuinely crosses
        a paragraph boundary (a literal "\\n" appears in `canonical_text`
        between `offset` and the far side's own non-whitespace content),
        and the XML side has nothing but whitespace between the near
        anchor and a synthetic separator/document edge. The near anchor
        alone is returned, at the paragraph boundary.

        C: `offset` lands exactly on the far side's own unmapped content
        (no whitespace skipped at all -- `right_off == offset`), which
        happens for a whole-clause insert anchored at `anchor_char_end`
        that lands directly on the next clause's numbered heading. Walks
        forward past the invisible number, within the SAME paragraph
        only (never crossing another "\\n"), to the first real mapped
        char and anchors there instead ("before" it), leaving the
        rendered number itself untouched."""
        if left is None and isinstance(right, int):
            near, near_off = right, right_off
            near_is_left = False
            canon_gap = self.canonical_text[left_off + 1 : offset]
        elif right is None and isinstance(left, int):
            near, near_off = left, left_off
            near_is_left = True
            canon_gap = self.canonical_text[offset:right_off]
        else:
            near = None
            near_is_left = True
            canon_gap = ""

        if near is not None:
            if (
                "\n" in canon_gap
                and self.xml_chars[near].editable
                and self._xml_whitespace_only_to_boundary(near, forward=near_is_left)
                and self._corroborate_boundary_neighbor(near, near_off, near_is_left=near_is_left)
            ):
                return (near, "after") if near_is_left else (near, "before")

        # Rule C: `offset` is pinned exactly on the far side's own
        # unmapped content (no forward gap to walk at all).
        if right is None and right_off == offset:
            if not (left_off < 0 or "\n" in self.canonical_text[left_off + 1 : offset]):
                return None
            n = len(self.canonical_text)
            j = offset
            found: int | None = None
            while j < n:
                c = self.canonical_text[j]
                if c == "\n":
                    break
                if not c.isspace():
                    cand = self.canonical_to_xml.get(j)
                    if cand is not None and not self._is_synthetic_separator(cand):
                        found = cand
                        break
                j += 1
            if found is None:
                return None
            if not self.xml_chars[found].editable:
                return None
            if not self._xml_whitespace_only_to_boundary(found, forward=False):
                return None
            if not self._corroborate_boundary_neighbor(found, j, near_is_left=False):
                return None
            return (found, "before")

        return None

    def map_point(self, offset: int) -> tuple[int, str] | None:
        """For a pure insertion at `offset`. Walks outward through
        whitespace on each side to the nearest non-whitespace canonical
        char (a paragraph/document edge counts as a valid neighbour),
        requires both to be mapped and -- when neither is an edge --
        separated only by whitespace/synthetic separators.

        Only the chosen anchor (picked by which side `offset` is flush
        against) needs to be `editable`; the other neighbour only needs to
        be mapped. This matters for e.g. inserting right after "Section"
        in "Section 5.2" where "5.2" is a non-editable cross-reference
        field result on the other, non-adjacent side -- that must still
        succeed. A non-editable *chosen* anchor is only ever swapped for
        the other side when the two are strictly adjacent (no whitespace
        gap between them), since otherwise flipping would physically
        relocate the insertion point.

        A relaxation (`_relax_unmapped_paragraph_edge`) handles the one
        remaining case this strict logic can never satisfy: a genuine
        paragraph edge whose far side is unmapped because it's a rendered
        -only `w:numPr` number with no literal text in the XML at all."""
        n = len(self.canonical_text)
        if offset < 0 or offset > n:
            return None

        left_off = offset - 1
        while left_off >= 0 and self.canonical_text[left_off].isspace():
            left_off -= 1
        right_off = offset
        while right_off < n and self.canonical_text[right_off].isspace():
            right_off += 1

        def _resolve(off: int) -> int | str | None:
            """Returns an xml index, 'EDGE', or None (invalid)."""
            if off < 0 or off >= n:
                return "EDGE"
            xml_idx = self.canonical_to_xml.get(off)
            if xml_idx is None or self._is_synthetic_separator(xml_idx):
                return None
            return xml_idx

        left = _resolve(left_off)
        right = _resolve(right_off)

        relaxed = self._relax_unmapped_paragraph_edge(offset, left_off, right_off, left, right)
        if relaxed is not None:
            return relaxed

        if left is None or right is None:
            return None
        if left == "EDGE" and right == "EDGE":
            return None

        if left != "EDGE" and right != "EDGE":
            if right <= left:
                return None
            for xi in range(left + 1, right):
                if self._is_synthetic_separator(xi):
                    continue
                xc = self.xml_chars[xi]
                if xc.char.isspace() and xc.editable:
                    continue
                return None

        immediate_left_is_nonws = offset > 0 and not self.canonical_text[offset - 1].isspace()
        no_next_char = offset >= n
        prefer_left = immediate_left_is_nonws or no_next_char
        adjacent = left != "EDGE" and right != "EDGE" and right == left + 1

        def _editable(idx: int | str) -> bool:
            return idx != "EDGE" and self.xml_chars[idx].editable

        if prefer_left:
            primary, primary_side = left, "after"
            fallback, fallback_side = right, "before"
        else:
            primary, primary_side = right, "before"
            fallback, fallback_side = left, "after"

        if primary != "EDGE" and _editable(primary):
            return (primary, primary_side)
        if adjacent and _editable(fallback):
            return (fallback, fallback_side)
        return None


_QUOTE_DASH_FOLD = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201a": "'",
        "\u201b": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u201e": '"',
        "\u201f": '"',
        "\u2013": "-",
        "\u2014": "-",
    }
)


def _normalize_for_align(text: str) -> tuple[str, list[int]]:
    """Fold curly quotes/dashes to their ASCII equivalents (1:1, length
    preserving -- NBSP needs no separate fold since `str.isspace()` is True
    for it, so `_normalize_ws` already collapses it like any other
    whitespace), then collapse whitespace runs using the same
    offset-preserving pattern `app.services.document_processing.mapping`
    already implements (reused directly, per the locked plan, rather than
    re-derived)."""
    folded = text.translate(_QUOTE_DASH_FOLD)
    return _normalize_ws(folded)


def _is_line_start(orig_pos: int, canonical_text: str) -> bool:
    """True if, walking backward from `orig_pos` in the ORIGINAL (un-
    normalized) canonical text, a literal "\\n" is reached before any
    non-whitespace char, or the start of the document is reached first.
    Must run against the original text, never `norm_canon` -- normalizing
    collapses every "\\n" to a plain space, so `norm_canon` alone can
    never answer whether a position was a genuine paragraph boundary."""
    i = orig_pos - 1
    while i >= 0:
        c = canonical_text[i]
        if c == "\n":
            return True
        if not c.isspace():
            return False
        i -= 1
    return True


def _slide_deletes_to_line_starts(
    changes: list[Change], canonical_text: str, canon_orig_pos: list[int], norm_canon: str
) -> list[Change]:
    """Repositions a `delete` Change sandwiched between two `equal`
    Changes toward a genuine original-text paragraph start, when doing so
    is text-preserving.

    `diff(..., cleanup=False)` (used by `align_document`, see its own
    comment) avoids `diff_cleanupSemantic`'s catastrophic absorption of
    short equal runs between dense edits, but it can still leave a
    delete's boundary a few characters off from the true edit (e.g. a
    numbered heading's own trailing "." landing on the wrong side of a
    delete that should have been exactly "3. " rather than ". 3") -- an
    artifact of `diff_main`'s token-level Myers diff itself, not of the
    cleanup pass. This repairs exactly that, never anything else: a
    shift is only ever applied when every character it moves is byte-
    identical on both sides of the move (self-evidently true here, since
    the chars moving into the previous/next equal run were already
    proven equal to the far side of the delete -- see the loop below),
    and only when the shift actually lands on a real paragraph boundary
    in the ORIGINAL canonical text; otherwise nothing changes."""
    result = list(changes)
    for i in range(1, len(result) - 1):
        prev_c, cur, next_c = result[i - 1], result[i], result[i + 1]
        if cur.op != "delete" or prev_c.op != "equal" or next_c.op != "equal":
            continue
        if _is_line_start(canon_orig_pos[cur.old_start], canonical_text):
            continue  # already a genuine paragraph start; nothing to fix

        right_k: int | None = None
        max_right = next_c.old_end - next_c.old_start
        k = 0
        while k < max_right and norm_canon[cur.old_start + k] == norm_canon[cur.old_end + k]:
            k += 1
            if _is_line_start(canon_orig_pos[cur.old_start + k], canonical_text):
                right_k = k
                break

        left_k: int | None = None
        max_left = prev_c.old_end - prev_c.old_start
        k = 0
        while k < max_left and norm_canon[cur.old_end - 1 - k] == norm_canon[cur.old_start - 1 - k]:
            k += 1
            if _is_line_start(canon_orig_pos[cur.old_start - k], canonical_text):
                left_k = k
                break

        if right_k is None and left_k is None:
            continue
        if left_k is not None and (right_k is None or left_k <= right_k):
            delta = -left_k
        else:
            delta = right_k

        new_prev = replace(
            prev_c,
            old_end=prev_c.old_end + delta,
            new_end=prev_c.new_end + delta,
            text=norm_canon[prev_c.old_start : prev_c.old_end + delta],
        )
        new_cur = replace(
            cur,
            old_start=cur.old_start + delta,
            old_end=cur.old_end + delta,
            text=norm_canon[cur.old_start + delta : cur.old_end + delta],
        )
        new_next = replace(
            next_c,
            old_start=next_c.old_start + delta,
            new_start=next_c.new_start + delta,
            text=norm_canon[next_c.old_start + delta : next_c.old_end],
        )
        result[i - 1], result[i], result[i + 1] = new_prev, new_cur, new_next

    return result


def align_document(canonical_text: str, docx: DocxDocument) -> Alignment:
    norm_canon, canon_orig_pos = _normalize_for_align(canonical_text)
    norm_xml, xml_orig_pos = _normalize_for_align(docx.text)

    # `cleanup=False`: `diff_cleanupSemantic` doesn't split tokens, but it
    # DOES merge/absorb short equal runs sitting between two nearby edits
    # into one of the adjacent edit regions -- catastrophically so with
    # DENSE numbering (many headings close together, each contributing an
    # invisible-number-shaped gap), where a short genuinely-equal run of
    # real text (e.g. a short heading sitting between two numbering-caused
    # gaps) gets swallowed into a neighbouring op and becomes wrongly
    # unmapped even though it's real, shared content. `_slide_deletes_to_
    # line_starts` below repairs the (much smaller) residual off-by-a-few-
    # chars artifact that skipping cleanup leaves behind; cleanup itself
    # cannot be salvaged for this call site; see the task writeup.
    changes = diff(norm_canon, norm_xml, mode="word", cleanup=False)
    changes = _slide_deletes_to_line_starts(changes, canonical_text, canon_orig_pos, norm_canon)

    mapping: dict[int, int] = {}
    for change in changes:
        if change.op != "equal":
            continue
        length = change.old_end - change.old_start
        for i in range(length):
            canon_norm_idx = change.old_start + i
            xml_norm_idx = change.new_start + i
            canon_orig = canon_orig_pos[canon_norm_idx]
            xml_orig = xml_orig_pos[xml_norm_idx]
            mapping[canon_orig] = xml_orig

    return Alignment(
        canonical_to_xml=mapping,
        canonical_text=canonical_text,
        xml_chars=tuple(docx.chars),
    )


# ---------------------------------------------------------------------------
# Reader: package handling
# ---------------------------------------------------------------------------


def _safe_parser() -> etree.XMLParser:
    return etree.XMLParser(resolve_entities=False, no_network=True)


def _resolve_main_part(zf: zipfile.ZipFile) -> str:
    try:
        rels_bytes = zf.read("_rels/.rels")
    except KeyError as exc:
        raise UnsupportedDocxError("package is missing _rels/.rels") from exc

    try:
        rels_root = etree.fromstring(rels_bytes, parser=_safe_parser())
    except etree.XMLSyntaxError as exc:
        raise UnsupportedDocxError("could not parse _rels/.rels") from exc

    main_target: str | None = None
    for rel in rels_root.findall("rel:Relationship", _RELS_NSMAP):
        rel_type = rel.get("Type") or ""
        if "digital-signature" in rel_type:
            raise UnsupportedDocxError(
                "document has a digital signature relationship; export is unsupported"
            )
        if rel_type.endswith("/officeDocument"):
            main_target = rel.get("Target")

    if not main_target:
        raise UnsupportedDocxError("_rels/.rels has no officeDocument relationship")

    return main_target.lstrip("/")


def read_docx(zip_bytes: bytes) -> DocxDocument:
    """Read a .docx package's main story into a `DocxDocument`.

    Raises `UnsupportedDocxError` for anything that isn't a plain
    Transitional-namespace, unsigned Word document: a bad zip, a missing or
    unparsable `_rels/.rels` or main part, a signature relationship, or a
    non-Transitional `w:` namespace.
    """
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise UnsupportedDocxError("not a valid zip/docx file") from exc

    main_part_path = _resolve_main_part(zf)

    try:
        document_bytes = zf.read(main_part_path)
    except KeyError as exc:
        raise UnsupportedDocxError(
            f"main document part {main_part_path!r} not found in package"
        ) from exc

    try:
        root = etree.fromstring(document_bytes, parser=_safe_parser())
    except etree.XMLSyntaxError as exc:
        raise UnsupportedDocxError("could not parse the main document part") from exc

    if root.tag != f"{_W}document":
        # Checking the fully-qualified root tag (rather than the "w" prefix
        # binding in nsmap) is robust to a document that binds the
        # Transitional namespace to a different prefix; it also rejects
        # the Strict-schema namespace, since that resolves to a different
        # qualified tag entirely.
        raise UnsupportedDocxError(f"unsupported root element: {root.tag!r}")

    body = root.find(f"{_W}body")
    if body is None:
        raise UnsupportedDocxError("main document part has no <w:body>")

    tree = etree.ElementTree(root)

    state = _WalkState()
    _walk_body(body, state)

    text = "".join(c.char for c in state.chars)
    return DocxDocument(
        zip_bytes=zip_bytes,
        document_part_path=main_part_path,
        tree=tree,
        paragraphs=state.paragraphs,
        chars=state.chars,
        text=text,
    )


# ---------------------------------------------------------------------------
# Reader: OOXML walk
# ---------------------------------------------------------------------------


class _FieldFrame:
    __slots__ = ("phase",)

    def __init__(self) -> None:
        self.phase = "code"  # "code" until a `separate` marker, then "result"


class _WalkState:
    def __init__(self) -> None:
        self.chars: list[XmlChar] = []
        self.paragraphs: list[DocxParagraph] = []
        # Lives across paragraphs: a complex field's begin/separate/end can
        # span paragraph boundaries (e.g. a multi-paragraph TOC field).
        self.field_stack: list[_FieldFrame] = []
        self.first_paragraph = True

    def field_hidden(self) -> bool:
        return any(frame.phase == "code" for frame in self.field_stack)

    def field_active(self) -> bool:
        return len(self.field_stack) > 0


def _iter_block_children(container: etree._Element):
    """Yield `w:p`/`w:tbl` elements that are direct (or sdt-/customXml-
    wrapped) block content of `container`, in document order, flattening
    those transparent wrappers."""
    for child in container:
        tag = child.tag
        if not isinstance(tag, str):
            continue  # XML comment / processing instruction
        if tag == f"{_W}p" or tag == f"{_W}tbl":
            yield child
        elif tag == f"{_W}sdt":
            content = child.find(f"{_W}sdtContent")
            if content is not None:
                yield from _iter_block_children(content)
        elif tag == f"{_W}customXml":
            yield from _iter_block_children(child)
        # else: sectPr, bookmarkStart/End, permStart/End, proofErr at the
        # block level, etc. -- not block content, ignored.


def _iter_table_rows(tbl: etree._Element):
    """Yield `w:tr` elements, flattening `w:sdt`/`w:customXml` wrappers
    that a repeating-content-control table can place around rows."""
    for child in tbl:
        tag = child.tag
        if not isinstance(tag, str):
            continue
        if tag == f"{_W}tr":
            yield child
        elif tag == f"{_W}sdt":
            content = child.find(f"{_W}sdtContent")
            if content is not None:
                yield from _iter_table_rows(content)
        elif tag == f"{_W}customXml":
            yield from _iter_table_rows(child)


def _iter_table_cells(tr: etree._Element):
    """Yield `w:tc` elements, flattening `w:sdt`/`w:customXml` wrappers
    around cells, the same way `_iter_table_rows` does for rows."""
    for child in tr:
        tag = child.tag
        if not isinstance(tag, str):
            continue
        if tag == f"{_W}tc":
            yield child
        elif tag == f"{_W}sdt":
            content = child.find(f"{_W}sdtContent")
            if content is not None:
                yield from _iter_table_cells(content)
        elif tag == f"{_W}customXml":
            yield from _iter_table_cells(child)


def _walk_body(body: etree._Element, state: _WalkState) -> None:
    for child in _iter_block_children(body):
        if child.tag == f"{_W}p":
            _walk_paragraph(child, in_table_cell=False, is_last_in_cell=False, state=state)
        else:
            _walk_table(child, state)


def _walk_table(tbl: etree._Element, state: _WalkState) -> None:
    for tr in _iter_table_rows(tbl):
        for tc in _iter_table_cells(tr):
            _walk_cell(tc, state)


def _walk_cell(tc: etree._Element, state: _WalkState) -> None:
    block_children = list(_iter_block_children(tc))
    p_entries = [el for el in block_children if el.tag == f"{_W}p"]
    last_p = p_entries[-1] if p_entries else None
    for child in block_children:
        if child.tag == f"{_W}p":
            _walk_paragraph(
                child, in_table_cell=True, is_last_in_cell=(child is last_p), state=state
            )
        else:
            _walk_table(child, state)


def _walk_paragraph(
    p_element: etree._Element, *, in_table_cell: bool, is_last_in_cell: bool, state: _WalkState
) -> None:
    paragraph_index = len(state.paragraphs)
    if not state.first_paragraph:
        # Synthetic separator between the previous paragraph and this one.
        # Its paragraph_index names the paragraph that FOLLOWS it.
        state.chars.append(
            XmlChar(
                char="\n",
                paragraph_index=paragraph_index,
                run_index=None,
                offset_in_run=0,
                editable=False,
            )
        )
    state.first_paragraph = False

    runs: list[DocxRun] = []
    _walk_inline_container(
        p_element,
        editable=True,
        paragraph_index=paragraph_index,
        runs=runs,
        state=state,
    )

    state.paragraphs.append(
        DocxParagraph(
            element=p_element,
            runs=runs,
            in_table_cell=in_table_cell,
            is_last_paragraph_in_cell=is_last_in_cell,
        )
    )


def _walk_inline_container(
    container: etree._Element,
    *,
    editable: bool,
    paragraph_index: int,
    runs: list[DocxRun],
    state: _WalkState,
) -> None:
    for child in container:
        tag = child.tag
        if not isinstance(tag, str):
            continue  # XML comment / processing instruction
        if tag in _IGNORABLE_CONTAINER_TAGS:
            continue
        if tag == f"{_W}r":
            _walk_run(
                child, editable=editable, paragraph_index=paragraph_index, runs=runs, state=state
            )
        elif tag == f"{_W}hyperlink":
            _walk_inline_container(
                child, editable=editable, paragraph_index=paragraph_index, runs=runs, state=state
            )
        elif tag in (f"{_W}ins", f"{_W}moveTo", f"{_W}del", f"{_W}moveFrom"):
            # Existing tracked changes: non-editable either way. (A
            # previous version also distinguished w:delText vs w:t inside
            # these, but Word stores a moveFrom's text in plain w:t, not
            # delText, so that distinction dropped text -- editable=False
            # alone is enough, and `_walk_run` now reads both tags the
            # same way regardless of which wrapper it's under.)
            _walk_inline_container(
                child, editable=False, paragraph_index=paragraph_index, runs=runs, state=state
            )
        elif tag == f"{_W}sdt":
            content = child.find(f"{_W}sdtContent")
            if content is not None:
                _walk_inline_container(
                    content,
                    editable=editable,
                    paragraph_index=paragraph_index,
                    runs=runs,
                    state=state,
                )
        elif tag == f"{_W}fldSimple":
            _walk_inline_container(
                child, editable=False, paragraph_index=paragraph_index, runs=runs, state=state
            )
        elif tag in _TRANSPARENT_INLINE_TAGS:
            _walk_inline_container(
                child, editable=editable, paragraph_index=paragraph_index, runs=runs, state=state
            )
        else:
            # Unanticipated paragraph-level content (e.g. m:oMath, a stray
            # mc:AlternateContent at this level): never silently invisible,
            # per the same "never leave unaccounted-for content out of the
            # index" rule that drives `_PLACEHOLDER_TAGS` inside a run.
            state.chars.append(
                XmlChar(
                    char="\ufffc",
                    paragraph_index=paragraph_index,
                    run_index=None,
                    offset_in_run=0,
                    editable=False,
                )
            )


def _walk_run(
    r_element: etree._Element,
    *,
    editable: bool,
    paragraph_index: int,
    runs: list[DocxRun],
    state: _WalkState,
) -> None:
    rpr = r_element.find(f"{_W}rPr")
    run_index = len(runs)
    text_parts: list[str] = []
    offset = 0

    def _emit(char: str, *, char_editable: bool) -> None:
        nonlocal offset
        state.chars.append(
            XmlChar(
                char=char,
                paragraph_index=paragraph_index,
                run_index=run_index,
                offset_in_run=offset,
                editable=char_editable,
            )
        )
        text_parts.append(char)
        offset += 1

    for child in r_element:
        tag = child.tag

        if not isinstance(tag, str):
            continue  # XML comment / processing instruction

        if tag in _HIDDEN_RUN_CHILD_TAGS:
            continue

        if tag == f"{_W}fldChar":
            _handle_fld_char(child, state)
            continue

        if state.field_hidden():
            # Hidden field-code text (defense in depth: real field codes
            # live in w:instrText, already skipped above unconditionally).
            continue

        effective_editable = editable and not state.field_active()

        if tag == f"{_W}t" or tag == f"{_W}delText":
            # Word always stores a plain insertion/hyperlink/etc. run's
            # text in w:t and a w:del run's in w:delText, but a w:moveFrom
            # (moved-away text) uses plain w:t too -- so both tags are read
            # identically here; editable=False from the enclosing
            # ins/del/moveFrom/moveTo wrapper (set by
            # `_walk_inline_container`) is what actually makes this
            # non-editable, not which tag the text happens to be in.
            for ch in child.text or "":
                _emit(ch, char_editable=effective_editable)
        elif tag == f"{_W}tab":
            _emit("\t", char_editable=effective_editable)
        elif tag in (f"{_W}br", f"{_W}cr"):
            _emit("\n", char_editable=effective_editable)
        elif tag == f"{_W}noBreakHyphen":
            _emit("-", char_editable=effective_editable)
        elif tag in _PLACEHOLDER_TAGS:
            _emit("\ufffc", char_editable=False)
        else:
            # Any other, unanticipated child: never silently invisible.
            _emit("\ufffc", char_editable=False)

    runs.append(DocxRun(element=r_element, rpr_element=rpr, text="".join(text_parts)))


def _handle_fld_char(fld_char: etree._Element, state: _WalkState) -> None:
    fld_type = fld_char.get(f"{_W}fldCharType")
    if fld_type == "begin":
        state.field_stack.append(_FieldFrame())
    elif fld_type == "separate":
        if state.field_stack:
            state.field_stack[-1].phase = "result"
    elif fld_type == "end":
        if state.field_stack:
            state.field_stack.pop()
