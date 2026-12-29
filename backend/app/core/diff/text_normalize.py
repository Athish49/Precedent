"""Curly-quote/dash folding shared by the clause aligner and clause matcher.

Both modules build on this same table + whitespace pattern but diverge
after it — the aligner only folds quotes/dashes and collapses whitespace
(comparing conservatively, see ``aligner.normalize_for_compare``), while
the clause matcher also strips leading numbering labels, folds
cross-references, and lowercases (fuzzy *identity* matching, see
``clause_matching.normalize_text``). Only this shared prefix is factored
out; each caller's own divergent steps stay where they are.
"""

from __future__ import annotations

import re

QUOTE_DASH_TRANSLATION = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201a": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u201e": '"',
        "\u2013": "-",
        "\u2014": "-",
        "\u2212": "-",
    }
)

WHITESPACE_RE = re.compile(r"\s+")
