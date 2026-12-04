"""Tests for the red-line regex safety heuristics (task 1.9).

These are shape-based heuristics, not a proof of safety: they reject the
known-bad shapes the audit reproduced (nested quantifier, alternation under
a repeating quantifier, backreferences, over-long patterns, disallowed flag
letters) and leave ordinary authored patterns alone.
"""

from __future__ import annotations

import re
import time

import pytest

from app.services.contract_analysis.regex_safety import (
    ALLOWED_FLAG_CHARS,
    validate_pattern,
)

# ---------------------------------------------------------------------------
# Known catastrophic-backtracking shapes (the audit's repro and relatives)
# ---------------------------------------------------------------------------


def test_nested_quantifier_rejected() -> None:
    reasons = validate_pattern(r"(a+)+$")
    assert reasons
    assert any("nested quantifier" in r for r in reasons)


def test_nested_quantifier_actually_catastrophic_without_the_guard() -> None:
    """Confirms the audit's repro is still slow if compiled unguarded,
    so the guard above is rejecting something real, not a phantom risk."""
    pattern = re.compile(r"(a+)+$")
    text = "a" * 28 + "!"
    start = time.monotonic()
    assert pattern.search(text) is None
    elapsed = time.monotonic() - start
    assert elapsed > 1.0  # pathological; confirms this needed rejecting


def test_alternation_under_quantifier_rejected() -> None:
    reasons = validate_pattern(r"(a|aa)+$")
    assert reasons
    assert any("alternation" in r for r in reasons)


def test_nested_quantifier_with_bounded_range_rejected() -> None:
    reasons = validate_pattern(r"(a+){2,5}")
    assert any("nested quantifier" in r for r in reasons)


def test_backreference_rejected() -> None:
    assert any("backreference" in r for r in validate_pattern(r"(foo)\1"))
    assert any("backreference" in r for r in validate_pattern(r"(?P<x>foo)(?P=x)"))
    assert any("backreference" in r for r in validate_pattern(r"(foo)\g<1>"))


def test_overlong_pattern_rejected() -> None:
    reasons = validate_pattern("a" * 201)
    assert any("200" in r for r in reasons)


def test_pattern_at_length_limit_allowed() -> None:
    assert validate_pattern("a" * 200) == []


def test_unknown_flag_letter_rejected() -> None:
    reasons = validate_pattern("abc", flags="z")
    assert any("flag" in r for r in reasons)


def test_verbose_flag_rejected() -> None:
    reasons = validate_pattern("abc", flags="x")
    assert any("flag" in r for r in reasons)


def test_allowed_flags_pass() -> None:
    assert "i" in ALLOWED_FLAG_CHARS
    assert "m" in ALLOWED_FLAG_CHARS
    assert "s" in ALLOWED_FLAG_CHARS
    assert "x" not in ALLOWED_FLAG_CHARS
    assert validate_pattern("abc", flags="ims") == []


def test_unbalanced_parentheses_rejected() -> None:
    assert any("parenthes" in r for r in validate_pattern("("))
    assert any("parenthes" in r for r in validate_pattern("abc)"))


# ---------------------------------------------------------------------------
# Patterns that must stay valid (typical red-line authoring)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "pattern",
    [
        r"laws? of the (jurisdiction|country) in which .{0,40} incorporated",
        r"set[- ]off against fees",
        r"(?:shall|will)\s+not\s+be\s+liable",
        r"\bunlimited\s+liability\b",
        r"source code escrow",
        r"liability\s+cap\s+of\s+\$?\d{1,3}(,\d{3})*",
        r"(cap|ceiling)\s+of\s+\$?\d+",
    ],
)
def test_typical_authored_patterns_pass(pattern: str) -> None:
    assert validate_pattern(pattern, flags="i") == []


def test_optional_group_not_flagged_as_nested_quantifier() -> None:
    """A group with no quantifier at all (``(a|b)`` alone) is never
    'under a repeating quantifier' regardless of what's inside it."""
    assert validate_pattern(r"(a|b)\s+other") == []


def test_single_count_quantifier_not_flagged() -> None:
    """``{1}``/``{3}`` is an exact count, not 'repeating'."""
    assert validate_pattern(r"(ab){3}") == []
    assert validate_pattern(r"(ab){1}") == []
