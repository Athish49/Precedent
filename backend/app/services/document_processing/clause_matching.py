"""Clause identity matcher (plan §R2 / X2; task 7.7).

Pure function, no DB access: given the clauses of a previous version and a
new version, decide which new clause is "the same" clause as which previous
one, so `clause_key` can carry forward across re-ingests and edits.

See `redlining&suggestion_plan.md` §R2 "Matcher (measured)" for the full
design and the empirical thresholds below; they come from measuring
precision/recall on seed data and must not be changed casually.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from uuid import UUID, uuid4

from rapidfuzz import fuzz

# ---------------------------------------------------------------------------
# Input / output shapes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ClauseLike:
    """Minimal clause shape the matcher needs, independent of the ORM.

    Mirrors the relevant fields of `app/db/models/clause.py`. Callers (task
    7.8's ingest hook) build these from `Clause` rows or `ClauseDraft`s;
    this module never imports either.
    """

    ordinal: int
    level: int
    parent_ordinal: int | None
    section_number: str | None
    title: str | None
    text: str
    clause_type: str
    text_sha256: str | None = None
    clause_key: UUID | None = None


@dataclass(frozen=True)
class Match:
    clause_key: UUID
    method: str
    score: float
    split_from_key: UUID | None = None


# ---------------------------------------------------------------------------
# Thresholds (measured; see §R2 "Matcher (measured)")
# ---------------------------------------------------------------------------

LEVEL1_TYPE_AWARE_THRESHOLD = 85
LEVEL1_ANY_TYPE_THRESHOLD = 92
CHILD_FUZZY_THRESHOLD = 85
CHILD_LOCAL_SCORE_MIN = 60
CHILD_LOCAL_MARGIN = 10
ORPHAN_CHILD_THRESHOLD = 92
LENGTH_GUARD_RATIO = 0.25
SPLIT_PARTIAL_RATIO_THRESHOLD = 90

# ---------------------------------------------------------------------------
# Normalisation (used for the norm-hash and fuzzy passes only)
# ---------------------------------------------------------------------------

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

# A leading numbering label: "11.1 ", "Article 7 - ", "Section 9.", "(a) ",
# "(iv) ". Applied repeatedly so a combined label like "9.3(a)" is fully
# stripped.
_LEADING_LABEL_RE = re.compile(
    r"^(?:(?:article|section)\s+)?\d+(?:\.\d+)*[.\-):]*\s*|^\([a-z0-9]{1,4}\)\s*",
    re.IGNORECASE,
)

# A cross-reference to another section/clause/exhibit, replaced with a
# placeholder so a renumbered cross-reference does not defeat a hash/fuzzy
# match on otherwise-identical text.
_CROSS_REF_RE = re.compile(
    r"\b(?:article|section|clause|exhibit|schedule|annex|appendix)s?\s+"
    r"\d+(?:\.\d+)*(?:\([a-z0-9]+\))*",
    re.IGNORECASE,
)

_WHITESPACE_RE = re.compile(r"\s+")


def normalize_text(text: str | None) -> str:
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text)
    t = t.translate(_QUOTE_DASH_TRANSLATION)
    # Strip leading labels, possibly more than one in sequence.
    prev = None
    while prev != t:
        prev = t
        t = _LEADING_LABEL_RE.sub("", t, count=1)
    t = _CROSS_REF_RE.sub("section #", t)
    t = _WHITESPACE_RE.sub(" ", t).strip()
    return t.lower()


# Last segment of a section_number: "1" in "11.1", "a" in "2(a)".
_PAREN_LABEL_RE = re.compile(r"\(([A-Za-z0-9]+)\)\s*$")


def relative_label(section_number: str | None) -> str | None:
    if not section_number:
        return None
    s = section_number.strip().rstrip(".-) ")
    if not s:
        return None
    m = _PAREN_LABEL_RE.search(s)
    if m:
        return m.group(1).lower()
    parts = re.split(r"[.\-]", s)
    last = parts[-1].strip()
    return last.lower() or None


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _raw_hash(c: ClauseLike) -> str:
    return c.text_sha256 or hashlib.sha256(c.text.encode("utf-8")).hexdigest()


def _norm_hash(c: ClauseLike) -> str:
    return hashlib.sha256(normalize_text(c.text).encode("utf-8")).hexdigest()


def _length_ok(a: str, b: str) -> bool:
    la, lb = len(a), len(b)
    if la == 0 or lb == 0:
        return la == lb
    return min(la, lb) / max(la, lb) >= LENGTH_GUARD_RATIO


def _clause_key(c: ClauseLike) -> UUID:
    if c.clause_key is None:
        raise ValueError(
            f"prev clause (ordinal={c.ordinal}) has no clause_key; the matcher only "
            "mints fresh keys for unmatched new clauses, never for a matched prev one"
        )
    return c.clause_key


# ---------------------------------------------------------------------------
# Generic one-to-one greedy assignment: highest score first, ties by
# smallest ordinal distance (plan: "ties go to the higher fuzz.ratio, then
# the smaller ordinal distance").
# ---------------------------------------------------------------------------


def _greedy_assign(
    pairs: list[tuple[ClauseLike, ClauseLike, float, float]],
    matched_prev: set[int],
    matched_new: set[int],
) -> list[tuple[ClauseLike, ClauseLike, float]]:
    """`pairs` is (prev, new, score, tie_ratio). Highest `score` wins; ties
    go to the higher `tie_ratio` (`fuzz.ratio`, per the plan), then the
    smaller ordinal distance.
    """
    ordered = sorted(pairs, key=lambda p: (-p[2], -p[3], abs(p[0].ordinal - p[1].ordinal)))
    result: list[tuple[ClauseLike, ClauseLike, float]] = []
    for p, n, score, _tie in ordered:
        if p.ordinal in matched_prev or n.ordinal in matched_new:
            continue
        matched_prev.add(p.ordinal)
        matched_new.add(n.ordinal)
        result.append((p, n, score))
    return result


def _exact_key_pass(
    prev_list: Sequence[ClauseLike],
    new_list: Sequence[ClauseLike],
    key_fn: Callable[[ClauseLike], str],
    matched_prev: set[int],
    matched_new: set[int],
) -> list[tuple[ClauseLike, ClauseLike, float]]:
    prev_by_key: dict[str, list[ClauseLike]] = {}
    for c in prev_list:
        if c.ordinal in matched_prev:
            continue
        prev_by_key.setdefault(key_fn(c), []).append(c)
    pairs: list[tuple[ClauseLike, ClauseLike, float, float]] = []
    for n in new_list:
        if n.ordinal in matched_new:
            continue
        for p in prev_by_key.get(key_fn(n), []):
            if p.ordinal in matched_prev:
                continue
            # Exact-key matches: score and tie-break are both fuzz.ratio
            # on the normalised text (near-100, since the key already
            # established near/exact identity).
            score = fuzz.ratio(normalize_text(p.text), normalize_text(n.text))
            pairs.append((p, n, score, score))
    return _greedy_assign(pairs, matched_prev, matched_new)


def _unique_key_pass(
    prev_list: Sequence[ClauseLike],
    new_list: Sequence[ClauseLike],
    key_fn: Callable[[ClauseLike], str | None],
    matched_prev: set[int],
    matched_new: set[int],
) -> list[tuple[ClauseLike, ClauseLike, float]]:
    """Match only when `key_fn` yields a non-empty value that is unique on
    both sides among the still-unmatched clauses (used by the title pass
    and the children relative-label pass). The length guard still applies:
    an identical title/label is not enough to override it (a true pair
    whose counterparty appended a lot of text must stay unmatched here
    too, same as the fuzzy passes).
    """
    prev_by_key: dict[str, list[ClauseLike]] = {}
    for c in prev_list:
        if c.ordinal in matched_prev:
            continue
        k = key_fn(c)
        if not k:
            continue
        prev_by_key.setdefault(k, []).append(c)
    new_by_key: dict[str, list[ClauseLike]] = {}
    for c in new_list:
        if c.ordinal in matched_new:
            continue
        k = key_fn(c)
        if not k:
            continue
        new_by_key.setdefault(k, []).append(c)

    results: list[tuple[ClauseLike, ClauseLike, float]] = []
    for k, pcands in prev_by_key.items():
        if len(pcands) != 1:
            continue
        ncands = new_by_key.get(k)
        if not ncands or len(ncands) != 1:
            continue
        p, n = pcands[0], ncands[0]
        if not _length_ok(p.text, n.text):
            continue
        matched_prev.add(p.ordinal)
        matched_new.add(n.ordinal)
        results.append((p, n, 100.0))
    return results


def _fuzzy_pass(
    prev_list: Sequence[ClauseLike],
    new_list: Sequence[ClauseLike],
    matched_prev: set[int],
    matched_new: set[int],
    threshold: float,
    pair_filter: Callable[[ClauseLike, ClauseLike], bool] | None = None,
) -> list[tuple[ClauseLike, ClauseLike, float]]:
    pairs: list[tuple[ClauseLike, ClauseLike, float, float]] = []
    for p in prev_list:
        if p.ordinal in matched_prev:
            continue
        norm_p = normalize_text(p.text)
        for n in new_list:
            if n.ordinal in matched_new:
                continue
            if pair_filter is not None and not pair_filter(p, n):
                continue
            if not _length_ok(p.text, n.text):
                continue
            norm_n = normalize_text(n.text)
            score = fuzz.token_set_ratio(norm_p, norm_n)
            if score >= threshold:
                # Tie-break per the plan: ties go to the higher fuzz.ratio.
                tie = fuzz.ratio(norm_p, norm_n)
                pairs.append((p, n, score, tie))
    return _greedy_assign(pairs, matched_prev, matched_new)


def _local_pass(
    prev_list: Sequence[ClauseLike],
    new_list: Sequence[ClauseLike],
    matched_prev: set[int],
    matched_new: set[int],
) -> list[tuple[ClauseLike, ClauseLike, float]]:
    """Best match in both directions, score >= 60, at least 10 points above
    the runner-up. The scorer is `token_set_ratio`, the same metric as the
    85/92 fuzzy passes: the plan's own measured examples ("Net 30->45"
    scores 84, "99.5%->99.9%" scores 84, a cap rewrite scores 78) are
    quoted right next to the 85 cutoff they narrowly miss, so the local
    pass continues that metric down to 60/10 rather than switching scorers.
    The plan measured 50/5 producing a false positive (9.3 data retrieval
    <-> 9.4 sub-processors) and settled on 60/10; this checks the margin on
    both sides (new's runner-up and prev's runner-up) rather than just one,
    which is a deliberately more conservative reading of "at least 10
    points above the runner-up" -- flagged below as a decision for the
    owner.
    """
    remaining_prev = [c for c in prev_list if c.ordinal not in matched_prev]
    remaining_new = [c for c in new_list if c.ordinal not in matched_new]
    if not remaining_prev or not remaining_new:
        return []

    # Prev and new ordinals are each 0-based within their own version, so
    # they are NOT globally unique keys -- keep separate maps per side.
    norm_prev_text = {c.ordinal: normalize_text(c.text) for c in remaining_prev}
    norm_new_text = {c.ordinal: normalize_text(c.text) for c in remaining_new}

    scores: dict[tuple[int, int], float] = {}
    for p in remaining_prev:
        for n in remaining_new:
            if not _length_ok(p.text, n.text):
                continue
            scores[(p.ordinal, n.ordinal)] = fuzz.token_set_ratio(
                norm_prev_text[p.ordinal], norm_new_text[n.ordinal]
            )

    def best_and_margin(
        ords: list[int], other_ord: int, first_second: bool
    ) -> tuple[int, float, float | None] | None:
        cands = []
        for o in ords:
            key = (o, other_ord) if first_second else (other_ord, o)
            if key in scores:
                cands.append((scores[key], o))
        if not cands:
            return None
        cands.sort(reverse=True)
        top_score, top_ord = cands[0]
        runner_score = cands[1][0] if len(cands) > 1 else None
        return top_ord, top_score, runner_score

    prev_ords = [c.ordinal for c in remaining_prev]
    new_ords = [c.ordinal for c in remaining_new]

    best_for_new: dict[int, tuple[int, float, float | None]] = {}
    for n_ord in new_ords:
        r = best_and_margin(prev_ords, n_ord, first_second=True)
        if r is not None:
            best_for_new[n_ord] = r

    best_for_prev: dict[int, tuple[int, float, float | None]] = {}
    for p_ord in prev_ords:
        r = best_and_margin(new_ords, p_ord, first_second=False)
        if r is not None:
            best_for_prev[p_ord] = r

    by_ordinal_prev = {c.ordinal: c for c in remaining_prev}
    by_ordinal_new = {c.ordinal: c for c in remaining_new}

    results: list[tuple[ClauseLike, ClauseLike, float]] = []
    for n_ord, (p_ord, score, runner) in best_for_new.items():
        if score < CHILD_LOCAL_SCORE_MIN:
            continue
        if runner is not None and (score - runner) < CHILD_LOCAL_MARGIN:
            continue
        prev_best = best_for_prev.get(p_ord)
        if prev_best is None or prev_best[0] != n_ord:
            continue
        prev_runner = prev_best[2]
        if prev_runner is not None and (prev_best[1] - prev_runner) < CHILD_LOCAL_MARGIN:
            continue
        results.append((by_ordinal_prev[p_ord], by_ordinal_new[n_ord], score))

    # Enforce one-to-one in case of any residual conflicts (shouldn't occur
    # given mutual-best, but stay safe). Ties by fuzz.ratio, then ordinal
    # distance, matching the plan's tie-break rule.
    final: list[tuple[ClauseLike, ClauseLike, float]] = []
    tied = sorted(
        results,
        key=lambda r: (
            -r[2],
            -fuzz.ratio(norm_prev_text[r[0].ordinal], norm_new_text[r[1].ordinal]),
            abs(r[0].ordinal - r[1].ordinal),
        ),
    )
    for p, n, score in tied:
        if p.ordinal in matched_prev or n.ordinal in matched_new:
            continue
        matched_prev.add(p.ordinal)
        matched_new.add(n.ordinal)
        final.append((p, n, score))
    return final


def _same_nonother_type(p: ClauseLike, n: ClauseLike) -> bool:
    return p.clause_type == n.clause_type and p.clause_type != "other"


def _match_children_level(
    prev_children: Sequence[ClauseLike],
    new_children: Sequence[ClauseLike],
    matched_prev: set[int],
    matched_new: set[int],
) -> list[tuple[ClauseLike, ClauseLike, str, float]]:
    results: list[tuple[ClauseLike, ClauseLike, str, float]] = []

    # Hash, then norm-hash, both take priority over the relative-label pass:
    # an exact (or normalised-exact) text match beats a label coincidence,
    # e.g. a sub-clause inserted between two others shifts labels around it
    # while leaving the untouched siblings' hashes intact.
    for p, n, s in _exact_key_pass(
        prev_children, new_children, _raw_hash, matched_prev, matched_new
    ):
        results.append((p, n, "hash", s))

    for p, n, s in _exact_key_pass(
        prev_children, new_children, _norm_hash, matched_prev, matched_new
    ):
        results.append((p, n, "norm_hash", s))

    for p, n, s in _unique_key_pass(
        prev_children,
        new_children,
        lambda c: relative_label(c.section_number),
        matched_prev,
        matched_new,
    ):
        results.append((p, n, "title", s))

    for p, n, s in _fuzzy_pass(
        prev_children, new_children, matched_prev, matched_new, CHILD_FUZZY_THRESHOLD
    ):
        results.append((p, n, "fuzzy", s))

    for p, n, s in _local_pass(prev_children, new_children, matched_prev, matched_new):
        results.append((p, n, "local", s))

    return results


# ---------------------------------------------------------------------------
# Top-level entry point
# ---------------------------------------------------------------------------


def match_clauses(prev: Sequence[ClauseLike], new: Sequence[ClauseLike]) -> dict[int, Match]:
    """Match `new` clauses to `prev` clauses, returning a Match per new
    ordinal (matched clauses reuse the previous `clause_key`; unmatched ones
    get a fresh one). Pure, no DB access.
    """
    matched_prev: set[int] = set()
    matched_new: set[int] = set()
    # new ordinal -> (matched prev clause, method, score)
    match_records: dict[int, tuple[ClauseLike, str, float]] = {}

    def record_all(pairs: Sequence[tuple[ClauseLike, ClauseLike, float]], method: str) -> None:
        for p, n, s in pairs:
            match_records[n.ordinal] = (p, method, s)

    prev_l1 = [c for c in prev if c.parent_ordinal is None]
    new_l1 = [c for c in new if c.parent_ordinal is None]

    # --- Level 1 passes ---
    record_all(_exact_key_pass(prev_l1, new_l1, _raw_hash, matched_prev, matched_new), "hash")
    record_all(_exact_key_pass(prev_l1, new_l1, _norm_hash, matched_prev, matched_new), "norm_hash")
    record_all(
        _unique_key_pass(
            prev_l1, new_l1, lambda c: normalize_text(c.title), matched_prev, matched_new
        ),
        "title",
    )
    record_all(
        _fuzzy_pass(
            prev_l1,
            new_l1,
            matched_prev,
            matched_new,
            LEVEL1_TYPE_AWARE_THRESHOLD,
            pair_filter=_same_nonother_type,
        ),
        "type_fuzzy",
    )
    record_all(
        _fuzzy_pass(prev_l1, new_l1, matched_prev, matched_new, LEVEL1_ANY_TYPE_THRESHOLD),
        "any_fuzzy",
    )

    # --- Children, breadth-first within each matched parent pair ---
    by_parent_prev: dict[int, list[ClauseLike]] = {}
    for c in prev:
        if c.parent_ordinal is not None:
            by_parent_prev.setdefault(c.parent_ordinal, []).append(c)
    by_parent_new: dict[int, list[ClauseLike]] = {}
    for c in new:
        if c.parent_ordinal is not None:
            by_parent_new.setdefault(c.parent_ordinal, []).append(c)

    new_by_ordinal = {c.ordinal: c for c in new}

    queue: deque[tuple[ClauseLike, ClauseLike]] = deque()
    for n_ord, (p, _method, _score) in match_records.items():
        if new_by_ordinal[n_ord].parent_ordinal is None:
            queue.append((p, new_by_ordinal[n_ord]))

    while queue:
        prev_parent, new_parent = queue.popleft()
        prev_children = by_parent_prev.get(prev_parent.ordinal, [])
        new_children = by_parent_new.get(new_parent.ordinal, [])
        if not prev_children or not new_children:
            continue
        level_matches = _match_children_level(
            prev_children, new_children, matched_prev, matched_new
        )
        for p, n, method, score in level_matches:
            match_records[n.ordinal] = (p, method, score)
            queue.append((p, n))

    # --- Orphan children: moved to another parent, matched globally ---
    prev_orphans = [
        c for c in prev if c.parent_ordinal is not None and c.ordinal not in matched_prev
    ]
    new_orphans = [c for c in new if c.parent_ordinal is not None and c.ordinal not in matched_new]
    record_all(
        _fuzzy_pass(prev_orphans, new_orphans, matched_prev, matched_new, ORPHAN_CHILD_THRESHOLD),
        "orphan",
    )

    # --- Split annotation for whatever is still unmatched ---
    split_from: dict[int, UUID] = {}
    for n in new:
        if n.ordinal in matched_new:
            continue
        norm_new_text = normalize_text(n.text)
        best: ClauseLike | None = None
        best_score = -1.0
        for p in prev:
            if len(p.text) <= len(n.text):
                continue
            score = fuzz.partial_ratio(norm_new_text, normalize_text(p.text))
            if score < SPLIT_PARTIAL_RATIO_THRESHOLD:
                continue
            if (
                best is None
                or score > best_score
                or (
                    score == best_score
                    and abs(p.ordinal - n.ordinal) < abs(best.ordinal - n.ordinal)
                )
            ):
                best = p
                best_score = score
        if best is not None:
            split_from[n.ordinal] = _clause_key(best)

    # --- Build result: every new ordinal gets an entry ---
    result: dict[int, Match] = {}
    for n in new:
        if n.ordinal in match_records:
            p, method, score = match_records[n.ordinal]
            result[n.ordinal] = Match(
                clause_key=_clause_key(p), method=method, score=float(score), split_from_key=None
            )
        else:
            result[n.ordinal] = Match(
                clause_key=uuid4(),
                method="new",
                score=0.0,
                split_from_key=split_from.get(n.ordinal),
            )
    return result
