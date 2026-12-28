"""Export module 3a: selecting WHICH redlines get placed into the exported
.docx, and building the writer's ``RedlineEdit``/``AppendixItem`` inputs for
them.

Split into two halves per the locked design:

- ``load_candidates`` (async, touches the DB): loads every ``accepted``/
  ``rejected`` redline for a contract version, dedupes carry-forward
  duplicates, and resolves each one's clause (or insertion anchor) into a
  plain, ORM-free ``RedlineCandidate`` dataclass -- nothing from this half
  crosses into the ``to_thread`` boundary the service layer runs the pure
  half in.
- ``place_candidates`` (pure, no DB/session): the actual text-diff ->
  canonical-offset -> XML-offset mapping, the cross-redline overlap check,
  and the appendix fallback. Safe to run inside ``asyncio.to_thread``
  alongside ``docx_reader``/``docx_writer``'s own CPU-bound work.

Rejected redlines never produce a ``Hunk``/``AppendixItem`` -- nothing is
placed for them -- but they are still returned (as ``RedlineCandidate``s
with no hunks) so ``app.services.export.gate`` can see "this flag's original
text is still in the contract and may still need an approval".
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.diff.differ import Change, diff
from app.db.models.clause import Clause
from app.db.models.redline import Redline
from app.services.export.docx_reader import Alignment, DocxDocument, _normalize_for_align
from app.services.export.docx_writer import AppendixItem, Hunk, RedlineEdit
from app.services.export.paragraph_diff import ParagraphOp, diff_paragraphs, split_paragraphs
from app.services.redline.targeting import _derive_separator

_DECIDED_STATUSES = ("accepted", "rejected")


# ---------------------------------------------------------------------------
# Plain, ORM-free candidate shape (crosses the to_thread boundary)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RedlineCandidate:
    """Everything the pure placement step needs for one kept redline, with
    no ORM object and no further DB access required."""

    redline_id: uuid.UUID
    label: str
    status: str  # "accepted" | "rejected"
    is_insertion: bool
    proposed_text: str  # redline.replacement_text, for appendix display

    # Non-insertion fields (None for an insertion candidate).
    clause_char_start: int | None = None
    clause_char_end: int | None = None
    clause_text: str | None = None
    replacement_text: str | None = None
    stored_tracked_changes: tuple[dict, ...] = ()
    # The clause's own literal heading prefix (``Clause.heading_text``, a
    # known-good literal prefix of `clause_text` -- see
    # `app.services.redline.targeting`'s own module docstring), when one
    # exists. Used ONLY by `_heading_body_split_hunk` in `_place_gap`, to
    # recognise a run-in clause's heading/body-sharing-one-paragraph shape
    # and spare the heading's own run from being re-tracked as changed on
    # a wholesale body rewrite that keeps the heading verbatim. `None` for
    # a clause with no heading at all -- that case simply never matches.
    heading_text: str | None = None

    # Insertion fields (None for a non-insertion candidate).
    anchor_kind: str | None = None
    anchor_char_start: int | None = None
    anchor_char_end: int | None = None

    # Set when the clause/anchor could not be resolved at load time at
    # all -- the pure step sends these straight to the appendix without
    # attempting to map anything.
    unresolved: bool = False


@dataclass(frozen=True)
class LoadResult:
    kept: list[RedlineCandidate]
    # The deduped, kept ORM rows themselves (same set `kept` was built
    # from, same order) -- `app.services.export.gate` needs the real
    # `Redline` rows (flag_id, rationale, position_id, clause_key) to run
    # the approval gate; selection's own pure placement half only ever
    # needs the ORM-free `RedlineCandidate` shape above.
    winners: list[Redline]
    skipped: list[dict]
    proposed_count: int
    escalated_count: int
    # Cheap to derive accurately from the data this module already loads
    # would require every flag for the review run, which this module never
    # fetches (it is scoped to redlines, not flags) -- left at 0 per the
    # task's own documented fallback.
    no_redline_flag_count: int = 0


@dataclass(frozen=True)
class PlacementResult:
    edits: list[RedlineEdit]
    appendix: list[AppendixItem]


# ---------------------------------------------------------------------------
# 3a (async half): load + dedupe + resolve clause/anchor
# ---------------------------------------------------------------------------


def _dedupe_key(r: Redline) -> tuple[str, str]:
    rationale = r.rationale if isinstance(r.rationale, dict) else {}
    insertion = rationale.get("insertion")
    if isinstance(insertion, dict) and insertion.get("family"):
        return ("insertion", str(insertion["family"]))
    if r.clause_key is not None:
        return ("clause", str(r.clause_key))
    return ("singleton", str(r.id))


def _label_for_clause(clause: Clause | None, fallback_id: uuid.UUID) -> str:
    if clause is not None:
        if clause.section_number and clause.title:
            return f"{clause.section_number} {clause.title}"
        if clause.title:
            return clause.title
        if clause.section_number:
            return clause.section_number
    # Never leak an internal id -- this label can reach the 409 blocker
    # body and the exported appendix alike.
    return "Unidentified clause"


def dedupe_redlines(redlines: list[Redline]) -> tuple[list[Redline], list[dict]]:
    """Pure dedupe step, over accepted AND rejected redlines in ONE pool
    (so a later rejection of a clause beats an earlier carry-forward
    accept of the same clause): group ordinary redlines by `clause_key`
    (a null `clause_key` row is its own singleton group), and insertion
    redlines separately by `rationale["insertion"]["family"]`. Within a
    group of more than one, the latest `created_at` wins; the rest are
    reported as skipped (`"duplicate_clause_key"`, reused for the
    insertion-family dedupe too)."""
    groups: dict[tuple[str, str], list[Redline]] = {}
    for r in redlines:
        groups.setdefault(_dedupe_key(r), []).append(r)

    skipped: list[dict] = []
    winners: list[Redline] = []
    for group in groups.values():
        if len(group) == 1:
            winners.append(group[0])
            continue
        group_sorted = sorted(group, key=lambda r: r.created_at)
        winner = group_sorted[-1]
        winners.append(winner)
        for loser in group_sorted[:-1]:
            skipped.append({"redline_id": str(loser.id), "reason": "duplicate_clause_key"})
    return winners, skipped


async def load_candidates(session: AsyncSession, contract_version_id: uuid.UUID) -> LoadResult:
    result = await session.execute(
        select(Redline).where(
            Redline.contract_version_id == contract_version_id,
            Redline.status.in_(_DECIDED_STATUSES),
        )
    )
    redlines = list(result.scalars().all())

    proposed_result = await session.execute(
        select(Redline.id).where(
            Redline.contract_version_id == contract_version_id,
            Redline.status == "proposed",
        )
    )
    proposed_count = len(proposed_result.all())
    escalated_result = await session.execute(
        select(Redline.id).where(
            Redline.contract_version_id == contract_version_id,
            Redline.status == "escalated",
        )
    )
    escalated_count = len(escalated_result.all())

    winners, skipped = dedupe_redlines(redlines)

    kept: list[RedlineCandidate] = []
    for r in winners:
        rationale = r.rationale if isinstance(r.rationale, dict) else {}
        insertion = rationale.get("insertion")

        if isinstance(insertion, dict):
            anchor_clause_id = insertion.get("anchor_clause_id")
            anchor_clause: Clause | None = None
            if anchor_clause_id:
                try:
                    anchor_uuid = uuid.UUID(str(anchor_clause_id))
                except (ValueError, TypeError):
                    anchor_uuid = None
                if anchor_uuid is not None:
                    anchor_clause = await session.get(Clause, anchor_uuid)
            if anchor_clause is None:
                kept.append(
                    RedlineCandidate(
                        redline_id=r.id,
                        label=_label_for_clause(None, r.id),
                        status=r.status,
                        is_insertion=True,
                        proposed_text=r.replacement_text,
                        unresolved=True,
                    )
                )
                continue
            kept.append(
                RedlineCandidate(
                    redline_id=r.id,
                    label=f"New clause: {insertion.get('family', 'unknown')}",
                    status=r.status,
                    is_insertion=True,
                    proposed_text=r.replacement_text,
                    anchor_kind=insertion.get("anchor_kind"),
                    anchor_char_start=anchor_clause.char_start,
                    anchor_char_end=anchor_clause.char_end,
                )
            )
            continue

        # Ordinary (non-insertion) redline. `clause_id` is the primary
        # lookup; it can be NULL even for a non-insertion row (the FK is
        # SET NULL on clause delete/re-ingest), so a (contract_version_id,
        # clause_key) fallback resolves the re-matched clause instead of
        # silently treating an orphaned ordinary redline as unresolved.
        clause: Clause | None = None
        if r.clause_id is not None:
            clause = await session.get(Clause, r.clause_id)
        if clause is None and r.clause_key is not None:
            fallback = await session.execute(
                select(Clause).where(
                    Clause.contract_version_id == contract_version_id,
                    Clause.clause_key == r.clause_key,
                )
            )
            clause = fallback.scalar_one_or_none()

        if clause is None:
            kept.append(
                RedlineCandidate(
                    redline_id=r.id,
                    label=_label_for_clause(None, r.id),
                    status=r.status,
                    is_insertion=False,
                    proposed_text=r.replacement_text,
                    unresolved=True,
                )
            )
            continue

        kept.append(
            RedlineCandidate(
                redline_id=r.id,
                label=_label_for_clause(clause, r.id),
                status=r.status,
                is_insertion=False,
                proposed_text=r.replacement_text,
                clause_char_start=clause.char_start,
                clause_char_end=clause.char_end,
                clause_text=clause.text,
                replacement_text=r.replacement_text,
                stored_tracked_changes=tuple(r.tracked_changes or []),
                heading_text=getattr(clause, "heading_text", None),
            )
        )

    return LoadResult(
        kept=kept,
        winners=winners,
        skipped=skipped,
        proposed_count=proposed_count,
        escalated_count=escalated_count,
    )


# ---------------------------------------------------------------------------
# 3a (pure half): diff -> canonical offsets -> XML offsets -> Hunks
# ---------------------------------------------------------------------------


@dataclass
class _ClauseOp:
    old_start: int
    old_end: int
    deleted_text: str
    inserted_text: str


def _merge_replace_ops(changes: list[Change]) -> list[_ClauseOp]:
    """Collapses an adjacent delete+insert pair (in either order) into one
    replace op, and tracks a running old-text cursor so a pure `insert`
    change (whose own `old_start`/`old_end` are always -1) resolves to the
    correct clause-relative insertion point."""
    ops: list[_ClauseOp] = []
    cursor = 0
    i = 0
    n = len(changes)
    while i < n:
        c = changes[i]
        if c.op == "equal":
            cursor = c.old_end
            i += 1
            continue
        if c.op == "delete" and i + 1 < n and changes[i + 1].op == "insert":
            nxt = changes[i + 1]
            ops.append(_ClauseOp(c.old_start, c.old_end, c.text, nxt.text))
            cursor = c.old_end
            i += 2
            continue
        if c.op == "insert" and i + 1 < n and changes[i + 1].op == "delete":
            nxt = changes[i + 1]
            ops.append(_ClauseOp(nxt.old_start, nxt.old_end, nxt.text, c.text))
            cursor = nxt.old_end
            i += 2
            continue
        if c.op == "delete":
            ops.append(_ClauseOp(c.old_start, c.old_end, c.text, ""))
            cursor = c.old_end
            i += 1
            continue
        # c.op == "insert"
        ops.append(_ClauseOp(cursor, cursor, "", c.text))
        i += 1
    return ops


def _reconstructed_old_text(tracked_changes: tuple[dict, ...]) -> str:
    parts = []
    for change in tracked_changes:
        if change.get("op") in ("equal", "delete"):
            parts.append(change.get("text") or "")
    return "".join(parts)


def _xml_delete_text(docx: DocxDocument, xml_start: int, xml_end: int) -> str:
    return "".join(c.char for c in docx.chars[xml_start:xml_end])


def _point_from_map_point(result: tuple[int, str]) -> int:
    idx, side = result
    return idx + 1 if side == "after" else idx


def _half_open_overlap(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def _clause_ranges_nested(a: tuple[int, int], b: tuple[int, int]) -> bool:
    """True when one clause's canonical char range fully contains the
    other's -- a parent/child clause pair, OR two different candidates
    that resolved to the exact SAME clause range (a null `clause_key` row
    is never merged by dedupe, so two such candidates on the same clause
    are a real, reachable case, not just a theoretical one -- equal
    ranges must count as "nested" here, never be special-cased away)."""
    return (a[0] <= b[0] and b[1] <= a[1]) or (b[0] <= a[0] and a[1] <= b[1])


# ---------------------------------------------------------------------------
# Paragraph-aware hunk building (Fix 2: trailing-period/multi-paragraph
# boundary problem). See `app.services.export.paragraph_diff` for the
# paragraph-pairing pre-pass this builds on.
# ---------------------------------------------------------------------------

# A plausible, permissive leading-label pattern: "5.", "5.1", "5)", "(a)",
# "a.", "a)", "ii.", "ii)", "Section 5.", "Article IV", "Clause 2(a)".
# Deliberately permissive on its own -- every use below gates on actual
# `Alignment.map_point`/`canonical_to_xml` mapping evidence (the label
# text failing to map while the paragraph's real body text maps cleanly
# right after it), never on this regex match alone, to avoid a false
# positive on ordinary text that happens to start with a number for
# unrelated reasons (a dollar figure, a date).
_LABEL_RE = re.compile(
    r"^(?:(?:article|section|clause)\s+)?"
    r"(?:"
    r"\d+(?:\.\d+)*[.)]?"
    r"|\([a-zA-Z]+\)"
    r"|\([ivxlcdmIVXLCDM]+\)"
    r"|[a-zA-Z][.)]"
    r"|[ivxlcdmIVXLCDM]+[.)]?"
    r")\s*",
    re.IGNORECASE,
)

# A STRICTER label-shaped pattern, used ONLY to classify a brand-new
# `insert_paragraph` op's own proposed text (never backed by any XML
# mapping evidence at all, since the text doesn't exist in the document
# yet -- `_evidenced_label_len`'s independent-mapping check is simply not
# available here). `_LABEL_RE`'s own permissive single-letter
# roman-numeral branch (`[ivxlcdmIVXLCDM]+[.)]?`, with its trailing
# punctuation OPTIONAL) matches just the first letter of countless
# ordinary English words -- "Customer", "Vendor", "Licensor", "In",
# "Confidential", "Days", "During" all start with a single `i`/`v`/`x`/
# `l`/`c`/`d`/`m` -- which would silently misclassify completely ordinary
# replacement text as "labeled" and defeat Cases A-C in `_place_gap`
# below on exactly the common, everyday text they exist to catch. Every
# alternative here instead requires its own trailing digit-group/
# punctuation (never a bare single letter alone) AND a following
# whitespace/end boundary. The "article|section|clause" prefix branch
# ALSO requires its own following token to itself be number/roman
# -numeral/parenthesized-letter shaped (never a bare `\S+`, which would
# misclassify ordinary prose like "Section headings are for convenience
# only..." as carrying a label merely for starting with the word
# "Section").
_NUMBERISH = r"(?:\d+(?:\.\d+)*\.?|[ivxlcdmIVXLCDM]+\.?|\([a-zA-Z]+\))"
_INSERT_LABEL_RE = re.compile(
    rf"^(?:"
    rf"(?:article|section|clause)\s+{_NUMBERISH}"
    rf"|\d+(?:\.\d+)+\.?"
    rf"|\d+[.)]"
    rf"|\([a-zA-Z]+\)"
    rf"|\([ivxlcdmIVXLCDM]+\)"
    rf"|[a-zA-Z][.)]"
    rf"|[ivxlcdmIVXLCDM]+[.)]"
    rf")(?=\s|$)",
    re.IGNORECASE,
)


def _insert_looks_labeled(text: str) -> bool:
    """True when a brand-new insert paragraph's own proposed text itself
    starts with a label-shaped token per `_INSERT_LABEL_RE` (see its own
    docstring for why this is deliberately stricter than `_LABEL_RE`).
    Ordinary prose like "30 days after receipt of notice..." or "99.9%
    uptime..." correctly returns `False` here (no mandatory punctuation
    immediately follows the leading digit run)."""
    return bool(_INSERT_LABEL_RE.match(text or ""))


def _evidenced_label_len(alignment: Alignment, abs_start: int, para_text: str) -> int:
    """Returns the matched label's own length (`_LABEL_RE.end()`) if
    `para_text` starts with a label-shaped prefix AND `abs_start` (the
    whole-document canonical offset of this paragraph's own start) is
    independently confirmed to sit on a rendered-only auto-number label
    with no literal XML counterpart -- never on the regex match alone.
    Returns 0 otherwise (no label, or label-shaped text that is actually
    real, mapped content -- e.g. a clause whose first sentence legitimately
    starts with a number, like "30 days after receipt of notice...").

    `Alignment.map_point(abs_start)` returning `(idx, "before")` is NOT by
    itself sufficient evidence: that is also the perfectly ordinary result
    for inserting right before the first (real, mapped) character of ANY
    paragraph, label or not, whenever the immediately preceding canonical
    char is whitespace -- which is always true at a paragraph start. The
    load-bearing checks are (1) `abs_start` itself is UNMAPPED (the
    precondition `map_point`'s own "Rule C" actually requires before it
    will even attempt the invisible-number relaxation), and (2) the
    regex's OWN match end lands EXACTLY where Rule C independently found
    the first real char -- guarding against a coincidental short match
    (e.g. matching a single letter of an ordinary word) whose length
    disagrees with the real label's actual extent."""
    m = _LABEL_RE.match(para_text)
    if m is None or m.end() == 0:
        return 0
    if alignment.canonical_to_xml.get(abs_start) is not None:
        return 0  # the label's own first char is real, mapped content
    relaxed = alignment.map_point(abs_start)
    if relaxed is None or relaxed[1] != "before":
        return 0
    if alignment.canonical_to_xml.get(abs_start + m.end()) != relaxed[0]:
        return 0
    return m.end()


def _snap_forward_to_boundary(alignment: Alignment, xi: int) -> tuple[int, bool]:
    """Walks `xi` forward over EDITABLE whitespace XML chars, extending it
    to a synthetic paragraph separator or the document edge if one is
    reached that way. Needed because a paragraph's own char range (from
    `paragraph_diff`'s per-paragraph stripping) excludes trailing
    whitespace that may still exist in the real XML paragraph; without
    extending over it, a whole-paragraph delete's mapped range falls
    short of the writer's own `bounds[...][1]`, failing its
    whole-paragraph-span check and leaving an orphaned blank (but not
    actually deleted) paragraph behind.

    Returns `(new_xi, reached_boundary)`. When real (non-whitespace)
    content stands in the way before any separator/edge is reached,
    `reached_boundary` is False and `new_xi` is `xi` UNCHANGED (no
    partial extension) -- this happens when the canonical paragraph
    split this range came from has no genuine XML paragraph edge at all
    (e.g. a markdown table row, or a run-in sub-list item, that the
    ingest pipeline splits into its own canonical paragraph but that
    lives in one continuous, unbroken physical XML paragraph with its
    neighbour) -- the original, un-extended range is still a perfectly
    legal (non-whole) hunk in that case; only a caller that specifically
    needs a confirmed whole-paragraph span (an evidenced auto-number
    label that must disappear) should treat `reached_boundary=False` as
    a failure."""
    chars = alignment.xml_chars
    n = len(chars)
    xj = xi
    while xj < n:
        if alignment._is_synthetic_separator(xj):  # noqa: SLF001
            return xj, True
        xc = chars[xj]
        if xc.char.isspace() and xc.editable:
            xj += 1
            continue
        return xi, False
    return xj, True


def _snap_backward_to_boundary(alignment: Alignment, xi: int) -> tuple[int, bool]:
    """Mirror of `_snap_forward_to_boundary`, walking backward."""
    chars = alignment.xml_chars
    xj = xi
    while xj > 0:
        prev = xj - 1
        if alignment._is_synthetic_separator(prev):  # noqa: SLF001
            return xj, True
        xc = chars[prev]
        if xc.char.isspace() and xc.editable:
            xj -= 1
            continue
        return xi, False
    return xj, True


@dataclass
class _PlacedOp:
    """One real XML `Hunk`, kept together with the clause-relative
    canonical range it was actually built from -- read back by the
    reconstruction-verification gate (`_verify_reconstruction`) directly
    off `hunk.inserted_text`/`hunk.deleted_text`, never off a separately
    -recomputed copy of what the text "should" be, so a construction bug
    that corrupts a `Hunk` after this is built is actually caught, not
    silently bypassed. `old_start`/`old_end` are clause-relative offsets
    into `cand.clause_text`; `label_len` is the number of chars at the
    very START of that range which are an evidenced auto-number label
    (excluded from the `deleted_text`-matches-canonical-slice check,
    since the label itself was never part of any mapped XML range)."""

    hunk: Hunk
    old_start: int
    old_end: int
    label_len: int = 0


def _place_paired_paragraph(
    docx: DocxDocument,
    alignment: Alignment,
    cand: RedlineCandidate,
    op: ParagraphOp,
) -> tuple[list[_PlacedOp], bool] | None:
    """Builds the `_PlacedOp`(s) for one `kind="paired"` ParagraphOp: a
    word-level diff SCOPED to just this paragraph's own old/new text span
    (never crossing into a neighbouring paragraph). Returns `(placed,
    tail_reaches_end)` -- `tail_reaches_end` is True when the last word
    -level change consumes all the way to this paragraph's own end, the
    signal `_place_ordinary_redline` uses to decide whether an
    immediately-following `insert_paragraph` op should be folded into
    this paragraph's own last Hunk. Returns `None` on any failure
    (unmappable op, or a genuinely-differing auto-number label) -- the
    caller sends the whole redline to the appendix.

    Two distinct "label differs" shapes on the new side are NOT treated
    the same: a new label that is simply DIFFERENT from the old one
    (e.g. "5." became "6.") is a genuine renumbering ambiguity -- still
    refused, `None`. A new side with NO label AT ALL (the common
    `toggle_fallback`/`jump_to_rung` shape: similar-enough wording for
    `diff_paragraphs` to pair this paragraph directly, with the leading
    number simply dropped from the replacement text) is instead handled
    the same way `_place_gap`'s own Case B handles it for a DISSIMILAR
    pairing: the old label is kept, unchanged, in the live XML, and a
    synthetic zero-width `_PlacedOp` spanning exactly the label's own
    canonical range (with `inserted_text=""`) is added so that the
    canonical reconstruction `_verify_reconstruction` checks against
    also drops the label -- matching `replacement_text`, which never
    mentions one."""
    assert op.old_char_start is not None and op.old_char_end is not None
    old_para_text = (cand.clause_text or "")[op.old_char_start : op.old_char_end]
    new_para_text = op.new_text or ""
    old_abs_start = cand.clause_char_start + op.old_char_start  # type: ignore[operator]

    label_len = _evidenced_label_len(alignment, old_abs_start, old_para_text)
    label_anchor: int | None = None
    sub_offset = 0
    old_sub, new_sub = old_para_text, new_para_text
    label_dropped = False

    if label_len:
        new_m = _LABEL_RE.match(new_para_text)
        new_has_label = new_m is not None and new_m.end() > 0
        if new_has_label:
            old_label = old_para_text[:label_len].strip().lower()
            new_label = new_para_text[: new_m.end()].strip().lower()
            if old_label != new_label:
                return None  # the heading number itself changed -- don't guess

        anchor = alignment.map_point(old_abs_start)
        if anchor is None or anchor[1] != "before":
            return None
        label_anchor = anchor[0]
        sub_offset = label_len
        old_sub = old_para_text[label_len:]
        if new_has_label:
            assert new_m is not None
            new_sub = new_para_text[new_m.end() :]
        else:
            # New text carries no label at all -- the label's own XML
            # stays untouched (nothing to diff it against), and the
            # WHOLE of `new_para_text` becomes the sub-text to diff
            # against the old body.
            new_sub = new_para_text
            label_dropped = True

    changes = diff(old_sub, new_sub, mode="word")
    clause_ops = _merge_replace_ops(changes)

    placed: list[_PlacedOp] = []
    if label_dropped:
        assert label_anchor is not None
        label_hunk = Hunk(
            xml_start=label_anchor, xml_end=label_anchor, deleted_text="", inserted_text=""
        )
        placed.append(
            _PlacedOp(label_hunk, op.old_char_start, op.old_char_start + label_len, label_len)
        )

    if not clause_ops:
        return placed, False

    # Reconstruction check scoped to this one paragraph: applying
    # `clause_ops` back to `old_sub` must reproduce `new_sub` exactly --
    # catches a bug in this function's own offset arithmetic before it
    # ever reaches the mapping/writer stage.
    recon = []
    cursor = 0
    for cop in sorted(clause_ops, key=lambda c: c.old_start):
        recon.append(old_sub[cursor : cop.old_start])
        recon.append(cop.inserted_text)
        cursor = cop.old_end
    recon.append(old_sub[cursor:])
    if "".join(recon) != new_sub:
        return None

    last_old_end = 0
    for cop in clause_ops:
        canon_start = old_abs_start + sub_offset + cop.old_start
        canon_end = old_abs_start + sub_offset + cop.old_end
        rel_start = op.old_char_start + sub_offset + cop.old_start
        rel_end = op.old_char_start + sub_offset + cop.old_end
        if cop.old_start == cop.old_end:
            if cop.old_start == 0 and label_anchor is not None:
                point = label_anchor
            else:
                if cop.old_start == 0 and alignment.canonical_to_xml.get(canon_start) is None:
                    # No label was involved here, yet this exact insertion
                    # point is itself unmapped -- don't trust whatever
                    # relaxation `map_point` might find (it could resolve
                    # to a DIFFERENT, misleading anchor); fail safe.
                    return None
                mapped_point = alignment.map_point(canon_start)
                if mapped_point is None:
                    return None
                point = _point_from_map_point(mapped_point)
            hunk = Hunk(
                xml_start=point, xml_end=point, deleted_text="", inserted_text=cop.inserted_text
            )
        else:
            mapped_range = alignment.map_range(canon_start, canon_end)
            if mapped_range is None:
                return None
            xs, xe = mapped_range
            hunk = Hunk(
                xml_start=xs,
                xml_end=xe,
                deleted_text=_xml_delete_text(docx, xs, xe),
                inserted_text=cop.inserted_text,
            )
        placed.append(_PlacedOp(hunk, rel_start, rel_end))
        last_old_end = cop.old_end

    return placed, last_old_end == len(old_sub)


def _map_delete_paragraph_range(
    alignment: Alignment, cand: RedlineCandidate, op: ParagraphOp
) -> tuple[int, int, int] | None:
    """The raw (unsnapped) XML range for one `delete_paragraph` op's own
    body -- its evidenced auto-number label, if any, excluded (it has no
    XML counterpart to map anyway; the label text itself needs no
    separate handling since nothing is ever placed for it). Returns
    `(xs, xe, label_len)`, or `None` if unmappable. Shared by
    `_delete_paragraph_group_hunk` and `_coalesce_adjacent_deletes`'s own
    adjacency check, so both reason about the exact same raw range."""
    assert op.old_char_start is not None and op.old_char_end is not None
    old_para_text = (cand.clause_text or "")[op.old_char_start : op.old_char_end]
    old_abs_start = cand.clause_char_start + op.old_char_start  # type: ignore[operator]
    old_abs_end = cand.clause_char_start + op.old_char_end  # type: ignore[operator]

    label_len = _evidenced_label_len(alignment, old_abs_start, old_para_text)
    effective_start = old_abs_start + label_len

    mapped_range = alignment.map_range(effective_start, old_abs_end)
    if mapped_range is None:
        return None
    xs, xe = mapped_range
    return xs, xe, label_len


def _whitespace_only_gap(alignment: Alignment, lo: int, hi: int) -> bool:
    """True if every XML char in `[lo, hi)` is editable whitespace and
    none of them is a synthetic paragraph separator -- i.e. this span is
    NOT a real paragraph edge at all, just incidental whitespace sitting
    inside one single, continuous physical XML paragraph."""
    chars = alignment.xml_chars
    for i in range(lo, hi):
        if alignment._is_synthetic_separator(i):  # noqa: SLF001
            return False
        xc = chars[i]
        if not (xc.char.isspace() and xc.editable):
            return False
    return True


def _coalesce_adjacent_deletes(
    alignment: Alignment, cand: RedlineCandidate, deletes: list[ParagraphOp]
) -> list[list[ParagraphOp]]:
    """Groups consecutive `delete_paragraph` ops (already in document
    order) that actually share ONE single physical XML paragraph --
    nothing but editable whitespace, with no synthetic separator
    anywhere in it, between one's own raw mapped end and the next's own
    raw mapped start. Needed because `paragraph_diff` can split a
    physical XML paragraph into more than one CANONICAL paragraph with
    no real XML edge between them (a markdown table row, or a run-in
    sub-list item like "...the greater of" / "(i) the Fees..." sharing
    one unbroken sentence) -- treating each as its OWN independent
    whole-paragraph-style delete would leave that shared whitespace
    stranded in the document as its own accidental, un-deleted blank
    paragraph once both neighbours are gone. Coalescing them into a
    single combined delete (or, with an insert host, replace) range
    means that shared whitespace is swallowed by the one combined Hunk
    instead of surviving as a remnant."""
    groups: list[list[ParagraphOp]] = []
    prev_mapped: tuple[int, int, int] | None = None
    for d in deletes:
        mapped = _map_delete_paragraph_range(alignment, cand, d)
        merge = False
        if groups and mapped is not None and prev_mapped is not None:
            _, prev_xe, _ = prev_mapped
            d_xs, _, _ = mapped
            if prev_xe <= d_xs and _whitespace_only_gap(alignment, prev_xe, d_xs):
                merge = True
        groups[-1].append(d) if merge else groups.append([d])
        prev_mapped = mapped
    return groups


def _delete_paragraph_group_hunk(
    alignment: Alignment,
    docx: DocxDocument,
    cand: RedlineCandidate,
    group: list[ParagraphOp],
    inserted_text: str = "",
) -> _PlacedOp | None:
    """Builds ONE delete (or, with `inserted_text` set, replace)
    `_PlacedOp` spanning an entire coalesced group of `delete_paragraph`
    ops (see `_coalesce_adjacent_deletes`) -- a single Hunk from the
    first member's own raw mapped start to the last member's own raw
    mapped end (the shared whitespace BETWEEN members, if any, is
    already included by construction, never snapped independently). The
    group's two OUTER edges are then snapped outward over any further
    editable whitespace toward the TRUE XML paragraph boundary (see
    `_snap_forward_to_boundary`'s docstring); when the group's own
    leading member carries a label, BOTH outer edges must actually reach
    a genuine separator/edge this way, or this returns `None` --
    otherwise the number has no confirmed clean edge to disappear behind
    and a stray visible label could be left in the document. Without a
    label, an unreached side just keeps its original, un-extended (and
    still perfectly legal, non-whole) bound instead of failing
    outright."""
    first, last = group[0], group[-1]
    first_mapped = _map_delete_paragraph_range(alignment, cand, first)
    last_mapped = _map_delete_paragraph_range(alignment, cand, last)
    if first_mapped is None or last_mapped is None:
        return None
    xs, _, label_len = first_mapped
    _, xe, _ = last_mapped
    snapped_xs, found_start = _snap_backward_to_boundary(alignment, xs)
    snapped_xe, found_end = _snap_forward_to_boundary(alignment, xe)
    if label_len and not (found_start and found_end):
        return None
    hunk = Hunk(
        xml_start=snapped_xs,
        xml_end=snapped_xe,
        deleted_text=_xml_delete_text(docx, snapped_xs, snapped_xe),
        inserted_text=inserted_text,
    )
    assert first.old_char_start is not None and last.old_char_end is not None
    return _PlacedOp(hunk, first.old_char_start, last.old_char_end, label_len)


def _anchor_gap_inserts(
    alignment: Alignment,
    cand: RedlineCandidate,
    ops: list[ParagraphOp],
    start_i: int,
    end_i: int,
    inserts: list[ParagraphOp],
) -> _PlacedOp | None:
    """Anchors a gap of pure `insert_paragraph` ops (no `delete_paragraph`
    sibling in the same gap -- those are handled via a delete-as-host
    Hunk, or an anchor off the last delete's own end, instead -- see
    `_place_gap`) at the nearest surviving neighbour: prefers anchoring
    right BEFORE the next surviving (paired) paragraph's own start over
    anchoring right AFTER the previous one's end, since the writer clones
    whichever anchor paragraph's own style for a brand-new paragraph --
    anchoring at a heading's own end would clone the heading's style onto
    new body text.

    Either anchor must be confirmed, via `_snap_backward_to_boundary`/
    `_snap_forward_to_boundary`, to actually sit on a genuine XML
    paragraph edge on the side the NEW text's own newline faces -- a
    "following" anchor's inserted text ends in "\\n" and so needs a
    genuine edge BEHIND the anchor point (protecting whatever precedes
    it from running into the new text); a "preceding" anchor's inserted
    text starts with "\\n" and so needs a genuine edge AHEAD of it
    (protecting whatever follows). Without that confirmation, the new
    paragraph(s) could silently run on into real neighbouring text that
    happens to share one physical XML paragraph with the anchor (the
    same "(i) the Fees..." kind of run-in `paragraph_diff` can split
    into its own canonical paragraph with no real XML edge at all) --
    `None` in that case, rather than risk it."""
    combined_text = "\n".join(op.new_text or "" for op in inserts)

    following = ops[end_i] if end_i < len(ops) else None
    if following is not None and following.kind == "paired":
        assert following.old_char_start is not None
        abs_start = cand.clause_char_start + following.old_char_start  # type: ignore[operator]
        following_text = (cand.clause_text or "")[following.old_char_start : following.old_char_end]
        label_len = _evidenced_label_len(alignment, abs_start, following_text)
        mapped = alignment.map_point(abs_start)
        if mapped is None:
            return None
        point = mapped[0] if label_len else _point_from_map_point(mapped)
        _, found = _snap_backward_to_boundary(alignment, point)
        if not found:
            return None
        hunk = Hunk(
            xml_start=point, xml_end=point, deleted_text="", inserted_text=combined_text + "\n"
        )
        return _PlacedOp(hunk, following.old_char_start, following.old_char_start)

    preceding = ops[start_i - 1] if start_i > 0 else None
    if preceding is not None and preceding.kind == "paired":
        assert preceding.old_char_end is not None
        abs_end = cand.clause_char_start + preceding.old_char_end  # type: ignore[operator]
        mapped = alignment.map_point(abs_end)
        if mapped is None:
            return None
        point = _point_from_map_point(mapped)
        _, found = _snap_forward_to_boundary(alignment, point)
        if not found:
            return None
        hunk = Hunk(
            xml_start=point, xml_end=point, deleted_text="", inserted_text="\n" + combined_text
        )
        return _PlacedOp(hunk, preceding.old_char_end, preceding.old_char_end)

    return None


def _labeled_survivor_after(
    alignment: Alignment,
    cand: RedlineCandidate,
    ops: list[ParagraphOp],
    end_i: int,
    matched_label_old_indices: list[int],
    threshold_idx: int,
) -> bool:
    """Supports Case C in `_place_gap`: True when some numbered paragraph
    with `old_para_index > threshold_idx` genuinely survives the redline
    with its own label intact -- either a `paired` op later in the
    clause (in `ops[end_i:]`, i.e. AFTER this whole gap -- never the
    clause's own HEADING, which necessarily comes BEFORE the gap and is
    handled by Case A instead) that itself carries an evidenced label, or
    a same-label delete/insert pair THIS gap's own matching loop already
    resolved (`matched_label_old_indices`, the original delete's own
    `old_para_index`) whose position is itself greater than
    `threshold_idx`.

    `threshold_idx` is the caller's choice of "the earliest point after
    which a later paragraph's own numbering is at risk" -- Case C passes
    the FIRST of its own unmatched labeled deletes' own index (not the
    last), since a same-label match THIS gap's matching loop already
    resolved can sit BETWEEN two unmatched labeled deletes and is still
    at risk from the EARLIER one's own deletion, even though its own
    index is smaller than the LATER unmatched delete's.

    A labeled paragraph sitting AT OR BEFORE `threshold_idx` (the
    clause's heading, or an earlier already-placed paired paragraph) is
    never at risk from a deletion strictly after it -- Word's/
    LibreOffice's own live auto-numbering only shifts paragraphs that
    come after the one removed, never ones before it."""
    for idx in matched_label_old_indices:
        if idx > threshold_idx:
            return True
    for op in ops[end_i:]:
        if op.kind != "paired" or op.old_para_index is None:
            continue
        assert op.old_char_start is not None and op.old_char_end is not None
        old_text = (cand.clause_text or "")[op.old_char_start : op.old_char_end]
        abs_start = cand.clause_char_start + op.old_char_start  # type: ignore[operator]
        if _evidenced_label_len(alignment, abs_start, old_text):
            return True
    return False


def _heading_body_split_hunk(
    alignment: Alignment,
    docx: DocxDocument,
    cand: RedlineCandidate,
    d: ParagraphOp,
    ins: ParagraphOp,
) -> _PlacedOp | None:
    """Narrow fix for the run-in-clause heading/numbering-loss bug: a
    run-in clause (heading and first body sentence sharing one physical
    paragraph, e.g. "5. Service Levels. Supplier shall ...") whose body
    gets wholesale-rewritten while the heading stays verbatim can still
    score BELOW `paragraph_diff._SIMILARITY_THRESHOLD` against the old
    paragraph (the body dominates the token-similarity metric), producing
    a `delete_paragraph` + `insert_paragraph` pair instead of a `paired`
    op. Without this, that single delete becomes a whole-paragraph
    replace host (`_delete_paragraph_group_hunk`), and
    `docx_writer._apply_delete_or_replace` picks the inserted text's
    formatting from whichever deleted run contributed the MOST
    characters -- the long body run, not the short heading run -- so the
    heading, though textually unchanged, loses its own formatting (e.g.
    bold) and gets tracked as a change.

    Returns a `_PlacedOp` for a PARTIAL replace spanning only the body
    (starting right after `cand.heading_text` + its own separator,
    through to the paragraph's true end) when ALL of the following hold,
    leaving the heading's own run completely untouched:

    - `cand.heading_text` is set (a real, non-empty literal prefix of
      this clause's text).
    - `d`/`ins` are paragraph index 0 on both sides -- only the clause's
      own first (heading) paragraph is ever a candidate; a later body
      paragraph that happens to start with the same words is not.
    - `d`'s own old paragraph text carries NO evidenced auto-number label
      (`_evidenced_label_len` == 0) -- a genuine `w:numPr`-backed heading
      is already handled correctly by the Case A-C logic above this
      function's own call site; this function is for the OTHER case,
      where the heading is just literal text with no XML counterpart of
      its own beyond ordinary runs.
    - Both the old and new paragraph text literally start with
      `heading_text`, followed by the EXACT SAME separator (reusing
      `targeting._derive_separator`, verified against the real text
      rather than trusted blindly -- see that helper's own fallback-to-
      `" "` behaviour when no real separator is present).
    - Both sides have a genuinely non-empty body after that prefix (a
      heading-only paragraph -- the `msa_styled` shape, heading in its
      own paragraph -- has nothing to split off and must fall through
      unchanged).

    Returns `None` (the caller falls through to today's existing
    whole-paragraph-replace-host path) on any other shape, including: a
    changed/extended heading, a body that itself happens to look
    label-shaped (the resulting partial hunk's own `label_len` would be
    nonzero -- too risky to special-case further here), or a resulting
    range that turns out to straddle a synthetic paragraph separator
    (should not happen for a genuine single-physical-paragraph run-in
    clause, but checked defensively since `_validate_hunk` only accepts
    a separator inside a non-whole span when the whole span is itself
    whole-paragraph, which this partial hunk by construction is not)."""
    heading = cand.heading_text
    if not isinstance(heading, str) or not heading:
        return None
    if d.old_para_index != 0 or ins.new_para_index != 0:
        return None
    assert d.old_char_start is not None and d.old_char_end is not None
    old_text = (cand.clause_text or "")[d.old_char_start : d.old_char_end]
    new_text = ins.new_text or ""
    if not old_text.startswith(heading) or not new_text.startswith(heading):
        return None

    d_abs_start = cand.clause_char_start + d.old_char_start  # type: ignore[operator]
    if _evidenced_label_len(alignment, d_abs_start, old_text):
        return None  # a genuine auto-number label -- handled by Cases A-C instead

    sep_old = _derive_separator(heading, old_text)
    sep_new = _derive_separator(heading, new_text)
    if sep_old != sep_new:
        return None
    # `_derive_separator` falls back to a sentinel `" "` when its own
    # regex match is empty -- verify the returned separator is actually
    # present verbatim, rather than trusting that fallback blindly.
    if not old_text[len(heading) :].startswith(sep_old):
        return None
    if not new_text[len(heading) :].startswith(sep_new):
        return None

    prefix_len = len(heading) + len(sep_old)
    old_body = old_text[prefix_len:]
    new_body = new_text[prefix_len:]
    if not old_body or not new_body:
        return None  # heading-only paragraph -- nothing to split off

    shifted = ParagraphOp(
        kind=d.kind,
        old_para_index=d.old_para_index,
        new_para_index=d.new_para_index,
        old_char_start=d.old_char_start + prefix_len,
        old_char_end=d.old_char_end,
        new_text=None,
    )
    placed = _delete_paragraph_group_hunk(alignment, docx, cand, [shifted], new_body)
    if placed is None:
        return None
    if placed.label_len:
        # The body itself happens to look label-shaped -- out of scope for
        # this narrow fix; fall through to the existing host-replace path.
        return None
    xs, xe = placed.hunk.xml_start, placed.hunk.xml_end
    for xi in range(xs, xe):
        if alignment._is_synthetic_separator(xi):  # noqa: SLF001
            return None
    return placed


def _place_gap(
    docx: DocxDocument,
    alignment: Alignment,
    cand: RedlineCandidate,
    ops: list[ParagraphOp],
    start_i: int,
    end_i: int,
    deletes: list[ParagraphOp],
    inserts: list[ParagraphOp],
) -> list[_PlacedOp] | None:
    """A maximal contiguous run of `delete_paragraph`/`insert_paragraph`
    ops between two paired paragraphs (or a clause edge).

    First, a labeled delete is matched against any insert carrying the
    IDENTICAL label (e.g. "(a) old text" deleted alongside an inserted
    "(a) new text") and converted into a genuine `paired` op -- this
    reuses the real auto-numbered paragraph (and its own `w:numPr`) as
    the edit target, exactly like an ordinary in-place edit, instead of
    deleting the numbered paragraph outright and inserting a literal
    "(a) ..." paragraph with no numbering (which would also misnumber
    every following auto-numbered item).

    Remaining deletes always become their own whole-paragraph delete
    Hunks; when inserts are ALSO still present, one delete is chosen as a
    "host" -- a single whole-paragraph REPLACE Hunk whose `inserted_text`
    is every insert's text joined by a single "\\n" with NO leading "\\n"
    (so the first new paragraph's text fills the host's own surviving
    paragraph mark inline, instead of leaving it an orphaned blank
    paragraph with the new text pushed into separate paragraphs after
    it). If every remaining delete is an evidenced auto-number heading
    (no safe host), the inserts anchor right after the LAST delete's own
    mapped end instead -- cloning that deleted paragraph's own body
    style, never a preceding heading's.

    AFTER that same-label matching, any labeled delete still left over
    is additionally run through Cases A-C below (scoped only to the
    labeled subset of `deletes`/unlabeled subset of `inserts` -- the
    confirmed numbering-shift bug: an unmatched labeled delete silently
    disappears from its own live auto-numbered list, shifting every
    LATER member of that list down by one):

    - Case A: the clause's own numbered HEADING paragraph (its first
      paragraph) is one of the labeled deletes -- refuse the whole
      redline (appendix) rather than guess which, if any, insert should
      inherit the heading's own identity. Checked unconditionally,
      whether or not an insert is present in THIS gap, UNLESS the
      clause is being wholly deleted (every op in it is a plain delete).
    - Case B: the remaining labeled-delete count equals the remaining
      unlabeled-insert count -- pair them up in order and edit each
      existing numbered paragraph's body text in place (via
      `_delete_paragraph_group_hunk`), preserving its own original
      label untouched.
    - Case C: the counts are unequal -- refuse (appendix) UNLESS no
      labeled paragraph later than the first of these labeled deletes
      genuinely survives the redline untouched (that "nothing survives"
      shape is Case D, below, unchanged).
    - Case D: everything else (a pure deletion with no insert at all, a
      true whole-clause deletion, or an unequal-count gap where nothing
      numbered survives after it) -- the ORIGINAL, unchanged behaviour
      continues below."""
    placed: list[_PlacedOp] = []
    remaining_deletes: list[ParagraphOp] = []
    remaining_inserts = list(inserts)
    matched_label_old_indices: list[int] = []

    for d in deletes:
        assert d.old_char_start is not None and d.old_char_end is not None
        d_text = (cand.clause_text or "")[d.old_char_start : d.old_char_end]
        d_abs_start = cand.clause_char_start + d.old_char_start  # type: ignore[operator]
        d_label_len = _evidenced_label_len(alignment, d_abs_start, d_text)
        matched_idx: int | None = None
        if d_label_len:
            d_label = d_text[:d_label_len].strip().lower()
            for idx, ins in enumerate(remaining_inserts):
                ins_text = ins.new_text or ""
                ins_m = _LABEL_RE.match(ins_text)
                if ins_m is None or ins_m.end() == 0:
                    continue
                if ins_text[: ins_m.end()].strip().lower() == d_label:
                    matched_idx = idx
                    break
        if matched_idx is not None:
            matched_insert = remaining_inserts.pop(matched_idx)
            synthetic = ParagraphOp(
                kind="paired",
                old_para_index=d.old_para_index,
                new_para_index=matched_insert.new_para_index,
                old_char_start=d.old_char_start,
                old_char_end=d.old_char_end,
                new_text=matched_insert.new_text,
            )
            result = _place_paired_paragraph(docx, alignment, cand, synthetic)
            if result is None or not result[0]:
                return None
            placed.extend(result[0])
            assert d.old_para_index is not None
            matched_label_old_indices.append(d.old_para_index)
            continue
        remaining_deletes.append(d)

    deletes, inserts = remaining_deletes, remaining_inserts

    if deletes:
        # Cases A-C: a labeled delete left unmatched against an insert
        # once same-label matching (above) is done -- the confirmed
        # numbering-shift bug (see `_place_gap`'s own docstring addendum
        # above). Deliberately scoped to the LABELED subset of `deletes`
        # only, never requiring the WHOLE gap to be pure one way or the
        # other -- a mixed gap (one labeled delete with no safe
        # correspondence alongside an ordinary unlabeled body delete,
        # say) still needs Cases A-C applied to its labeled members,
        # leaving whatever's left for the existing (Case D) logic below.
        groups = _coalesce_adjacent_deletes(alignment, cand, deletes)

        def _group_leading_label_len(group: list[ParagraphOp]) -> int:
            leading = group[0]
            assert leading.old_char_start is not None and leading.old_char_end is not None
            d_text = (cand.clause_text or "")[leading.old_char_start : leading.old_char_end]
            d_abs_start = cand.clause_char_start + leading.old_char_start  # type: ignore[operator]
            return _evidenced_label_len(alignment, d_abs_start, d_text)

        labeled_groups = [g for g in groups if _group_leading_label_len(g) > 0]
        unlabeled_inserts = [
            ins for ins in inserts if not _insert_looks_labeled(ins.new_text or "")
        ]

        # The ONE safe exception to Case A below: a clause consisting of
        # EXACTLY one paragraph (it IS the heading, no sub-clauses of
        # its own to protect) being swapped 1:1 for unlabeled
        # replacement text -- the routine `toggle_fallback`/
        # `jump_to_rung` fallback-switch shape this whole fix exists to
        # cover, not a rare edge case. With no surviving sibling at risk
        # at all, this is exactly Case B's own in-place-edit mechanism
        # (preserve the original label, e.g. "5.", on the new text)
        # rather than a redline that must be refused.
        total_old_paras = 1 + max(
            (op.old_para_index for op in ops if op.old_para_index is not None), default=-1
        )
        single_paragraph_clean_swap = (
            total_old_paras == 1 and len(labeled_groups) == 1 and len(unlabeled_inserts) == 1
        )

        # Case A: the clause's own numbered HEADING paragraph (its first
        # paragraph) is among the labeled deletes -- refuse the whole
        # redline outright (appendix fallback) rather than guess which,
        # if any, of the inserted paragraphs should inherit the
        # heading's own identity. Checked UNCONDITIONALLY on every
        # labeled delete (not just when an insert is also present in
        # THIS gap) -- a heading deleted alone, with its own body
        # surviving elsewhere as a `paired` paragraph (similar enough to
        # pair directly, rather than needing its own insert here), is
        # exactly as dangerous: the heading's own number still vanishes
        # from the live numbered list while the clause conceptually
        # still exists. The other safe exception is a TRUE whole-clause
        # deletion -- every single op in the clause is itself a plain
        # `delete_paragraph` with nothing paired/inserted anywhere at
        # all -- where the clause (and its heading) is genuinely,
        # entirely gone and the following same-level clause correctly
        # inheriting one lower number IS the right Word behaviour; that
        # shape is Case D, below, unchanged.
        clause_wholly_deleted = all(op.kind == "delete_paragraph" for op in ops)
        heading_in_labeled = any(g[0].old_para_index == 0 for g in labeled_groups)
        if heading_in_labeled and not clause_wholly_deleted and not single_paragraph_clean_swap:
            return None

        if labeled_groups and unlabeled_inserts and len(labeled_groups) == len(unlabeled_inserts):
            # Case B: equal counts -- pair each labeled delete group, in
            # order, with an unlabeled insert, and edit the existing
            # numbered paragraph's body text IN PLACE (the same
            # mechanism `_delete_paragraph_group_hunk` already uses for
            # a plain delete, just with the new text filled in as its
            # replacement instead of left empty). This preserves every
            # paragraph's own original label (and `w:numPr`) untouched
            # -- the exported document shows the ORIGINAL label on a
            # paragraph whose approved text has no label of its own,
            # the deliberate, documented trade-off for this case. Also
            # covers `single_paragraph_clean_swap` above (the exact same
            # mechanism, just a single pair).
            case_b_placed: list[_PlacedOp] = []
            for group, ins in zip(labeled_groups, unlabeled_inserts, strict=True):
                p = _delete_paragraph_group_hunk(alignment, docx, cand, group, ins.new_text or "")
                if p is None:
                    return None
                case_b_placed.append(p)
            placed.extend(case_b_placed)

            # Drop only what Case B actually consumed -- any leftover
            # (an unlabeled delete that wasn't part of `labeled_groups`,
            # or a labeled insert that wasn't part of `unlabeled_
            # inserts`) falls through to the existing Case D logic
            # below, unaffected.
            consumed_delete_ids = {id(d) for g in labeled_groups for d in g}
            consumed_insert_ids = {id(ins) for ins in unlabeled_inserts}
            deletes = [d for d in deletes if id(d) not in consumed_delete_ids]
            inserts = [ins for ins in inserts if id(ins) not in consumed_insert_ids]
            labeled_groups = []  # fully consumed by construction (equal counts)

        # Case C: a labeled delete is STILL left over (either the counts
        # were unequal to begin with, or -- the "near-miss label" shape
        # -- an insert exists in this gap but its OWN label doesn't
        # EXACTLY match any remaining delete's, so it was never counted
        # as "unlabeled" and never paired by Case B either) -- ambiguous
        # whenever ANY insert at all remains in this gap (labeled or
        # not: a near-miss label like "1.1 Uptime..." against a real
        # "1.1." is just as dangerous as no label at all, since it still
        # silently reproduces the exact same bug), UNLESS no labeled
        # paragraph anywhere LATER than the FIRST of these labeled
        # deletes actually survives untouched -- that "nothing
        # survives" shape is Case D, handled by the unchanged logic
        # below instead. A PURE deletion with NO insert in this gap at
        # all is deliberately left OUT of this check (`inserts`, not
        # `unlabeled_inserts`, gates it, but it still requires `inserts`
        # itself to be non-empty) -- that shape stays exactly Case D,
        # unchanged, same as before this widening.
        if labeled_groups and inserts:
            # Deliberately the FIRST labeled delete's own position, not
            # the last: a same-label match THIS gap's own matching loop
            # already resolved (`matched_label_old_indices`) can sit
            # BETWEEN two unmatched labeled deletes (e.g. "1.1."/"1.3."
            # deleted with no clean correspondence while "1.2." was
            # cleanly matched and kept in place) -- that in-between
            # survivor is still at risk from "1.1."'s own deletion
            # shifting it, even though its own index is smaller than
            # "1.3."'s.
            first_idx = min(g[0].old_para_index for g in labeled_groups)
            if _labeled_survivor_after(
                alignment, cand, ops, end_i, matched_label_old_indices, first_idx
            ):
                return None
            # else: fall through to Case D (original, unchanged logic)
            # with `deletes`/`inserts` UNCHANGED (apart from whatever
            # Case B already consumed above).

    if deletes and inserts:
        # Narrow fix (see `_heading_body_split_hunk`'s own docstring):
        # exactly one remaining delete/insert pair, at this clause's own
        # heading paragraph, where the heading text survives verbatim --
        # split off just the body as a partial replace instead of using
        # the whole delete as a whole-paragraph replace host (which would
        # re-track the untouched heading and lose its own formatting).
        # `not placed` excludes a larger gap already partly consumed by
        # the same-label matching/Case B logic above.
        if len(deletes) == 1 and len(inserts) == 1 and not placed:
            split = _heading_body_split_hunk(alignment, docx, cand, deletes[0], inserts[0])
            if split is not None:
                placed.append(split)
                return placed

        groups = _coalesce_adjacent_deletes(alignment, cand, deletes)
        host_group_idx = -1
        for idx, group in enumerate(groups):
            leading = group[0]
            assert leading.old_char_start is not None
            d_text = (cand.clause_text or "")[leading.old_char_start : leading.old_char_end]
            d_abs_start = cand.clause_char_start + leading.old_char_start  # type: ignore[operator]
            if _evidenced_label_len(alignment, d_abs_start, d_text) == 0:
                host_group_idx = idx
                break
        if host_group_idx >= 0:
            combined_text = "\n".join(op.new_text or "" for op in inserts)
            host_placed = _delete_paragraph_group_hunk(
                alignment, docx, cand, groups[host_group_idx], combined_text
            )
            if host_placed is None:
                return None
            if "\n" in combined_text:
                # The host now holds MULTIPLE new paragraphs -- its own
                # end must land on a genuine XML paragraph edge, or the
                # last one could run straight into whatever real text
                # happens to follow in the same physical XML paragraph.
                _, found_end = _snap_forward_to_boundary(alignment, host_placed.hunk.xml_end)
                if not found_end:
                    return None
            placed.append(host_placed)
            for idx, group in enumerate(groups):
                if idx == host_group_idx:
                    continue
                p = _delete_paragraph_group_hunk(alignment, docx, cand, group)
                if p is None:
                    return None
                placed.append(p)
            return placed

        # Every remaining group is an evidenced auto-number heading with
        # no matching-label insert -- never use one as a host.
        delete_placed: list[_PlacedOp] = []
        for group in groups:
            p = _delete_paragraph_group_hunk(alignment, docx, cand, group)
            if p is None:
                return None
            delete_placed.append(p)
        placed.extend(delete_placed)
        combined_text = "\n".join(op.new_text or "" for op in inserts)
        anchor_point = delete_placed[-1].hunk.xml_end
        anchor_rel = delete_placed[-1].old_end
        insert_hunk = Hunk(
            xml_start=anchor_point,
            xml_end=anchor_point,
            deleted_text="",
            inserted_text="\n" + combined_text,
        )
        placed.append(_PlacedOp(insert_hunk, anchor_rel, anchor_rel))
        return placed

    if deletes:
        for group in _coalesce_adjacent_deletes(alignment, cand, deletes):
            p = _delete_paragraph_group_hunk(alignment, docx, cand, group)
            if p is None:
                return None
            placed.append(p)
        return placed

    if inserts:
        p = _anchor_gap_inserts(alignment, cand, ops, start_i, end_i, inserts)
        if p is None:
            return None
        placed.append(p)
        return placed

    return placed


def _nearest_mapped_xml_insertion_window(alignment: Alignment, abs_offset: int) -> tuple[int, int]:
    """Supports part (c) of `_verify_reconstruction`: returns the window
    of XML INSERTION POINTS (not char positions) legally consistent with
    a pure-insertion hunk claiming to sit at `abs_offset` (a whole
    -document canonical offset) -- `(lo, hi)`, both ends inclusive.

    Finds the nearest canonical chars, walking outward from `abs_offset`,
    that are BOTH non-whitespace AND actually mapped -- i.e. exactly the
    "left"/"right" anchor `Alignment.map_point` itself would walk to
    (skipping an entire whitespace run, mapped or not, rather than
    stopping at the nearest individually-mapped whitespace char a char
    or two away, which would wrongly narrow the window for an ordinary
    insertion sitting inside a multi-space/blank-line gap), and ALSO
    skipping past any further unmapped non-whitespace content on the way
    (an evidenced auto-number label has no XML counterpart at all, so
    the real anchor for an insertion right at/after one is necessarily
    further out).

    The left char's own mapped XML index is only ever a valid insertion
    point AFTER it (`left_xml + 1`), never AT it (`left_xml` itself is
    INSIDE that char, same as `map_point`'s own "after" convention via
    `_point_from_map_point`); the right char's mapped XML index IS
    itself a valid insertion point (immediately before it, same as
    `map_point`'s "before" convention) -- so the window is
    `[left_xml + 1, right_xml]`, not `[left_xml, right_xml]`.

    The "right" walk starts AT `abs_offset` itself (not `abs_offset + 1`)
    so an insertion point sitting exactly on an unmapped label's own
    first char correctly treats that label as part of the gap to skip,
    not as "nothing maps starting here". Falls back to the document edge
    (`0`/`len(xml_chars)`) on either side when no such char exists."""
    canonical_text = alignment.canonical_text
    n = len(canonical_text)

    i = abs_offset - 1
    left_point: int | None = None
    while i >= 0:
        if not canonical_text[i].isspace():
            xi = alignment.canonical_to_xml.get(i)
            if xi is not None:
                left_point = xi + 1
                break
        i -= 1
    if left_point is None:
        left_point = 0

    j = abs_offset
    right_point: int | None = None
    while j < n:
        if not canonical_text[j].isspace():
            xi = alignment.canonical_to_xml.get(j)
            if xi is not None:
                right_point = xi
                break
        j += 1
    if right_point is None:
        right_point = len(alignment.xml_chars)

    return left_point, right_point


def _verify_reconstruction(
    placed: list[_PlacedOp],
    clause_text: str,
    replacement_text: str,
    alignment: Alignment,
    clause_char_start: int,
) -> bool:
    """Blocking correctness gate (export task's Fix 2, step 3): checks the
    REAL `Hunk`s actually built for this redline -- never a separately
    -recomputed copy of what their text "should" be -- against three
    independent properties:

    (a) Each non-insertion hunk's own `deleted_text` equals its canonical
    slice (the evidenced auto-number label, if any, excluded), under
    `Alignment`'s own `_normalize_for_align` fold-and-collapse (curly
    quotes, whitespace runs) and a final `.strip()`.

    (b) Splicing every hunk's own `inserted_text` into `clause_text` at
    its own clause-relative range reconstructs `replacement_text`, under
    a normalization that ignores paragraph-break STYLE ("\\n\\n" vs
    "\\n", already an accepted normalization elsewhere in this codebase,
    via the shared `diff_paragraphs` paragraph splitter) and leading
    /trailing whitespace per paragraph.

    (c) For a PURE INSERTION hunk (`xml_start == xml_end`, nothing
    deleted) -- the one case (a) says nothing about, since there is no
    `deleted_text` to cross-check -- its `xml_start` actually sits where
    it claims to, in the real XML document: inside the window of XML
    insertion points legally consistent with its own clause-relative
    `old_start` (`_nearest_mapped_xml_insertion_window`). Without this, a
    bug anywhere upstream could hand back a `Hunk` with exactly the
    right `inserted_text` but an `xml_start` pointing at a completely
    different part of the document, and (b)'s purely canonical-side
    splice would never notice -- only `alignment` can.

    On any mismatch, the whole redline goes to the appendix instead of
    being placed."""
    for p in placed:
        if p.hunk.xml_start == p.hunk.xml_end:
            abs_offset = clause_char_start + p.old_start
            lo, hi = _nearest_mapped_xml_insertion_window(alignment, abs_offset)
            if not (lo <= p.hunk.xml_start <= hi):
                return False
            continue  # pure insertion -- nothing was deleted
        canon_slice = clause_text[p.old_start + p.label_len : p.old_end]
        norm_deleted, _ = _normalize_for_align(p.hunk.deleted_text)
        norm_canon, _ = _normalize_for_align(canon_slice)
        if norm_deleted.strip() != norm_canon.strip():
            return False

    # Splices in ASCENDING order, concatenating "the untouched gap before
    # this op" + "its own new text" -- deliberately NOT an in-place
    # descending-order list mutation (the usual trick for applying
    # several non-overlapping edits without invalidating not-yet
    # -processed offsets): a zero-width insert and a ranged op can
    # legitimately share the exact same `old_start` (e.g. a paragraph
    # inserted right before another paragraph that itself starts at char
    # 0), and sorting ascending by `(old_start, old_end)` resolves that
    # tie correctly (the zero-width op, with the smaller `old_end`, is
    # naturally emitted first) in a way an in-place splice's index
    # bookkeeping cannot without extra care.
    ordered = sorted(placed, key=lambda p: (p.old_start, p.old_end))
    out: list[str] = []
    cursor = 0
    for p in ordered:
        if p.old_start < cursor:
            return False  # overlapping ops -- a construction bug
        out.append(clause_text[cursor : p.old_start])
        out.append(p.hunk.inserted_text)
        cursor = max(cursor, p.old_end)
    out.append(clause_text[cursor:])
    spliced = "".join(out)

    spliced_paras = split_paragraphs(spliced)
    expected_paras = split_paragraphs(replacement_text)
    return spliced_paras == expected_paras


def _place_ordinary_redline(
    docx: DocxDocument, alignment: Alignment, cand: RedlineCandidate
) -> list[Hunk] | None:
    """Paragraph-aware replacement for the old flat `diff(clause_text,
    replacement_text, mode="word")` call: pairs paragraphs first (`diff_
    paragraphs`), then diffs/maps each paired paragraph's own sub-span,
    builds clean whole-paragraph Hunks for delete/insert paragraph ops,
    and merges a paired paragraph's own trailing edit with an immediately
    -following insert when they share the same paragraph boundary. Runs
    the reconstruction-verification gate before returning. `None` on any
    failure -- the whole redline goes to the appendix."""
    old_text = cand.clause_text or ""
    new_text = cand.replacement_text or ""
    ops = diff_paragraphs(old_text, new_text)
    if not ops:
        return None

    placed: list[_PlacedOp] = []
    i = 0
    n = len(ops)
    while i < n:
        op = ops[i]
        if op.kind == "paired":
            result = _place_paired_paragraph(docx, alignment, cand, op)
            if result is None:
                return None
            para_placed, tail_reaches_end = result

            j = i + 1
            trailing_inserts: list[ParagraphOp] = []
            while j < n and ops[j].kind == "insert_paragraph":
                trailing_inserts.append(ops[j])
                j += 1

            if trailing_inserts and tail_reaches_end and para_placed:
                merged_new_text = "\n".join(t.new_text or "" for t in trailing_inserts)
                last = para_placed[-1]
                snapped_end, found_end = _snap_forward_to_boundary(alignment, last.hunk.xml_end)
                if not found_end:
                    # The merged text's own end has no confirmed genuine
                    # XML paragraph edge to land on -- it could run on
                    # into whatever real text happens to follow in the
                    # same physical XML paragraph.
                    return None
                merged_hunk = Hunk(
                    xml_start=last.hunk.xml_start,
                    xml_end=snapped_end,
                    deleted_text=_xml_delete_text(docx, last.hunk.xml_start, snapped_end),
                    inserted_text=last.hunk.inserted_text + "\n" + merged_new_text,
                )
                para_placed[-1] = _PlacedOp(
                    merged_hunk, last.old_start, last.old_end, last.label_len
                )
                placed.extend(para_placed)
                i = j
                continue

            placed.extend(para_placed)
            i += 1
            continue

        j = i
        deletes: list[ParagraphOp] = []
        inserts: list[ParagraphOp] = []
        while j < n and ops[j].kind in ("delete_paragraph", "insert_paragraph"):
            (deletes if ops[j].kind == "delete_paragraph" else inserts).append(ops[j])
            j += 1

        gap_placed = _place_gap(docx, alignment, cand, ops, i, j, deletes, inserts)
        if gap_placed is None:
            return None
        placed.extend(gap_placed)
        i = j

    if not placed:
        return None
    if not _verify_reconstruction(
        placed, old_text, new_text, alignment, cand.clause_char_start or 0
    ):
        return None
    # Drop any pure bookkeeping no-op (zero-width, nothing inserted or
    # deleted) AFTER verification -- `_place_paired_paragraph`'s own
    # label-restore path adds exactly one of these for a paragraph whose
    # label was dropped but which otherwise has NO real word-level
    # change at all (needed so `_verify_reconstruction`'s canonical
    # splice above correctly drops the label too, matching a
    # `replacement_text` that never mentions one) -- but it must never
    # reach the writer, which would otherwise emit a real, empty
    # `<w:ins><w:r><w:t/></w:r></w:ins>` with no actual text content for
    # a paragraph this redline never genuinely touches.
    hunks = [
        p.hunk
        for p in placed
        if p.hunk.xml_start != p.hunk.xml_end or p.hunk.deleted_text or p.hunk.inserted_text
    ]
    if not hunks:
        # Every placed op was a pure bookkeeping no-op (e.g. a redline
        # whose only visible effect was dropping auto-number labels that
        # were never real XML content, with no other wording change
        # anywhere in the clause) -- there is genuinely nothing to show
        # in the document. Treat this the same as "nothing placed".
        return None
    return hunks


def place_candidates(
    docx: DocxDocument, alignment: Alignment, candidates: list[RedlineCandidate]
) -> PlacementResult:
    edits: list[RedlineEdit] = []
    appendix: list[AppendixItem] = []

    # Per-redline computed hunks (for accepted, non-rejected candidates
    # only -- a rejected redline never places anything). `None` for a
    # redline that already failed to map at all (sent straight to the
    # appendix list above) so it never enters the overlap check.
    pending: dict[uuid.UUID, tuple[RedlineCandidate, list[Hunk]]] = {}

    for cand in candidates:
        if cand.status == "rejected":
            continue  # nothing placed or appendixed for a rejected redline

        if cand.unresolved:
            appendix.append(
                AppendixItem(
                    redline_id=cand.redline_id, label=cand.label, proposed_text=cand.proposed_text
                )
            )
            continue

        if cand.is_insertion:
            offset = (
                cand.anchor_char_start
                if cand.anchor_kind == "before_signature_block"
                else cand.anchor_char_end
            )
            mapped = alignment.map_point(offset) if offset is not None else None
            if mapped is None:
                appendix.append(
                    AppendixItem(
                        redline_id=cand.redline_id,
                        label=cand.label,
                        proposed_text=cand.proposed_text,
                    )
                )
                continue
            idx, side = mapped
            point = _point_from_map_point(mapped)
            text = f"\n{cand.proposed_text}" if side == "after" else f"{cand.proposed_text}\n"
            hunk = Hunk(xml_start=point, xml_end=point, deleted_text="", inserted_text=text)
            pending[cand.redline_id] = (cand, [hunk])
            continue

        # Ordinary accepted redline: sanity guard against the stored
        # tracked_changes, then a FRESH diff -- never trust the stored
        # column for placement, only as a defensive cross-check.
        reconstructed = _reconstructed_old_text(cand.stored_tracked_changes)
        if cand.stored_tracked_changes and reconstructed != cand.clause_text:
            appendix.append(
                AppendixItem(
                    redline_id=cand.redline_id, label=cand.label, proposed_text=cand.proposed_text
                )
            )
            continue

        # Ordinary accepted redline: paragraph-aware hunk building (see
        # `_place_ordinary_redline`'s own docstring). Returns `None` for
        # any failure along the way -- unmappable op, genuinely-differing
        # auto-number label, or a failed reconstruction-verification gate
        # -- in which case the WHOLE redline goes to the appendix, never a
        # partial placement.
        hunks = _place_ordinary_redline(docx, alignment, cand)
        if not hunks:
            appendix.append(
                AppendixItem(
                    redline_id=cand.redline_id, label=cand.label, proposed_text=cand.proposed_text
                )
            )
            continue

        pending[cand.redline_id] = (cand, hunks)

    # Cross-redline overlap check, over every candidate's mapped ranges
    # together -- not incrementally against "already selected".
    ids = list(pending.keys())
    overlap_ids: set[uuid.UUID] = set()
    for i, id_a in enumerate(ids):
        hunks_a = pending[id_a][1]
        ranges_a = [(h.xml_start, h.xml_end) for h in hunks_a]
        for id_b in ids[i + 1 :]:
            hunks_b = pending[id_b][1]
            ranges_b = [(h.xml_start, h.xml_end) for h in hunks_b]
            if any(_half_open_overlap(ra, rb) for ra in ranges_a for rb in ranges_b):
                overlap_ids.add(id_a)
                overlap_ids.add(id_b)
                continue

            cand_a, cand_b = pending[id_a][0], pending[id_b][0]
            if (
                not cand_a.is_insertion
                and not cand_b.is_insertion
                and cand_a.clause_char_start is not None
                and cand_a.clause_char_end is not None
                and cand_b.clause_char_start is not None
                and cand_b.clause_char_end is not None
                and _clause_ranges_nested(
                    (cand_a.clause_char_start, cand_a.clause_char_end),
                    (cand_b.clause_char_start, cand_b.clause_char_end),
                )
            ):
                overlap_ids.add(id_a)
                overlap_ids.add(id_b)

    for redline_id, (cand, hunks) in pending.items():
        if redline_id in overlap_ids:
            appendix.append(
                AppendixItem(
                    redline_id=redline_id, label=cand.label, proposed_text=cand.proposed_text
                )
            )
            continue
        edits.append(
            RedlineEdit(
                redline_id=redline_id,
                label=cand.label,
                hunks=hunks,
                proposed_text=cand.proposed_text,
            )
        )

    return PlacementResult(edits=edits, appendix=appendix)
