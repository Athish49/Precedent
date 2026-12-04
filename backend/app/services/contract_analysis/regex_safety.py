"""Static safety checks for user-supplied red-line regex patterns (task 1.9).

Catastrophic backtracking (ReDoS) is undecidable in general for arbitrary
patterns, so this module does not attempt to prove a pattern is safe. It
rejects anything *shaped* like a known-bad construct instead: a quantified
group that itself contains a quantifier (``(a+)+``), alternation inside a
quantified group (``(a|aa)+``), backreferences, an over-long pattern, or an
unknown/``x`` (verbose) flag letter. A rejected pattern is never compiled or
scanned — the caller treats it as "no match" and records why, instead of
risking the multi-second-plus blowup a pattern like ``(a+)+$`` causes against
pathological input.

Limitation: a bare ``?`` (0-or-1) is not itself treated as a nested
quantifier, since ``?`` is also how ``(?:...)``/``(?=...)``/etc. group-type
markers are spelled; distinguishing "nested optional" (`(a?)+`, also
ReDoS-prone, but far less commonly authored) from "this is just a
non-capturing group" would need a real parser. ``+``, ``*`` and ``{m,n}``
nested quantifiers — the shapes actually seen in red-line authoring and in
the audit's repro (``(a+)+$``) — are caught.
"""

from __future__ import annotations

import re

MAX_PATTERN_LENGTH = 200

# 'x' (VERBOSE) is deliberately excluded: it changes how whitespace and '#'
# are interpreted, which would silently change the meaning of a pattern
# authored without that in mind.
ALLOWED_FLAG_CHARS = frozenset("ims")

_BACKREF_RE = re.compile(r"\\[1-9]\d*|\\g<\w+>|\(\?P=\w+\)")
# Only *variable-length* repetition is flagged as a nested quantifier: '+',
# '*', or a '{m,n}'/'{m,}' range with a comma. An exact count like '{3}' is
# deterministic — repeating it ('(,\d{3})*', a thousands-separator group) is
# O(n), not the ambiguous-length nesting that causes catastrophic
# backtracking.
_NESTED_QUANTIFIER_RE = re.compile(r"[+*]|\{\d*,\d*\}")


def _find_groups(pattern: str) -> list[tuple[int, int]] | None:
    """Every ``(...)`` pair in *pattern* as ``(open_idx, close_idx)``.

    Returns ``None`` for unbalanced parentheses. Parens inside a character
    class (``[...]``) are literal and do not open or close a group.
    """
    stack: list[int] = []
    groups: list[tuple[int, int]] = []
    in_class = False
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if in_class:
            if ch == "]":
                in_class = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            i += 1
            continue
        if ch == "(":
            stack.append(i)
        elif ch == ")":
            if not stack:
                return None
            groups.append((stack.pop(), i))
        i += 1
    if stack:
        return None
    return groups


def _strip_group_prefix(body: str) -> str:
    """Drop a ``(?...)`` group-type marker, leaving just the group's content."""
    if not body.startswith("?"):
        return body
    if len(body) >= 2 and body[1] in ":=!":
        return body[2:]
    if body.startswith("?<=") or body.startswith("?<!"):
        return body[3:]
    if body.startswith("?P<"):
        close = body.find(">")
        if close != -1:
            return body[close + 1 :]
        return body
    if body.startswith("?P="):
        return ""  # named backreference, no nested content
    return body


def _strip_escapes_and_classes(text: str) -> str:
    """Remove escaped characters and whole ``[...]`` classes.

    Leaves structural regex syntax (groups, quantifiers, ``|``) intact so it
    can be scanned for nested-quantifier / alternation shapes without a
    stray ``+`` or ``|`` inside a literal class or an escape triggering a
    false positive.
    """
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "[":
            j = i + 1
            while j < n and text[j] != "]":
                if text[j] == "\\":
                    j += 1
                j += 1
            i = j + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _quantifier_after(pattern: str, pos: int) -> str | None:
    """The quantifier text starting at *pos*, or ``None`` if there isn't one."""
    if pos >= len(pattern):
        return None
    ch = pattern[pos]
    if ch in "+*?":
        length = 2 if pos + 1 < len(pattern) and pattern[pos + 1] == "?" else 1
        return pattern[pos : pos + length]
    if ch == "{":
        end = pattern.find("}", pos)
        if end == -1:
            return None
        body = pattern[pos + 1 : end]
        if body == "" or body == ",":
            return None
        if not re.fullmatch(r"\d*,?\d*", body):
            return None
        length = end - pos + 1
        if pos + length < len(pattern) and pattern[pos + length] == "?":
            length += 1
        return pattern[pos : pos + length]
    return None


def _is_repeating(quantifier: str) -> bool:
    """True when *quantifier* allows two or more repetitions (ReDoS-relevant).

    ``?`` (0-or-1) is not repeating. ``{m}`` (an exact count) is not
    repeating. ``+``, ``*`` and any ``{m,}``/``{m,n}`` with room for more
    than one match are.
    """
    core = quantifier[:-1] if quantifier.endswith("?") else quantifier
    if core in ("+", "*"):
        return True
    if core.startswith("{") and core.endswith("}"):
        body = core[1:-1]
        if "," not in body:
            return False  # exact count, e.g. {3}
        lo_s, _, hi_s = body.partition(",")
        if hi_s == "":
            return True  # unbounded, e.g. {2,}
        lo = int(lo_s) if lo_s else 0
        hi = int(hi_s)
        return hi - lo >= 1 or hi >= 2
    return False  # bare '?'


def validate_pattern(pattern: str, flags: str = "") -> list[str]:
    """Reasons *pattern*/*flags* are unsafe to compile; ``[]`` means safe.

    Exported for reuse by the playbook rule-save path (not wired up there by
    this task — that is a separate decision for the Playbook stream).
    """
    reasons: list[str] = []

    if len(pattern) > MAX_PATTERN_LENGTH:
        reasons.append(f"pattern longer than {MAX_PATTERN_LENGTH} characters")

    for ch in flags or "":
        if ch not in ALLOWED_FLAG_CHARS:
            reasons.append(f"unknown or disallowed flag letter: {ch!r}")

    if _BACKREF_RE.search(pattern):
        reasons.append("backreference is not allowed")

    groups = _find_groups(pattern)
    if groups is None:
        reasons.append("pattern has unbalanced parentheses")
        return reasons

    for start, end in groups:
        body = _strip_group_prefix(pattern[start + 1 : end])
        quantifier = _quantifier_after(pattern, end + 1)
        if quantifier is None or not _is_repeating(quantifier):
            continue
        clean = _strip_escapes_and_classes(body)
        if _NESTED_QUANTIFIER_RE.search(clean):
            reasons.append(f"nested quantifier in group at offset {start}")
        if "|" in clean:
            reasons.append(f"alternation under a repeating quantifier at offset {start}")

    return reasons
