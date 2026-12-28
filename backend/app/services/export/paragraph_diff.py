"""Paragraph-aware pre-pass for export module 3a (``selection.py``).

Splits a clause's old text and a redline's replacement text into paragraphs
FIRST, pairs them up with a Needleman-Wunsch-style alignment, and only then
hands each paired paragraph's own (old, new) sub-span to a word-level diff --
never letting a word-level diff cross a paragraph mark partway, which is
exactly what trips the writer's whole-paragraph-span / end-anchored checks
(a shared trailing "." or "\\n\\n" between old and new text shifts
diff-match-patch's own common-suffix-trimmed boundary a few characters short
of the true paragraph edge).

Pure function, no DB, no XML, no `app.core.diff` dependency -- the paragraph
PAIRING here is a bespoke token-similarity alignment (see `_token_similarity`
below), deliberately simpler than a full Myers diff since paragraphs (unlike
characters/words) are the right granularity to align greedily by content
similarity. The caller (`selection.py`) does its own word-level `diff()`
call inside each paired paragraph's own sub-span.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

# One or more consecutive newlines = one paragraph break.
_PARA_BREAK_RE = re.compile(r"\n+")
_WORD_RE = re.compile(r"\w+")

# Below this similarity, a pairing is never allowed -- delete+insert is
# always preferred over a bad/coincidental pairing. Tuned so that any real,
# even loosely related pairing (which will almost always score well above
# this on a token-overlap metric) beats treating both paragraphs as wholly
# unrelated; see `_pair_cost`'s docstring for why the gate must be hard
# rather than just a large additive penalty.
_SIMILARITY_THRESHOLD = 0.4


@dataclass(frozen=True)
class ParagraphOp:
    kind: str  # "paired" | "delete_paragraph" | "insert_paragraph"
    old_para_index: int | None
    new_para_index: int | None
    old_char_start: int | None
    old_char_end: int | None
    new_text: str | None


@dataclass(frozen=True)
class _Paragraph:
    text: str  # stripped
    char_start: int  # offset of the STRIPPED text within its source string
    char_end: int


def _split_into_paragraphs(text: str) -> list[_Paragraph]:
    """Splits on `\\n+`, strips each paragraph on both sides (adjusting its
    own char offsets to the stripped span -- an un-stripped trailing/leading
    space right next to a paragraph break would otherwise become a
    whitespace-only delete sitting next to a synthetic separator, which
    `Alignment.map_range` deliberately refuses), and drops any paragraph
    that is empty after stripping (this is also how a trailing "\\n\\n" --
    the universal convention for how this codebase's clause/replacement
    text ends -- disappears instead of producing a spurious empty final
    paragraph)."""
    paragraphs: list[_Paragraph] = []
    pos = 0
    n = len(text)
    for m in _PARA_BREAK_RE.finditer(text):
        if m.start() > pos:
            _append_stripped(paragraphs, text[pos : m.start()], pos)
        pos = m.end()
    if pos < n:
        _append_stripped(paragraphs, text[pos:], pos)
    return paragraphs


def _append_stripped(paragraphs: list[_Paragraph], raw: str, base_offset: int) -> None:
    stripped = raw.strip()
    if not stripped:
        return
    lstrip_len = len(raw) - len(raw.lstrip())
    start = base_offset + lstrip_len
    paragraphs.append(_Paragraph(text=stripped, char_start=start, char_end=start + len(stripped)))


def _token_similarity(a: str, b: str) -> float:
    """`2 * matched / (len(tokens_a) + len(tokens_b))`, the same formula as
    `difflib.SequenceMatcher.ratio()` but computed over lowercased `\\w+`
    tokens rather than characters -- two paragraphs that reorder/replace a
    few words but share most of their vocabulary score high; two paragraphs
    about completely different subjects score near zero even if they
    happen to share a handful of common short words (the, of, shall, ...).
    """
    tokens_a = _WORD_RE.findall(a.lower())
    tokens_b = _WORD_RE.findall(b.lower())
    if not tokens_a and not tokens_b:
        return 1.0
    if not tokens_a or not tokens_b:
        return 0.0
    return SequenceMatcher(None, tokens_a, tokens_b, autojunk=False).ratio()


def _pair_cost(old: _Paragraph, new: _Paragraph) -> float:
    """`None` when pairing is disallowed outright (similarity below the
    hard gate `_SIMILARITY_THRESHOLD`) -- a large additive penalty alone
    cannot implement this gate, because with purely length-proportional
    delete/insert costs, pairing two paragraphs is NEVER more expensive
    than deleting one and inserting the other (its cost is always
    `(1 - similarity) * (len_old + len_new)`, which is `<= len_old +
    len_new` for any `similarity >= 0`) -- so an *unconditionally* additive
    cost would let the DP pair even two completely unrelated paragraphs
    whenever no better alternative exists nearby. The hard gate is what
    actually enforces "prefer delete+insert over a bad pairing"."""
    sim = _token_similarity(old.text, new.text)
    if sim < _SIMILARITY_THRESHOLD:
        return None
    return (1.0 - sim) * (len(old.text) + len(new.text))


def _delete_cost(p: _Paragraph) -> float:
    return float(len(p.text))


def _insert_cost(p: _Paragraph) -> float:
    return float(len(p.text))


def split_paragraphs(text: str) -> list[str]:
    """Public helper exposing just the stripped-paragraph-text list (no
    offsets) from this module's own paragraph splitter -- used by
    `selection.py`'s reconstruction-verification gate so its notion of
    "a paragraph" (same `\\n+` splitting, same per-paragraph strip) never
    drifts from `diff_paragraphs`'s own."""
    return [p.text for p in _split_into_paragraphs(text)]


