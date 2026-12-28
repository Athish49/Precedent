"""Defined-term glossary extraction (plan §8 "Validators"; task 5.2 / N2).

Finds contract-defined terms by regex only — no LLM, no capitalised-word
guessing. Two patterns, matching both straight (``"``) and curly
(``“``/``”``) quotes:

1. ``"Confidential Information" means ...`` — the quoted term is directly
   followed by "means".
2. ``(the "Confidential Information")`` / ``(a "Effective Date")`` — the
   quoted term appears in a parenthetical right after "the"/"a"/"an".

``validators.py`` uses the resulting ``{term: definition_span}`` dict to
check whether a redline's replacement text drops a term the original
clause defined, or introduces one that was never actually defined
anywhere the glossary can see (as opposed to just being Capitalised).
"""

from __future__ import annotations

import re

# Any of these three characters may open or close a quoted term. This is
# deliberately permissive (it will accept a left curly quote closing a
# straight-quote-opened term) rather than strict pairing — the quotes
# themselves are never part of the returned term, and strict pairing would
# risk silently missing a real defined term over a typographic mismatch,
# which is the wrong direction to fail safe in (plan §0 item 10: missing a
# real definition is worse than being slightly permissive about which
# quote character closes it).
_QUOTE_CHARS = '"“”'
_QUOTED_TERM = rf"[{_QUOTE_CHARS}]([^{_QUOTE_CHARS}]{{1,120}}?)[{_QUOTE_CHARS}]"

_MEANS_RE = re.compile(_QUOTED_TERM + r"\s+means\b", re.IGNORECASE)
_PAREN_RE = re.compile(r"\(\s*(?:the|an?)\s+" + _QUOTED_TERM + r"\s*\)", re.IGNORECASE)


def defined_terms(text: str) -> dict[str, tuple[int, int]]:
    """Return ``{term: (start, end)}`` for every defined term found in *text*.

    ``(start, end)`` is the span of the whole matching construct (the
    quoted term plus "means"/the parenthetical), not just the term itself
    — a future caller wanting the definition's own text can slice
    ``text[start:end]``. When a term is matched by both patterns (defined
    with "means" and later restated parenthetically), the first match's
    span wins; which pattern matched is not part of this function's
    contract.

    Never raises on *text* that defines nothing — returns ``{}``.
    """
    terms: dict[str, tuple[int, int]] = {}
    for pattern in (_MEANS_RE, _PAREN_RE):
        for match in pattern.finditer(text):
            term = match.group(1).strip()
            if not term or term in terms:
                continue
            terms[term] = match.span()
    return terms
