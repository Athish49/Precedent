"""Post-redline residual risk (task 6.3 / N15, R7, D8).

Once a redline has a final ``replacement_text``, the risk picture it
actually leaves behind is not simply "the rung's declared zone" — the
model may have drifted from the rung's own canonical wording, left the
breaching value in place by accident, or (rarely) reintroduced a phrase one
of the rule's own red lines prohibits. This module computes, for one
addressed rule at a time, the *residual* zone: the worst of

1. the rung's own declared zone (``RulePosition.zone`` — already gated by
   the rule's own ``conditions`` at the point it was offered/selected, so
   this is read directly rather than re-derived);
2. a phrase/regex red-line rescan of the final text (reusing task 5.3's
   ``layer1_structural.find_red_line_matches``, negation guard included —
   a match always implies ``red``, mirroring
   ``evaluator.evaluate_finding``'s own step 1);
3. two presence checks, in the spirit of task 5.3's
   ``breaching_value_retained``: the originally-flagged breaching value
   must be *absent* from the final text, and the rung's own declared value
   (when one can be pinned down at all) must be *present* in it. Either
   failing implies ``red`` — a rung whose own promised number didn't
   actually make it into the text is not a real concession, and a
   breaching value that survived the edit is exactly what the redline was
   supposed to remove.

``basis`` is ``"partial"`` whenever the rule carries at least one red line
this module cannot deterministically rescan (anything other than
``condition_type in {"phrase", "regex"}`` — chiefly ``"semantic"``, which
needs an LLM judgement this pass never makes). A ``"partial"`` zone is a
*lower bound*: plan §0 item 10's fail-safe direction means this never
claims a clean, unqualified green when a semantic red line could still be
lurking unassessed. The caller (``generate.py``) is the one that turns
``basis == "partial"`` into the "green*" display marker at read time
(``redline_projection.py``) — this module only ever reports facts about
what it could and couldn't check.

Nothing here touches a session or calls an LLM; every function is a plain
value -> value computation over already-resolved playbook/flag objects, so
``generate.py`` can call it inline in its phase-3 persist loop, same as the
other deterministic helpers it already uses (``validators``, ``ladder``).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from app.services.contract_analysis import layer1_structural
from app.services.contract_analysis import parameter_values as pv
from app.services.redline import ladder, templates

_DETERMINISTIC_RED_LINE_TYPES = frozenset({"phrase", "regex"})
_ZONE_RANK = {"green": 0, "yellow": 1, "red": 2}


def _worse(a: str | None, b: str | None) -> str | None:
    if a is None:
        return b
    if b is None:
        return a
    return a if _ZONE_RANK.get(a, 0) >= _ZONE_RANK.get(b, 0) else b


def red_line_requires_approval(red_line: Any | None, final_text: str) -> bool:
    """Whether *final_text* still needs approval against a single *red_line*,
    with no rule/position behind it at all -- the true ungoverned/red-
    line-only path (``operations.record_decision``'s "modified" handling for
    a flag whose ``position_id`` is ``None``). ``compute_residual`` can't be
    reused here: its very first check returns ``None`` outright when
    ``rule is None``, and a ruleless flag has no ``rule.red_lines`` to even
    rescan via :func:`_red_line_rescan`. This is the same deterministic
    phrase/regex rescan, applied to the one red line the flag itself points
    at (``Flag.red_line_id``) instead of iterating a rule's collection.

    ``True`` (needs approval) when:

    - *red_line* is ``None`` -- the row has since been deleted/unresolvable;
      never treated as "nothing to check", per plan §0 item 10's fail-safe
      direction.
    - its own ``condition_type`` is anything other than ``phrase``/``regex``
      (chiefly ``"semantic"``) -- this module cannot deterministically
      rescan it, so an edit against it is never positively cleared, exactly
      the same "unverified is not a pass" treatment ``compute_residual``'s
      own ``basis == "partial"`` gives a rule that carries one.
    - a deterministic phrase/regex red line still matches *final_text*
      (``layer1_structural.find_red_line_matches``, negation guard
      included).

    ``False`` only when *red_line* is a resolved phrase/regex red line and
    it does NOT match -- a real, positive clearance.
    """
    if red_line is None:
        return True
    if getattr(red_line, "condition_type", None) not in _DETERMINISTIC_RED_LINE_TYPES:
        return True
    return bool(layer1_structural.find_red_line_matches(final_text, red_line))


def has_semantic_red_lines(rule: Any | None) -> bool:
    """True when *rule* carries at least one red line this module cannot
    deterministically rescan (plan §R7: "basis=partial when the rule has
    semantic (non-phrase/regex) red lines")."""
    if rule is None:
        return False
    red_lines = getattr(rule, "red_lines", None) or []
    return any(
        getattr(red_line, "condition_type", None) not in _DETERMINISTIC_RED_LINE_TYPES
        for red_line in red_lines
    )


def _red_line_rescan(final_text: str, rule: Any) -> tuple[str | None, list[str]]:
    """Task 5.3 / N4 re-check, reused: every deterministic (phrase/regex)
    red line this rule carries, re-matched against *final_text* with the
    negation guard. A match always implies ``red`` (mirrors
    ``evaluator.evaluate_finding``'s own step 1: "a red line matches ->
    red", regardless of ``action``). Returns ``(None, [])`` when nothing
    matched — "no finding", never a guessed green.
    """
    matched_keys: list[str] = []
    for red_line in getattr(rule, "red_lines", None) or []:
        if getattr(red_line, "condition_type", None) not in _DETERMINISTIC_RED_LINE_TYPES:
            continue
        if layer1_structural.find_red_line_matches(final_text, red_line):
            matched_keys.append(getattr(red_line, "key", None))
    return ("red" if matched_keys else None), matched_keys


# ---------------------------------------------------------------------------
# Presence checks (task 5.3 / N4's breaching_value_retained logic, reused
# for a related-but-distinct purpose: this is the final-state check, not
# the pre-persist validation gate validators.py runs).
# ---------------------------------------------------------------------------

_WHITESPACE_RE = re.compile(r"\s+")
_CURLY_DOUBLE = {ord("“"): '"', ord("”"): '"'}
_CURLY_SINGLE = {ord("‘"): "'", ord("’"): "'"}

# Same shape as validators.py's private `_VALUE_RE` -- numbers/currency/
# percent/durations, most-specific-first so e.g. "36 months" matches whole
# rather than falling through to the bare-number branch. Duplicated rather
# than imported (validators.py is not in this task's Owns list, and this is
# a small, self-contained, pure regex).
_VALUE_TOKEN_RE = re.compile(
    r"[$€£]\s?\d[\d,]*(?:\.\d+)?%?"
    r"|\d[\d,]*(?:\.\d+)?\s?%"
    r"|\d[\d,]*(?:\.\d+)?\s*(?:day|days|month|months|year|years|week|weeks|hour|hours)\b"
    r"|\b\d[\d,]*(?:\.\d+)?\b",
    re.IGNORECASE,
)


def _normalize_value(value: str) -> str:
    """Same normalisation as ``validators._normalize_value``: strip
    thousands separators, collapse whitespace, casefold — so "$1,000" and
    "$1000", or "36 Months" and "36 months", compare equal. Duplicated
    rather than imported from ``validators.py`` (not in this task's Owns
    list) — it is a small, self-contained, pure string helper.
    """
    text = unicodedata.normalize("NFKC", value)
    text = text.translate(_CURLY_DOUBLE).translate(_CURLY_SINGLE)
    text = text.replace(",", "")
    text = _WHITESPACE_RE.sub(" ", text).strip().lower()
    return text


def _literal_value_present(value: str, text: str) -> bool:
    if not value or not text:
        return False
    return _normalize_value(value) in _normalize_value(text)


# ---------------------------------------------------------------------------
# The rung's own value.
# ---------------------------------------------------------------------------


def deciding_parameter(flag: Any, rule: Any | None) -> Any | None:
    """The single rule parameter *flag*'s own extracted value belongs to,
    or ``None`` when that isn't unambiguous (no rule, no
    ``parameter_values``, or more than one key) — mirrors
    ``generate.py``'s own ``deciding_parameter`` resolution for the
    validators-time re-check (task 5.3 / N4), reused here for the same
    "never guess which of several values" fail-safe reason.
    """
    if rule is None:
        return None
    values = getattr(flag, "parameter_values", None)
    if not values or len(values) != 1:
        return None
    (only_key,) = values.keys()
    return next((p for p in (getattr(rule, "parameters", None) or []) if p.key == only_key), None)


def _candidate_tokens(text: str) -> list[str]:
    return [m.group(0).strip() for m in _VALUE_TOKEN_RE.finditer(text)]


def rung_value(parameter: Any | None, position: Any | None, rule: Any | None) -> str | None:
    """The offered rung's own declared value for *parameter*, as the raw
    text token it should appear as verbatim in the final replacement
    (never the parsed/normalised form -- a ``duration_days`` parameter's
    ``ParsedValue.value`` is day-converted, e.g. "24 months" -> 720, which
    would never literally appear in text written in months; the presence
    check below needs the human-readable token, not the comparison value).

    Task 8.7's ``rule_position.parameter_values`` wins when it carries a
    usable entry for *parameter*'s key (validated by
    ``parameter_values.parse_parameter_value`` so a non-numeric/garbage
    stored value is never trusted as "the" rung value). Otherwise, task
    6.2's ``templates.template_substitutions`` diffs rung 0's own language
    against *position*'s, and each changed hunk's ``inserted`` text is
    scanned for a parseable token — the rung-0-to-rung-n word diff this
    rule's own fallback-ladder authoring produced, reused exactly as plan
    §R7 says ("until [U9] lands"; U9 has landed, so this is the fallback
    path, not the primary one, but 6.2's machinery is still reused for
    it). As a last resort (the rung is rung 0 itself, so there is no diff;
    ``template_substitutions`` rejected the pair as too different; or
    neither hunk produced a parseable token), *position*'s own full
    ``language`` text is scanned directly — the same "parse a candidate
    token out of the text" idiom ``validators._candidate_zone`` already
    uses for the zone re-check.

    ``None`` when nothing above produces a value: skip the presence check
    entirely rather than inventing a number to look for (plan §0 item 10).
    """
    if parameter is None or position is None:
        return None
    value_type = getattr(parameter, "value_type", None)
    if not value_type:
        return None
    unit = getattr(parameter, "unit", None)

    def _valid(token: str) -> bool:
        return pv.parse_parameter_value(token, value_type, unit) is not None

    stored = getattr(position, "parameter_values", None) or {}
    raw = stored.get(getattr(parameter, "key", None))
    if raw is not None and not isinstance(raw, bool):
        candidate = str(raw)
        if _valid(candidate):
            return candidate

    rung0 = ladder.preferred_position(rule)
    rung0_text = getattr(rung0, "language", None) if rung0 is not None else None
    position_text = getattr(position, "language", None)
    if rung0_text and position_text and rung0_text != position_text:
        for hunk in templates.template_substitutions(rung0_text, position_text) or []:
            for token in _candidate_tokens(hunk.get("inserted", "")):
                if _valid(token):
                    return token

    if position_text:
        for token in _candidate_tokens(position_text):
            if _valid(token):
                return token

    return None


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def compute_residual(
    rule: Any | None,
    position: Any | None,
    flag: Any | None,
    final_text: str,
    *,
    flagged_quote: str | None = None,
) -> dict | None:
    """One ``rationale.residual[rule_key]`` entry for *rule*.

    Args:
        rule: The ``ResolvedRule`` this entry is for. ``None`` means there
            is no rule to report on at all (the ungoverned red-line path)
            -- returns ``None``, never a fabricated entry.
        position: The rung actually tied to *rule* for this redline (the
            rung it opened/settled at for the primary rule; the flag's own
            already-matched rung for a secondary rule, since no ladder
            selection ever ran for it). May be ``None``.
        flag: The flag this rule's own residual is being assessed for --
            supplies the ``zone`` fallback (when *position* is ``None``)
            and ``parameter_values`` (for :func:`deciding_parameter`).
        final_text: The redline's own final, persisted ``replacement_text``
            (the full level-1 clause, after any task 5.8 splice) -- the
            text this residual is actually about.
        flagged_quote: The exact breaching phrase this flag was raised
            against (``llm_call.verified_quote``'s output -- callers
            resolve this themselves since it needs the clause text/offset,
            which this module deliberately stays free of). ``None`` skips
            the breaching-value-retained check entirely (no quote was
            anchored) -- never a false positive from guessing.

    Returns:
        ``{"zone": ..., "basis": "full"|"partial", "checks": {...}}``, or
        ``None`` when there isn't even a baseline zone to start from (no
        rule, or neither *position* nor *flag* carries one) -- plan §0
        item 10's fail-safe direction: no entry beats an invented one.
    """
    if rule is None:
        return None

    declared_zone = getattr(position, "zone", None) if position is not None else None
    if declared_zone is None:
        declared_zone = getattr(flag, "zone", None)
    if declared_zone is None:
        return None

    worst = declared_zone
    checks: dict[str, Any] = {"declared_zone": declared_zone}

    red_line_zone, matched_keys = _red_line_rescan(final_text, rule)
    if matched_keys:
        checks["red_line_rescan"] = matched_keys
        worst = _worse(worst, red_line_zone)

    if flagged_quote:
        retained = _literal_value_present(flagged_quote, final_text)
        checks["breaching_value_retained"] = retained
        if retained:
            worst = _worse(worst, "red")

    parameter = deciding_parameter(flag, rule)
    value = rung_value(parameter, position, rule)
    if value is not None:
        present = _literal_value_present(value, final_text)
        checks["rung_value_present"] = present
        if not present:
            worst = _worse(worst, "red")

    basis = "partial" if has_semantic_red_lines(rule) else "full"
    return {"zone": worst, "basis": basis, "checks": checks}
