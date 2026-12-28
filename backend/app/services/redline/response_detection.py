"""Counterparty-response classifier (plan `redlining&suggestion_plan.md`
section "N14 -- Detecting the counterparty's response"; task 9.2).

Pure, standalone module: no DB, no LLM, no network. Given three snapshots of
one clause's text -- what we started from, what we actually sent, and what
the counterparty came back with in the next round -- `classify()` decides
how they responded. Nothing in this repo wires this into the live pipeline
yet; task 9.3 (storage/trigger) is expected to call `classify()` once it has
loaded the three texts and a key map for one `clause_key` across two
`contract_version` rows, and to persist `kind`/`detail` onto a
`decision_event` row.

``key_map`` shape
------------------
``dict[str, str]`` mapping an old *bare* section/clause label to its new
label, e.g. ``{"4.2": "5.1"}`` -- not the whole reference phrase (a key of
``"Section 4.2"`` would never match, since the rewriter already requires a
keyword immediately before the label and looks for that keyword followed by
the key text, not by another copy of the keyword). This is the shape task
9.3 can plausibly produce: it already knows, for the two `contract_version`
rows being compared, which clause occupies which section number in each
(that's the clause/version structure it's built on), so it can emit "this
section was numbered X before and Y after" pairs without this module
needing any document-tree context itself.

Only labels immediately preceded by a reference keyword (``Section``,
``Clause``, ``Article``, ``Exhibit``, ``Schedule``, or the section-sign
``§``) are rewritten -- a bare key like ``"30"`` must not silently absorb an
unrelated numeric change such as "net 30" -> "net 45" turning into a false
no-op. (Plural/variant forms such as "Sections" or "Appendix" are
deliberately not recognized; under-rewriting a reference just makes it read
as a real change, which is the conservative direction.) Longer keys are
tried first in the single `re.sub` pass, so a chained rename
(``{"4.2": "5.1", "5.1": "6.0"}``) cannot cascade through both replacements
on one piece of text -- each label in the text is matched and replaced
exactly once, by whichever key matches it.

Classification
---------------
`original`, `our_final`, and `next_text` are compared (after rewriting
cross-references in `original` and `our_final` forward into `next_text`'s
numbering -- `next_text` itself is never touched) using word-mode diffing
from `app.core.diff.differ`. Six outcomes, checked in this order:

0. If `original == our_final` (post-rewrite) -- a no-op redline, nothing
   was actually proposed -- `accepted` is never considered; such a redline
   can only read as `ignored` (if `next_text == original` too) or fall
   through to the hunk analysis below (where, having zero "our hunks", it
   reads as `countered` if `next_text` differs). `detail["no_op_redline"]`
   flags this case wherever relevant.
1. ``accepted`` -- `next_text` (post-rewrite) equals `our_final` exactly
   (whitespace-normalized), and this is not a no-op redline.
2. ``ignored`` -- `next_text` equals `original` exactly (whitespace
   normalized) -- they left the clause as it was before our redline.
3. ``removed`` -- `next_text` is empty/near-empty, or its best fuzzy
   similarity (rapidfuzz `ratio`, normalized text) against both `original`
   and `our_final` is below `_REMOVED_FLOOR` (50). This only has the three
   raw strings to work with; the plan's fuller refinement -- confirming the
   clause is also absent among unmatched siblings under the matched parent
   -- needs document-tree context this function does not receive, and is
   task 9.3's job. This function hands 9.3 the per-text verdict as one
   input to that later check. Known limit: `fuzz.ratio` is
   `2 * matches / (len(a) + len(b))`, so a counterparty who kept our edit
   verbatim but appended more than roughly twice the clause's own length in
   new material could in principle push the ratio below 50 and surface as
   `removed` instead of `accepted_with_changes`/`partially_accepted`. This
   is considered acceptable for a per-clause heuristic; 9.3's sibling check
   is the backstop for exactly this kind of edge case.
4. Otherwise, diff `original` vs `our_final` for "our hunks" (the
   insert/delete runs that make up our redline) and diff `original` vs
   `next_text` for "their hunks", both diffs computed on the same
   whitespace-normalized `original`. Each of our hunks is matched against
   their hunks by requiring the same deleted text at (roughly) the same
   position in `original` (allowing `_HUNK_CONTEXT_TOKENS` = 3 tokens of
   drift) and our inserted token run appearing as a contiguous run inside
   theirs (exact match required when ours is a pure deletion). Each of
   their hunks can satisfy at most one of ours.
   - no hunks to match (a no-op redline) and `next_text` differs from
     `original` -> ``countered`` (fail-safe: never claim "accepted" or
     "accepted_with_changes" for a redline that changed nothing).
   - all matched -> ``accepted_with_changes``
   - some (but not all) matched -> ``partially_accepted`` (ratio
     `matched/total` in `detail`)
   - none matched -> ``countered``

`detail` is a plain, JSON-serializable dict (str/int/float/bool/list/dict
only) carrying the diagnostic numbers behind the `kind` decision -- matched
and total hunk counts, the similarity ratio used (when relevant), and which
cross-references were actually rewritten.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from rapidfuzz import fuzz

from app.core.diff.differ import Change, diff

# Below this rapidfuzz `ratio` score (0-100), next_text is considered
# unrelated to the clause it started from -- i.e. the clause is gone, not
# just heavily rewritten. Matches the plan's "(floor 50)" for N14.
_REMOVED_FLOOR = 50.0

# Allowed drift, in tokens, between where "our" hunk and "their" hunk anchor
# in `original`, per the plan's "(with 3 tokens of context)".
_HUNK_CONTEXT_TOKENS = 3

# Partial vs. countered is purely matched-count based: any 0 < matched <
# total counts as "some hunks present" -> partially_accepted, consistent
# with the plan's two-row table ("Some hunks present" vs "No hunks
# present"). No separate ratio cutoff is applied; the ratio itself is
# recorded in `detail` for whoever stores/reviews these events.

# Same tokenizer regex as `app.core.diff.differ._WORD_TOKEN_RE`, duplicated
# here (rather than imported as private API) because this module needs
# token *indices* into `original` to anchor hunks, which the differ's public
# `Change` offsets (absolute character positions) don't directly give us.
_WORD_TOKEN_RE = re.compile(r"\w+|\s+|[^\w\s]")

_WHITESPACE_RE = re.compile(r"\s+")


def _normalize_ws(text: str) -> str:
    """Collapse runs of whitespace for equality checks only. Deliberately
    not casefolded -- case differences are a real content change we don't
    want to paper over."""
    return _WHITESPACE_RE.sub(" ", text).strip()


def _tokenize(text: str) -> list[str]:
    return _WORD_TOKEN_RE.findall(text)


def _rewrite_cross_references(text: str, key_map: dict[str, str]) -> tuple[str, list[dict]]:
    """Rewrite reference labels in `text` through `key_map`, keyword-gated.

    Returns the rewritten text and the list of (old, new) pairs actually
    applied (for `detail`), each as a plain dict.
    """
    if not key_map:
        return text, []

    applied: list[dict] = []
    # Longest-first so a chained rename like {"4.2": "5.1", "5.1": "6.0"}
    # substitutes in one independent pass per key, not a cascade.
    keys = sorted(key_map.keys(), key=len, reverse=True)
    escaped = [re.escape(k) for k in keys]
    # The lookahead requires the label to end at a real boundary: a "." is
    # only a boundary when followed by whitespace/end-of-text (so "Section
    # 4.2" inside "Section 4.2.1" is NOT rewritten into "Section 5.1.1"),
    # and `\s*` (not `\s+`) after the keyword lets "§4.2" (no space) match
    # too.
    label_pattern = re.compile(
        r"(?P<kw>Section|Clause|Article|Exhibit|Schedule|§)(?P<sp>\s*)"
        r"(?P<label>" + "|".join(escaped) + r")(?=\s|,|;|:|\)|\(|\.(?=\s|$)|$)",
        re.IGNORECASE,
    )

    def _replace(m: re.Match) -> str:
        old_label = m.group("label")
        new_label = key_map.get(old_label)
        if new_label is None:
            # Case-insensitive fallback lookup.
            for k, v in key_map.items():
                if k.lower() == old_label.lower():
                    new_label = v
                    break
        if new_label is None or new_label == old_label:
            return m.group(0)
        applied.append({"old": old_label, "new": new_label})
        return f"{m.group('kw')}{m.group('sp')}{new_label}"

    rewritten = label_pattern.sub(_replace, text)
    return rewritten, applied


@dataclass(frozen=True)
class _Hunk:
    """One edit at a single location in the shared `original` side: a
    deleted run, an inserted run, or (the common case -- a diff-match-patch
    substitution) a delete immediately followed by an insert, merged into
    one hunk. Both the deleted and inserted text are kept so two hunks only
    match when they replace the *same* old text with the *same* new text --
    matching on the deleted text alone would be vacuous, since both sides
    of a hunk comparison diff against the same `original` and so always
    share identical deleted text at a shared position regardless of what
    each diff replaced it with."""

    old_token_start: int  # token index into `original`
    old_token_end: int
    old_text_norm: str  # normalized deleted text (may be "" for pure insert)
    new_text_norm: str  # normalized inserted text (may be "" for pure delete)


def _anchor_inserts(changes: list[Change], old_text: str) -> list[_Hunk]:
    """Build hunks from non-equal diff runs, anchored by token index into
    `old_text`. A delete immediately followed by an insert (the usual shape
    of a word-level substitution) is merged into one hunk so matching can
    require both sides to agree, not just the (trivially shared) deleted
    text -- see `_Hunk`."""
    tokens = _tokenize(old_text)
    offsets = []
    pos = 0
    for tok in tokens:
        offsets.append(pos)
        pos += len(tok)
    offsets.append(pos)

    def char_to_token_index(char_pos: int) -> int:
        lo, hi = 0, len(offsets) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if offsets[mid] < char_pos:
                lo = mid + 1
            else:
                hi = mid
        return lo

    hunks: list[_Hunk] = []
    old_cursor = 0
    i = 0
    n = len(changes)
    while i < n:
        c = changes[i]
        if c.op == "equal":
            old_cursor = c.old_end
            i += 1
            continue
        if c.op == "delete":
            start_tok = char_to_token_index(c.old_start)
            end_tok = char_to_token_index(c.old_end)
            old_text_norm = _normalize_ws(c.text)
            old_cursor = c.old_end
            new_text_norm = ""
            # Merge an immediately-following insert into this hunk --
            # diff-match-patch emits a delete followed by an insert for
            # what is semantically one substitution at one location.
            if i + 1 < n and changes[i + 1].op == "insert":
                new_text_norm = _normalize_ws(changes[i + 1].text)
                i += 1
            hunks.append(
                _Hunk(
                    old_token_start=start_tok,
                    old_token_end=end_tok,
                    old_text_norm=old_text_norm,
                    new_text_norm=new_text_norm,
                )
            )
        else:  # insert with no preceding delete: pure addition, anchored
            # (zero-width) at the old-text cursor position.
            anchor_tok = char_to_token_index(old_cursor)
            hunks.append(
                _Hunk(
                    old_token_start=anchor_tok,
                    old_token_end=anchor_tok,
                    old_text_norm="",
                    new_text_norm=_normalize_ws(c.text),
                )
            )
        i += 1
    return hunks


def _is_contiguous_subrun(needle: list[str], haystack: list[str]) -> bool:
    """True if `needle` appears as a contiguous run inside `haystack`
    (empty `needle` trivially matches)."""
    if not needle:
        return True
    n, h = len(needle), len(haystack)
    for i in range(h - n + 1):
        if haystack[i : i + n] == needle:
            return True
    return False


def _hunks_match(a: _Hunk, b: _Hunk) -> bool:
    """Our hunk `a` is considered present in their hunk `b` when both
    replace the same deleted text at (roughly) the same position, and our
    inserted text is recognizable in theirs.

    For a pure deletion (`a.new_text_norm == ""`) the match must be exact --
    an empty needle is a trivial subrun of anything, which would let any
    insert on their side count as "our deletion, kept". For a substitution
    or pure insert, our inserted *token run* must appear contiguously
    within theirs: this is what makes "accepted_with_changes" work for
    "they kept our edit but phrased/added to it slightly differently" (e.g.
    our insert '15' is a contiguous subrun of their '15 business') while
    still rejecting an unrelated insert at the same spot.
    """
    if a.old_text_norm != b.old_text_norm:
        return False
    if not (
        abs(a.old_token_start - b.old_token_start) <= _HUNK_CONTEXT_TOKENS
        and abs(a.old_token_end - b.old_token_end) <= _HUNK_CONTEXT_TOKENS
    ):
        return False
    if a.new_text_norm == "":
        return b.new_text_norm == ""
    return _is_contiguous_subrun(_tokenize(a.new_text_norm), _tokenize(b.new_text_norm))


def _match_hunks(our_hunks: list[_Hunk], their_hunks: list[_Hunk]) -> int:
    """One-to-one greedy matching: each of our hunks claims at most one of
    theirs, and each of theirs can satisfy at most one of ours."""
    used = [False] * len(their_hunks)
    matched = 0
    for oh in our_hunks:
        for i, th in enumerate(their_hunks):
            if used[i]:
                continue
            if _hunks_match(oh, th):
                used[i] = True
                matched += 1
                break
    return matched


def classify(
    original: str, our_final: str, next_text: str, key_map: dict[str, str]
) -> tuple[str, dict]:
    """Classify how a counterparty responded to our redline.

    Parameters
    ----------
    original:
        The clause's text before our redline.
    our_final:
        The text we actually proposed/sent (our redline's final text).
    next_text:
        The counterparty's text in the next round.
    key_map:
        ``dict[str, str]`` mapping old cross-reference labels (e.g.
        ``"4.2"``) to new ones (e.g. ``"5.1"``), used to rewrite references
        in `original` and `our_final` forward into `next_text`'s numbering
        before comparing. See the module docstring for the exact rewrite
        rule (keyword-gated, longest-key-first).

    Returns
    -------
    (kind, detail):
        `kind` is one of ``"accepted"``, ``"ignored"``,
        ``"accepted_with_changes"``, ``"partially_accepted"``,
        ``"countered"``, ``"removed"``. `detail` is a JSON-serializable
        dict of diagnostics behind that decision.
    """
    rewritten_original, applied_orig = _rewrite_cross_references(original, key_map)
    rewritten_final, applied_final = _rewrite_cross_references(our_final, key_map)
    # Dedupe + sort so detail is deterministic regardless of how many times
    # a given rename applied across original/our_final.
    applied = sorted({(p["old"], p["new"]) for p in applied_orig + applied_final})
    applied = [{"old": o, "new": n} for o, n in applied]

    # Normalize *before* diffing, not just for the equality checks: if
    # `original` contains raw whitespace noise (a stray newline, a double
    # space) that both `our_final` and `next_text` lack, diffing the raw
    # `rewritten_original` against normalized text would emit a spurious
    # whitespace-only hunk that trivially "matches itself" on both sides
    # and inflates the matched count. Diffing and anchoring on the same
    # normalized string keeps hunks meaningful.
    norm_original = _normalize_ws(rewritten_original)
    norm_final = _normalize_ws(rewritten_final)
    norm_next = _normalize_ws(next_text)

    # A no-op redline (original == our_final, post-rewrite) proposed
    # nothing, so "accepted" would never be the right label for it even
    # when next_text happens to equal both -- that is just the counterparty
    # leaving the clause alone, i.e. `ignored`. Checking this before (1)
    # changes only this degenerate tie; it does not affect the real
    # "our_final is a deletion and they delete too" case below, since there
    # original != our_final. Surfaced in every `detail` (not just
    # `ignored`'s) so callers see a uniform key set.
    no_op_redline = norm_original == norm_final
    detail_base: dict = {"cross_references_rewritten": applied, "no_op_redline": no_op_redline}

    # 1. accepted: next_text equals our_final exactly (post-rewrite).
    if not no_op_redline and norm_next == norm_final:
        return "accepted", {**detail_base, "reason": "next_text_equals_our_final"}

    # 2. ignored: next_text equals the original exactly (post-rewrite).
    # For a no-op redline this is also where next_text == our_final lands,
    # which is correct: nothing was proposed, so there is nothing to call
    # "accepted".
    if norm_next == norm_original:
        return "ignored", {**detail_base, "reason": "next_text_equals_original"}

    # 3. removed: next_text empty/near-empty, or too dissimilar to both
    # original and our_final to recognize as the same clause.
    if not norm_next or len(norm_next) < 3:
        return "removed", {
            **detail_base,
            "reason": "next_text_empty_or_near_empty",
            "similarity_to_original": 0.0,
            "similarity_to_our_final": 0.0,
        }

    sim_to_original = fuzz.ratio(norm_next, norm_original)
    sim_to_final = fuzz.ratio(norm_next, norm_final)
    best_sim = max(sim_to_original, sim_to_final)
    if best_sim < _REMOVED_FLOOR:
        return "removed", {
            **detail_base,
            "reason": "low_similarity_to_both",
            "similarity_to_original": round(sim_to_original, 2),
            "similarity_to_our_final": round(sim_to_final, 2),
            "floor": _REMOVED_FLOOR,
        }

    # 4. Hunk analysis: diff original->our_final ("our hunks") and
    # original->next_text ("their hunks"), both on normalized text, and see
    # how many of ours they kept.
    our_changes = diff(norm_original, norm_final, mode="word")
    their_changes = diff(norm_original, norm_next, mode="word")

    our_hunks = _anchor_inserts(our_changes, norm_original)
    their_hunks = _anchor_inserts(their_changes, norm_original)

    total_our = len(our_hunks)

    if total_our == 0:
        # our_final was a no-op relative to original (nothing for us to
        # have proposed), yet next_text differs from original -- fail-safe:
        # never report "accepted"/"accepted_with_changes" for a redline
        # that changed nothing. Record as countered; they changed something
        # we have no claim over.
        return "countered", {
            **detail_base,
            "reason": "no_op_redline_but_next_text_changed",
            "matched_hunks": 0,
            "total_hunks": 0,
            "similarity_to_original": round(sim_to_original, 2),
        }

    matched = _match_hunks(our_hunks, their_hunks)

    if matched == total_our:
        return "accepted_with_changes", {
            **detail_base,
            "reason": "all_our_hunks_present",
            "matched_hunks": matched,
            "total_hunks": total_our,
        }

    if matched > 0:
        return "partially_accepted", {
            **detail_base,
            "reason": "some_our_hunks_present",
            "matched_hunks": matched,
            "total_hunks": total_our,
            "ratio": round(matched / total_our, 4),
        }

    return "countered", {
        **detail_base,
        "reason": "no_our_hunks_present",
        "matched_hunks": 0,
        "total_hunks": total_our,
        "similarity_to_original": round(sim_to_original, 2),
    }
