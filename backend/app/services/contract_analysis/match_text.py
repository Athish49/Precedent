"""S2 matching-text view — a length-invariant transform of clause text used
for phrase/quote matching, plus offset-preserving quote location.

Clause text coming out of Document Processing can contain markdown table
pipes and separator rows, curly quotes/apostrophes, non-breaking and other
unicode spaces, and soft-hyphen/zero-width characters. Phrase red lines
(``re.escape(phrase)`` against the raw text) and model-echoed quotes
(``str.find`` against the raw text) both miss when these are present — a
"No." in a table header can even suppress a negation-guard match.

``matching_view`` returns a same-length string with these characters
replaced by an equivalent (never removed), so any offset computed against
the view is still a valid offset into the *original* text. Callers must
never report an offset computed against anything other than the original
text.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

# Characters folded to a plain ASCII equivalent of the same length (1:1).
_QUOTE_FOLD = {
    "‘": "'",  # left single quotation mark
    "’": "'",  # right single quotation mark (incl. apostrophe)
    "‚": "'",  # single low-9 quotation mark
    "‛": "'",  # single high-reversed-9 quotation mark
    "′": "'",  # prime
    "“": '"',  # left double quotation mark
    "”": '"',  # right double quotation mark
    "„": '"',  # double low-9 quotation mark
    "‟": '"',  # double high-reversed-9 quotation mark
    "″": '"',  # double prime
}

# Any other unicode space-like character is replaced by a plain space.
_SPACE_LIKE = {
    " ",  # no-break space
    " ",
    " ",
    " ",
    " ",
    " ",
    " ",
    " ",
    " ",
    " ",
    " ",
    " ",
    " ",
    " ",
    " ",
    "　",
    "﻿",  # BOM / zero-width no-break space
    "​",  # zero-width space
    "‌",  # zero-width non-joiner
    "‍",  # zero-width joiner
    "­",  # soft hyphen
}

# A markdown table separator row, e.g. "---|:---:|---". Matched line-by-line.
_TABLE_SEPARATOR_LINE_RE = re.compile(r"^[\s|:_-]*-[\s|:_-]*$")


def matching_view(text: str) -> str:
    """Return a same-length string suitable for phrase/quote matching.

    Replacements (all 1-for-1, so ``len(matching_view(text)) == len(text)``
    always, and any offset found in the view is a valid offset into
    ``text``):

    - Curly quotes/apostrophes -> straight quotes.
    - ``|`` (table cell delimiter) -> space.
    - A line that is entirely a markdown table separator row
      (``---``, ``:---:``, ``---|---``, ...) -> spaces for the whole line.
    - Other unicode space-like characters (non-breaking space, zero-width
      characters, soft hyphen, BOM) -> plain space.

    Never removes a character and never changes string length; this is the
    invariant every caller relies on to map a view offset back to the
    original text unchanged.
    """
    chars = list(text)

    lines_with_spans: list[tuple[int, int]] = []
    pos = 0
    for line in text.splitlines(keepends=True):
        stripped = line.splitlines()[0] if line.splitlines() else line
        lines_with_spans.append((pos, pos + len(stripped)))
        pos += len(line)

    for start, end in lines_with_spans:
        line_text = text[start:end]
        if _TABLE_SEPARATOR_LINE_RE.match(line_text) and line_text.strip():
            for i in range(start, end):
                chars[i] = " "

    for i, ch in enumerate(chars):
        if ch == "|":
            chars[i] = " "
        elif ch in _QUOTE_FOLD:
            chars[i] = _QUOTE_FOLD[ch]
        elif ch in _SPACE_LIKE:
            chars[i] = " "

    result = "".join(chars)
    assert len(result) == len(text), "matching_view must be length-invariant"
    return result


def phrase_pattern(phrase: str) -> re.Pattern[str]:
    """Compile a case-insensitive pattern matching ``phrase`` against a
    ``matching_view``-transformed text.

    Tokens (whitespace-split) are escaped and joined by ``\\s+`` so that
    double spaces, line breaks, and other whitespace variation inside the
    phrase do not prevent a match. ``\\b`` word-boundary edges are added
    only when the adjacent character of the phrase is itself a word
    character (so a phrase starting or ending with punctuation does not get
    a nonsensical boundary requirement).
    """
    tokens = phrase.split()
    if not tokens:
        return re.compile(re.escape(phrase), re.IGNORECASE)

    escaped_tokens = [re.escape(t) for t in tokens]
    body = r"\s+".join(escaped_tokens)

    prefix = r"\b" if phrase[0:1].isalnum() or phrase[0:1] == "_" else ""
    suffix = r"\b" if phrase[-1:].isalnum() or phrase[-1:] == "_" else ""

    return re.compile(prefix + body + suffix, re.IGNORECASE)


@dataclass(frozen=True)
class QuoteMatch:
    start: int
    end: int
    fuzzy: bool = False


def _normalize_whitespace(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def find_quote(clause_text: str, quote: str) -> QuoteMatch | None:
    """Locate ``quote`` inside ``clause_text``, returning offsets into the
    *original* ``clause_text`` (never into a transformed view).

    Tries, in order:
    1. Exact substring match against the original text.
    2. Exact substring match against ``matching_view(clause_text)`` (handles
       curly quotes, table pipes, unicode spaces) with offsets mapped back
       1:1 (the view is length-invariant, so the offsets are already valid
       in the original text).
    3. A whitespace-insensitive match: the quote's whitespace is treated as
       ``\\s+`` and matched against the matching view, so a quote that
       differs from the source only by line breaks / double spaces still
       locates correctly.
    4. A bounded fuzzy fallback (``difflib``) over the matching view,
       returning a match only when the best window's similarity ratio is
       >= 0.92; marked ``fuzzy=True``.

    Returns ``None`` if the quote cannot be located by any method.
    """
    if not quote:
        return None

    if quote in clause_text:
        start = clause_text.index(quote)
        return QuoteMatch(start=start, end=start + len(quote))

    view = matching_view(clause_text)
    quote_view = matching_view(quote)

    if quote_view in view:
        start = view.index(quote_view)
        return QuoteMatch(start=start, end=start + len(quote_view))

    ws_tokens = quote_view.split()
    if ws_tokens:
        pattern = re.compile(
            r"\s+".join(re.escape(t) for t in ws_tokens),
            re.IGNORECASE,
        )
        m = pattern.search(view)
        if m:
            return QuoteMatch(start=m.start(), end=m.end())

    return _fuzzy_find(clause_text, view, quote_view)


def _fuzzy_find(clause_text: str, view: str, quote_view: str) -> QuoteMatch | None:
    """Bounded fuzzy fallback: slide a window close to the quote's length
    across the matching view and keep the best-ratio window, accepting it
    only if the ratio is >= 0.92.
    """
    q_len = len(quote_view)
    if q_len == 0 or q_len > len(view):
        return None

    # Bound the search: only consider windows anchored at whitespace-ish
    # boundaries in the view, within a generous length tolerance, so this
    # never degenerates into an O(n^2) scan of a huge clause.
    low = max(1, int(q_len * 0.8))
    high = int(q_len * 1.25) + 1

    best_ratio = 0.0
    best_span: tuple[int, int] | None = None

    step = max(1, q_len // 20)
    for start in range(0, max(1, len(view) - low + 1), step):
        for length in (q_len, low, high):
            end = start + length
            if end > len(view):
                continue
            window = view[start:end]
            ratio = difflib.SequenceMatcher(None, window, quote_view).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
                best_span = (start, end)

    if best_span is None or best_ratio < 0.92:
        return None

    start, end = best_span
    # Trim to the normalized-whitespace window boundaries where possible so
    # the returned span isn't padded with stray leading/trailing space.
    while start < end and view[start].isspace():
        start += 1
    while end > start and view[end - 1].isspace():
        end -= 1
    if start >= end:
        return None
    return QuoteMatch(start=start, end=end, fuzzy=True)


__all__ = [
    "QuoteMatch",
    "find_quote",
    "matching_view",
    "phrase_pattern",
]
