"""The numbers/currency/percent/duration token pattern shared by
``residual._candidate_tokens`` and ``validators._extract_values`` --
ordered most-specific-first so e.g. "36 months" matches whole rather than
falling through to the bare-number branch.
"""

from __future__ import annotations

import re

VALUE_TOKEN_RE = re.compile(
    r"[$€£]\s?\d[\d,]*(?:\.\d+)?%?"
    r"|\d[\d,]*(?:\.\d+)?\s?%"
    r"|\d[\d,]*(?:\.\d+)?\s*(?:day|days|month|months|year|years|week|weeks|hour|hours)\b"
    r"|\b\d[\d,]*(?:\.\d+)?\b",
    re.IGNORECASE,
)