def diff_paragraphs(old_text: str, new_text: str) -> list[ParagraphOp]:
    """See module docstring. `old_text`/`new_text` are clause-relative (the
    full old clause text and the full new replacement text)."""
    old_paras = _split_into_paragraphs(old_text)
    new_paras = _split_into_paragraphs(new_text)
    n, m = len(old_paras), len(new_paras)

    # dp[i][j] = min cost to align old_paras[:i] with new_paras[:j].
    # back[i][j] records which move achieved that cost: "pair" | "del" | "ins".
    inf = float("inf")
    dp = [[0.0] * (m + 1) for _ in range(n + 1)]
    back: list[list[str]] = [[""] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        dp[i][0] = dp[i - 1][0] + _delete_cost(old_paras[i - 1])
        back[i][0] = "del"
    for j in range(1, m + 1):
        dp[0][j] = dp[0][j - 1] + _insert_cost(new_paras[j - 1])
        back[0][j] = "ins"

    for i in range(1, n + 1):
        for j in range(1, m + 1):
            best_cost = inf
            best_move = ""

            pair_cost = _pair_cost(old_paras[i - 1], new_paras[j - 1])
            if pair_cost is not None:
                cand = dp[i - 1][j - 1] + pair_cost
                if cand < best_cost:
                    best_cost, best_move = cand, "pair"

            cand = dp[i - 1][j] + _delete_cost(old_paras[i - 1])
            if cand < best_cost:
                best_cost, best_move = cand, "del"

            cand = dp[i][j - 1] + _insert_cost(new_paras[j - 1])
            if cand <= best_cost:
                # "ins" wins ties against "del" (and against "pair", though
                # that case is rare): the backward traversal below walks
                # from (n, m) back to (0, 0), so an "ins" move consumed
                # EARLIER in that backward walk ends up LATER in the final
                # forward-order list once reversed. Preferring "ins" on a
                # tie here is what makes an unpaired gap come out ordered
                # "deletes, then inserts" in the final forward list (hand
                # -verified by tracing a 2-old/2-new unrelated-paragraph
                # gap through this exact tie rule).
                best_cost, best_move = cand, "ins"

            dp[i][j] = best_cost
            back[i][j] = best_move

    # Backtrack from (n, m) to (0, 0) following `back`, built above so
    # that an unpaired gap's moves -- consumed backward as "ins, ins, ...,
    # del, del, ..." -- come out as "del, del, ..., ins, ins, ..." once
    # the collected ops are reversed into forward order below.
    ops_rev: list[ParagraphOp] = []
    i, j = n, m
    while i > 0 or j > 0:
        move = back[i][j]
        if move == "pair":
            old_p, new_p = old_paras[i - 1], new_paras[j - 1]
            ops_rev.append(
                ParagraphOp(
                    kind="paired",
                    old_para_index=i - 1,
                    new_para_index=j - 1,
                    old_char_start=old_p.char_start,
                    old_char_end=old_p.char_end,
                    new_text=new_p.text,
                )
            )
            i, j = i - 1, j - 1
        elif move == "ins":
            new_p = new_paras[j - 1]
            ops_rev.append(
                ParagraphOp(
                    kind="insert_paragraph",
                    old_para_index=None,
                    new_para_index=j - 1,
                    old_char_start=None,
                    old_char_end=None,
                    new_text=new_p.text,
                )
            )
            j -= 1
        else:  # "del"
            old_p = old_paras[i - 1]
            ops_rev.append(
                ParagraphOp(
                    kind="delete_paragraph",
                    old_para_index=i - 1,
                    new_para_index=None,
                    old_char_start=old_p.char_start,
                    old_char_end=old_p.char_end,
                    new_text=None,
                )
            )
            i -= 1

    ops_rev.reverse()
    return ops_rev
