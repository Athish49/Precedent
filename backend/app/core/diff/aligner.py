"""Clause aligner: match old and new clause lists by stable clause_id.

Robust to insert, delete, and reorder operations. A clause that moves
position but retains its clause_id is matched — not treated as delete+insert.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Literal


@dataclass
class Clause:
    """Minimal clause representation used by the diff engine."""

    clause_id: str
    text: str


@dataclass
class AlignedPair:
    """One aligned slot produced by :func:`align`."""

    old: Clause | None
    new: Clause | None
    change: Literal["unchanged", "modified", "inserted", "deleted"]


def align(old_clauses: list[Clause], new_clauses: list[Clause]) -> list[AlignedPair]:
    """Align *old_clauses* and *new_clauses* by ``clause_id``.

    Matching strategy
    -----------------
    1. Build an index of old clauses keyed by ``clause_id``.
    2. Walk *new_clauses* in order:
       - If a matching old clause exists, emit ``"unchanged"`` or ``"modified"``.
       - Otherwise emit ``"inserted"``.
    3. Any old clause whose id was never consumed is emitted as ``"deleted"``.

    Deleted clauses are appended after all matched/inserted clauses so the
    output stays deterministic regardless of where deletions occurred.

    Parameters
    ----------
    old_clauses:
        Clauses from the prior version of the document.
    new_clauses:
        Clauses from the new version of the document.

    Returns
    -------
    list[AlignedPair]
        One entry per unique clause, in new-document order (deletions last).
    """
    old_index: dict[str, Clause] = {c.clause_id: c for c in old_clauses}
    consumed: set[str] = set()

    pairs: list[AlignedPair] = []

    for new_clause in new_clauses:
        cid = new_clause.clause_id
        if cid in old_index:
            old_clause = old_index[cid]
            consumed.add(cid)
            change: Literal["unchanged", "modified"] = (
                "unchanged" if old_clause.text == new_clause.text else "modified"
            )
            pairs.append(AlignedPair(old=old_clause, new=new_clause, change=change))
        else:
            pairs.append(AlignedPair(old=None, new=new_clause, change="inserted"))

    # Emit deletions in the original order for determinism.
    for old_clause in old_clauses:
        if old_clause.clause_id not in consumed:
            pairs.append(AlignedPair(old=old_clause, new=None, change="deleted"))

    return pairs


# ---------------------------------------------------------------------------
# §R2 redesign (task 9.1): keyed on the DB's stable `clause_key`, not the
# positional `clause_id` the legacy `Clause`/`align` above use. This is a
# new, separate API (`ClauseNode`/`AlignedClause`/`align_by_key`) rather than
# a breaking change to `align` itself, because `align`'s old flat
# clause_id/text contract still has real callers in
# tests/unit/test_diff.py and tests/integration/test_determinism.py that
# this task does not own and must not touch. Those tests now cover
# production-dead code (nothing outside this module calls `align` any more)
# -- see task 9.1's handback report for that observation; deleting
# `align`/`Clause`/`AlignedPair` and their tests is left to the owner.

ChangeKind = Literal["unchanged", "modified", "inserted", "deleted", "moved"]

# Minimal, deliberately conservative text normalisation for the
# "unchanged" text comparison: Unicode NFKC + curly-quote/dash folding +
# whitespace collapsing. This is NOT `clause_matching.normalize_text` --
# that function also strips leading numbering labels and folds
# cross-references to a placeholder, which is the right thing for fuzzy
# *identity* matching but would wrongly swallow a real substantive edit
# here (e.g. a cross-reference number that changed, or a numbering label
# that is actually part of the sentence). Per the fail-safe rule (§8 of
# the working agreement), comparing less aggressively and over-reporting
# "modified" is the safe direction; comparing more aggressively and
# under-reporting it is not.
_QUOTE_DASH_TRANSLATION = str.maketrans(
    {
        "‘": "'",
        "’": "'",
        "‚": "'",
        "“": '"',
        "”": '"',
        "„": '"',
        "–": "-",
        "—": "-",
        "−": "-",
    }
)
_WHITESPACE_RE = re.compile(r"\s+")


def normalize_for_compare(text: str | None) -> str:
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text)
    t = t.translate(_QUOTE_DASH_TRANSLATION)
    return _WHITESPACE_RE.sub(" ", t).strip()


@dataclass(frozen=True)
class ClauseNode:
    """One clause as seen by `align_by_key`, for one side (old or new) of a
    version comparison. `clause_key` is the DB's stable identity column
    (migration 031 / task 7.8); `parent_key` is the *parent clause's*
    `clause_key` (or `None` at the top level), already resolved by the
    caller from `Clause.parent_id` -- this module has no DB access and
    never resolves ids itself.

    `text` must already be the clause's own lead-in text only, excluding
    every descendant clause's text, by the time it reaches this module --
    `document_processing.sections.segment` does NOT build it that way
    (confirmed by `test_dp_sections.py::test_level_one_clauses_partition_the_text`:
    a parent's `char_end` deliberately reaches its next sibling's
    `char_start`, so `Clause.text` spans the whole subtree). The caller
    (`version_comparison._rows_to_nodes`/`_lead_in_text`) is responsible
    for cutting it back to `text[: first_child.char_start - char_start]`
    before building a `ClauseNode`; this module has no DB access and
    cannot do that trimming itself.
    """

    clause_key: uuid.UUID
    ordinal: int
    level: int
    parent_key: uuid.UUID | None
    section_number: str | None
    title: str | None
    heading_text: str | None
    clause_type: str
    text: str
    char_start: int
    char_end: int
    clause_id: uuid.UUID | None = None


@dataclass(frozen=True)
class AlignedClause:
    """One aligned slot produced by `align_by_key`."""

    clause_key: uuid.UUID
    change: ChangeKind
    renumbered: bool
    old: ClauseNode | None
    new: ClauseNode | None
    parent_key: uuid.UUID | None
    level: int


def _lis_indices(values: list[int]) -> set[int]:
    """Indices of *values* (into the one-based positions of `values`
    itself) belonging to one strictly-increasing longest subsequence.

    Standard O(n log n) patience-sort LIS reconstruction. Deterministic:
    for fixed input order this always walks the same binary-search path
    and reconstructs the same chain, so two runs over the same (ordinal)
    sequence agree exactly -- required by the determinism test.
    """
    n = len(values)
    if n == 0:
        return set()
    tails_idx: list[int] = []  # tails_idx[k] = index into `values` of the
    # smallest tail value of any increasing subsequence of length k + 1
    prev: list[int] = [-1] * n

    for i, x in enumerate(values):
        lo, hi = 0, len(tails_idx)
        while lo < hi:
            mid = (lo + hi) // 2
            if values[tails_idx[mid]] < x:
                lo = mid + 1
            else:
                hi = mid
        if lo > 0:
            prev[i] = tails_idx[lo - 1]
        if lo == len(tails_idx):
            tails_idx.append(i)
        else:
            tails_idx[lo] = i

    chain: set[int] = set()
    k = tails_idx[-1] if tails_idx else -1
    while k != -1:
        chain.add(k)
        k = prev[k]
    return chain


def align_by_key(
    old_clauses: list[ClauseNode], new_clauses: list[ClauseNode]
) -> list[AlignedClause]:
    """Align *old_clauses* and *new_clauses* by `clause_key` (§R2).

    - "unchanged" vs "modified" is decided on `normalize_for_compare`d
      text, not byte-identical text.
    - `renumbered` is a separate flag: `True` when a matched pair's
      `section_number` differs, independent of `change` (an insert
      upstream can renumber a clause whose own text and tree position
      never moved).
    - `moved` is computed with a longest-increasing-subsequence pass over
      matched old ordinals, scoped per `(level, parent_key)` group in the
      *new* document (so a clause moving within its own parent's children
      is "moved", not implicitly "modified"/"unchanged" with a changed
      ordinal) -- plus any matched pair whose `parent_key` or `level`
      changed between old and new is always "moved" regardless of the
      LIS result, since that is a structural move the per-group LIS
      (which only sees the new grouping) cannot see on its own -- and is
      excluded from its new group's LIS input entirely, so its foreign
      old ordinal can never win a tie-break and bump out an untouched
      sibling that never moved.
    - A pair that is both reordered and edited is reported as "modified"
      -- content changes take precedence over position changes in this
      single-valued `change` field, since a content edit is the more
      actionable signal. This does mean a modified-and-moved clause's
      move is not separately visible; flagged as a decision for the
      owner, since the plan's response shape has one `change` slot.
    - Deletions are spliced back into the position they held relative to
      their *old* siblings, anchored immediately after the nearest
      preceding old sibling that still exists (by `clause_key`) in the
      new document, or at the front of the parent's children if none
      does. The traversal itself is a pre-order (parent, then its
      children recursively) walk, matching normal document order.
    """
    old_by_key = {c.clause_key: c for c in old_clauses}
    new_by_key = {c.clause_key: c for c in new_clauses}

    matched_keys = set(old_by_key) & set(new_by_key)
    deleted_keys = set(old_by_key) - matched_keys
    inserted_keys = set(new_by_key) - matched_keys

    # --- moved: per-(level, new parent_key) LIS over matched old ordinals ---
    # A key whose parent/level changed is always "moved" on its own (a
    # structural move the per-group LIS cannot see), and must be kept OUT
    # of its new group's LIS input too: its old ordinal is foreign context
    # the LIS has no business comparing against the group's own untouched
    # members, and leaving it in can make the LIS algorithm's tie-break
    # displace a sibling that never actually moved.
    moved_keys: set[uuid.UUID] = set()
    groups: dict[tuple[int, uuid.UUID | None], list[uuid.UUID]] = {}
    for key in matched_keys:
        oc, nc = old_by_key[key], new_by_key[key]
        if oc.parent_key != nc.parent_key or oc.level != nc.level:
            moved_keys.add(key)
            continue
        groups.setdefault((nc.level, nc.parent_key), []).append(key)

    for group_keys in groups.values():
        group_keys.sort(key=lambda k: new_by_key[k].ordinal)
        old_ordinals = [old_by_key[k].ordinal for k in group_keys]
        lis = _lis_indices(old_ordinals)
        for i, key in enumerate(group_keys):
            if i not in lis:
                moved_keys.add(key)

    # --- per-key AlignedClause ---
    aligned: dict[uuid.UUID, AlignedClause] = {}
    for key in matched_keys:
        oc, nc = old_by_key[key], new_by_key[key]
        text_changed = normalize_for_compare(oc.text) != normalize_for_compare(nc.text)
        renumbered = (oc.section_number or None) != (nc.section_number or None)
        if text_changed:
            change: ChangeKind = "modified"
        elif key in moved_keys:
            change = "moved"
        else:
            change = "unchanged"
        aligned[key] = AlignedClause(
            clause_key=key,
            change=change,
            renumbered=renumbered,
            old=oc,
            new=nc,
            parent_key=nc.parent_key,
            level=nc.level,
        )
    for key in inserted_keys:
        nc = new_by_key[key]
        aligned[key] = AlignedClause(
            clause_key=key,
            change="inserted",
            renumbered=False,
            old=None,
            new=nc,
            parent_key=nc.parent_key,
            level=nc.level,
        )
    for key in deleted_keys:
        oc = old_by_key[key]
        aligned[key] = AlignedClause(
            clause_key=key,
            change="deleted",
            renumbered=False,
            old=oc,
            new=None,
            parent_key=oc.parent_key,
            level=oc.level,
        )

    # --- order: pre-order walk, deletions spliced at their old position ---
    def merged_children(parent_key: uuid.UUID | None) -> list[uuid.UUID]:
        new_kids = sorted(
            (k for k in (matched_keys | inserted_keys) if new_by_key[k].parent_key == parent_key),
            key=lambda k: new_by_key[k].ordinal,
        )
        result = list(new_kids)

        old_kids = sorted(
            (k for k in old_by_key if old_by_key[k].parent_key == parent_key),
            key=lambda k: old_by_key[k].ordinal,
        )
        for i, key in enumerate(old_kids):
            if key not in deleted_keys:
                continue
            insert_at = 0
            for prev_key in reversed(old_kids[:i]):
                if prev_key in result:
                    insert_at = result.index(prev_key) + 1
                    break
            result.insert(insert_at, key)
        return result

    def flatten(parent_key: uuid.UUID | None) -> list[uuid.UUID]:
        out: list[uuid.UUID] = []
        for key in merged_children(parent_key):
            out.append(key)
            out.extend(flatten(key))
        return out

    return [aligned[key] for key in flatten(None)]
