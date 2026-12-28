"""Task 5.9 (P2-A part 1 / plan §8 "Anchored edits"): a pure module for
applying model-proposed ``{find, replace}`` edits to clause text by
locating the ``find`` string ("anchor") in the text rather than trusting
character offsets from the model.

This module is deliberately standalone: nothing else imports it yet.
Task 5.10 wires it into ``generate.py`` / ``operations.py`` / ``render.py``.

Design summary (see module docstrings below for the fine print):

- ``apply_edits``: each edit's ``find`` must match the current text
  exactly once -- either literally, or after normalising whitespace,
  quote characters and dash/hyphen characters on both sides. Zero
  matches or more than one match is an error for that edit ("not found"
  / "ambiguous", respectively) and the edit is skipped. Edits whose
  matched spans overlap are *all* rejected (every edit sharing an
  overlap, not just the second one) -- see ``apply_edits`` docstring for
  the rationale. Edits are applied in descending order of match start so
  that applying one edit never invalidates the character offsets needed
  for another.
- ``replace_span``: a simple, non-anchored, character-span replacement
  for wholesale fallback text. Callers (not this module) are responsible
  for flagging a ``replace_span`` use as ``full_rewrite`` in their own
  rationale/metadata.
- ``sentence_bounds``: widens a ``[start, end)`` span to the bounds of
  the sentence that contains it, using a simple punctuation heuristic.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

# Curly/smart quotes -> straight quotes.
_QUOTE_MAP = {
    "‘": "'",  # left single quote
    "’": "'",  # right single quote / apostrophe
    "‚": "'",  # single low-9 quote
    "‛": "'",  # single high-reversed-9 quote
    "“": '"',  # left double quote
    "”": '"',  # right double quote
    "„": '"',  # double low-9 quote
    "‟": '"',  # double high-reversed-9 quote
    "«": '"',  # left guillemet
    "»": '"',  # right guillemet
}

# Dash/hyphen variants -> ASCII hyphen-minus. Included now (per task 5.9's
# explicit instruction) for later DOCX use, even though nothing currently
# produces these characters.
_DASH_MAP = {
    "‐": "-",  # hyphen
    "‑": "-",  # non-breaking hyphen
    "‒": "-",  # figure dash
    "–": "-",  # en dash
    "—": "-",  # em dash
    "―": "-",  # horizontal bar
    "−": "-",  # minus sign
}

_WHITESPACE_RE = re.compile(r"\s+")


def _normalise(text: str) -> str:
    """Fold whitespace runs to a single space, strip leading/trailing
    whitespace, and map curly quotes / dash variants to their ASCII
    equivalents. Used only for *matching*; the original ``text`` slice is
    always what gets returned/replaced, never this normalised form.
    """
    out = []
    for ch in text:
        out.append(_QUOTE_MAP.get(ch, _DASH_MAP.get(ch, ch)))
    folded = "".join(out)
    folded = _WHITESPACE_RE.sub(" ", folded).strip()
    return folded


# ---------------------------------------------------------------------------
# apply_edits
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EditError:
    """One edit that could not be applied."""

    find: str
    replace: str
    reason: str  # "not_found" | "ambiguous" | "overlap"


def _find_all_exact(haystack: str, needle: str) -> list[int]:
    if not needle:
        return []
    starts = []
    start = 0
    while True:
        idx = haystack.find(needle, start)
        if idx == -1:
            break
        starts.append(idx)
        start = idx + 1  # allow overlapping occurrences of the needle itself
    return starts


def _normalise_with_map(s: str) -> tuple[str, list[int], list[int]]:
    """Like ``_normalise``, but without stripping, and also returns, for
    each character of the normalised output, the ``[start, end)`` range
    of the original string that produced it -- so a match found in the
    normalised string can be mapped back to original character offsets.
    """
    out_chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch.isspace():
            j = i
            while j < n and s[j].isspace():
                j += 1
            out_chars.append(" ")
            starts.append(i)
            ends.append(j)
            i = j
        else:
            out_chars.append(_QUOTE_MAP.get(ch, _DASH_MAP.get(ch, ch)))
            starts.append(i)
            ends.append(i + 1)
            i += 1
    return "".join(out_chars), starts, ends


def _find_all_normalised(text: str, find: str) -> list[tuple[int, int]]:
    """Find occurrences of ``find`` in ``text`` after normalising both
    sides (whitespace runs, curly quotes, dash variants). Returns a list
    of (start, end) character spans *in the original ``text``* for each
    match (overlapping occurrences of ``find`` within itself are all
    reported, matching ``_find_all_exact``'s behaviour).
    """
    target = _normalise(find)
    if not target:
        return []

    text_norm, starts, ends = _normalise_with_map(text)
    matches: list[tuple[int, int]] = []
    pos = 0
    target_len = len(target)
    while True:
        idx = text_norm.find(target, pos)
        if idx == -1:
            break
        last = idx + target_len - 1
        matches.append((starts[idx], ends[last]))
        pos = idx + 1
    return matches


def _locate(text: str, find: str) -> tuple[list[tuple[int, int]], bool]:
    """Locate ``find`` in ``text``. Returns (spans, used_normalisation).

    Tries an exact match first; falls back to normalised matching only
    if the exact search finds zero occurrences. This keeps exact
    duplicate text (e.g. a word that legitimately appears twice)
    unambiguous without normalisation papering over it.
    """
    exact_starts = _find_all_exact(text, find)
    if exact_starts:
        return [(s, s + len(find)) for s in exact_starts], False
    return _find_all_normalised(text, find), True


def apply_edits(text: str, edits: list[dict]) -> tuple[str, list[EditError]]:
    """Apply a list of ``{"find": ..., "replace": ...}`` edits to ``text``.

    Matching: each ``find`` must occur in ``text`` exactly once, either
    as an exact substring match or -- only if there is no exact match at
    all -- after normalising whitespace runs, curly quotes and
    dash/hyphen variants to a common form on both ``text`` and ``find``.
    The returned/replaced slice is always the original (un-normalised)
    text; normalisation is used only to *locate* the match.

    Zero matches -> ``EditError(reason="not_found")``.
    More than one match -> ``EditError(reason="ambiguous")``.

    Overlap policy: once every edit's match span is resolved, any two
    edits whose spans overlap are *both* (all) rejected as
    ``EditError(reason="overlap")`` -- we do not try to pick a winner,
    since there is no principled way to prefer one anchored edit over
    another when the model proposed both; failing safe means rejecting
    every edit touching the contested region rather than guessing. The
    remaining, non-overlapping edits are still applied.

    Application order: edits are applied in descending order of match
    start position, so that splicing in a replacement never shifts the
    offsets of an edit still to be applied.

    Returns ``(new_text, errors)``. ``new_text`` is ``text`` with every
    successfully-resolved, non-overlapping edit applied; ``errors`` lists
    every edit that could not be applied, in input order, each tagged
    with why.
    """
    resolved: list[tuple[int, int, dict]] = []  # (start, end, edit)
    errors: list[EditError] = []

    for edit in edits:
        find = edit["find"]
        replace = edit["replace"]
        spans, _ = _locate(text, find)
        if len(spans) == 0:
            errors.append(EditError(find=find, replace=replace, reason="not_found"))
            continue
        if len(spans) > 1:
            errors.append(EditError(find=find, replace=replace, reason="ambiguous"))
            continue
        start, end = spans[0]
        resolved.append((start, end, edit))

    # Detect overlaps among resolved spans. Sort by start to compare
    # neighbours; any pair that overlaps gets both members marked.
    resolved.sort(key=lambda r: r[0])
    overlapping_idx: set[int] = set()
    for i in range(len(resolved) - 1):
        a_start, a_end, _ = resolved[i]
        b_start, b_end, _ = resolved[i + 1]
        if b_start < a_end:  # overlap (spans are [start, end))
            overlapping_idx.add(i)
            overlapping_idx.add(i + 1)

    applicable: list[tuple[int, int, dict]] = []
    for idx, (start, end, edit) in enumerate(resolved):
        if idx in overlapping_idx:
            errors.append(EditError(find=edit["find"], replace=edit["replace"], reason="overlap"))
        else:
            applicable.append((start, end, edit))

    # Apply in reverse order (descending start) so earlier offsets stay
    # valid as we splice.
    applicable.sort(key=lambda r: r[0], reverse=True)
    new_text = text
    for start, end, edit in applicable:
        new_text = new_text[:start] + edit["replace"] + new_text[end:]

    return new_text, errors


# ---------------------------------------------------------------------------
# replace_span
# ---------------------------------------------------------------------------


def replace_span(text: str, start: int, end: int, new: str) -> str:
    """Replace ``text[start:end]`` with ``new``.

    A simple, non-anchored, character-span replacement for wholesale
    fallback text (e.g. applying a playbook rung's full text verbatim).
    This module does not attach any ``full_rewrite`` flag or other
    metadata -- callers are responsible for recording that themselves,
    per task 5.9's "flagged by callers (not this module)" instruction.

    Raises ``ValueError`` if the span is out of bounds or inverted, since
    a caller passing a bad span is a programming error, not a recoverable
    anchor-matching failure.
    """
    if not (0 <= start <= end <= len(text)):
        raise ValueError(f"invalid span [{start}, {end}) for text of length {len(text)}")
    return text[:start] + new + text[end:]


# ---------------------------------------------------------------------------
# sentence_bounds
# ---------------------------------------------------------------------------

# A sentence-ending punctuation mark followed by whitespace and then a
# capital letter (or end of string) is treated as a sentence boundary.
# This is a simple heuristic per task 5.9's spec, not a full sentence
# tokenizer (it will, for instance, be fooled by "Mr. Smith" -- that is an
# accepted limitation here).
_SENTENCE_END_RE = re.compile(r"[.!?]")


def _is_boundary_after(text: str, end_idx: int) -> bool:
    """``end_idx`` is the index right after a '.', '!' or '?'. Decide
    whether that punctuation mark actually ends a sentence: it must be
    followed by whitespace and then (a capital letter) or end-of-string.
    """
    if end_idx >= len(text):
        return True
    rest = text[end_idx:]
    m = re.match(r"\s+", rest)
    if not m:
        # No whitespace right after punctuation (e.g. "3.5") -- not a
        # sentence boundary.
        return False
    after_ws = rest[m.end() :]
    if after_ws == "":
        return True
    return after_ws[0].isupper() or after_ws[0] in "\"'“‘("


def sentence_bounds(text: str, start: int, end: int) -> tuple[int, int]:
    """Widen ``[start, end)`` to the bounds of the sentence(s) containing
    it.

    Finds the nearest sentence-ending punctuation mark at or before
    ``start`` (per ``_is_boundary_after``) to anchor the sentence start
    just after it (or 0, at the start of the text), and the nearest
    sentence-ending punctuation at or after ``end`` to anchor the
    sentence end just after that punctuation (or ``len(text)``, at the
    end of the text).

    If ``[start, end)`` itself spans more than one sentence (there is a
    sentence boundary strictly inside it), the result still widens
    outward to the full set of sentences the span touches -- i.e. this
    function never narrows the input span, only grows it to whole
    sentences.
    """
    n = len(text)
    start = max(0, min(start, n))
    end = max(start, min(end, n))

    # Walk left from `start` to find the end of the previous sentence.
    sentence_start = 0
    for m in _SENTENCE_END_RE.finditer(text, 0, start):
        punct_end = m.end()
        if punct_end <= start and _is_boundary_after(text, punct_end):
            # Candidate sentence start is just after the whitespace
            # following this punctuation.
            ws_m = re.match(r"\s+", text[punct_end:])
            candidate = punct_end + (ws_m.end() if ws_m else 0)
            if candidate <= start:
                sentence_start = candidate

    # Walk right from `end` to find the end of the sentence containing
    # (or immediately after) `end`. Start the scan at `end - 1` (not
    # `end`) so that punctuation whose boundary falls exactly at `end`
    # (i.e. `end` already sits right after a sentence-ending mark) is
    # itself considered, instead of only punctuation strictly after it.
    sentence_end = n
    for m in _SENTENCE_END_RE.finditer(text, max(0, end - 1), n):
        punct_end = m.end()
        if punct_end >= end and _is_boundary_after(text, punct_end):
            sentence_end = punct_end
            break

    return sentence_start, sentence_end
