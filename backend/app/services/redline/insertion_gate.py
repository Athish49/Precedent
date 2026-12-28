"""Task 9.6 (plan §R5 / N6 gate): the five deterministic conditions that
decide whether a red ``missing`` flag may ever become an auto-inserted
clause -- and the one explicit edge case (a near-empty heading) that is
routed to ``append`` instead.

This module is deliberately standalone, like task 5.9's ``anchors.py``:
nothing calls it from a production path yet. Task 9.7 (not this task)
builds the actual insertion/append text and wires a call to
``evaluate_insertion_gate`` into ``generate.py``, gated by the (currently
empty) ``Settings.redline_insertion_families`` allowlist.

Plan §R5, "N6 gate (deterministic)" -- quoted in full, this module's only
authority for what the five conditions are:

    Insert a clause only when all five hold:
    1. The flag is red `missing`, never `unverified_missing`.
    2. The family is on a per-family allowlist.
    3. An operative-pattern search over the bodies of every level>=2 and
       `other` clause, excluding definitions, recitals and the preamble,
       finds nothing.
    4. Any heading that matches the family has a body under 40 characters.
       That case is treated as missing but routed to **append**, not
       insert.
    5. No `section_not_anchored` warning names the family.

Condition 4 reads as a routing override, not a plain AND term: when a
heading nominally belonging to the family exists but is empty/near-empty
(the "08 SAFEGUARDS" fixture case -- a heading with nothing under it but a
drafting Gap Note), the right answer is "append the rung-0 language to
that existing, mostly-empty section", not "the family is absent, insert a
brand new one". "A heading with a body under 40 characters -> append,
not insert" (task 9.6's spec) is a specific, named edge case within the
five conditions, not an independent sixth test.

Evaluation order is 1 -> 2 -> 5 -> 4 -> 3, not the plan's 1/2/3/4/5
listing order: conditions 2 (allowlist) and 5 (anchored) are checked
*before* condition 4's append route, not only before the final insert.
Append is just as much an automated action as insert -- the whole
mechanism is "insertion stays disabled" until a family is enabled -- so
a non-allowlisted or unanchored family must get neither, and condition
4 must not short-circuit past that gate. Condition 3 stays last because
it is the most expensive check (a regex scan over every candidate
clause) and only insert (never append, which condition 4 already
decided) needs it.

Ground rule 6 (fail-safe): a false insert is worse than a missed one at
this gate-only stage, so every ambiguous or under-specified case below
resolves to ``skip`` (no auto action -- the flag stays exactly as it is
today, awaiting a human), never to ``insert``. Fail-closed choices this
module makes, beyond the literal §R5 wording, all called out again in
the task report:

- Condition 3 ("an operative-pattern search ... finds nothing") is
  vacuously true for any family with no seeded ``presence_patterns``
  (migration 035 seeded only 7 of 31+ families). Treating "nothing to
  search with" as "search found nothing" would pass condition 3 for every
  unseeded family by default, which is exactly the false-insert risk this
  gate exists to prevent. This module instead treats "no patterns for this
  family" as a failure of condition 3 (``reason="no_patterns"``), not a
  pass.
- A heading-match or pattern-match ``re.error`` (a malformed pattern)
  is treated as "no match", never as a crash -- same policy
  ``clause_typing``/``layer1_structural`` already use for the same regex
  table.
- Condition 4: a heading matching the family with a *real* body (>=40
  chars, not under it) returns ``skip``, not "fall through and maybe
  insert anyway" -- a section plausibly dedicated to the family with
  real content is the opposite signal from "absent"; inserting a second
  one would duplicate it. The plan text is silent on this case; §R5 only
  names the under-40 sub-case explicitly.
- More than one heading matching the same family (``condition4_skip
  :ambiguous_heading_match``) also resolves to ``skip`` -- there is no
  principled way to pick which one to append to.
- Condition 4's heading match is exact word-token containment only, no
  fuzzy fallback -- see the comment block right after this module's
  imports for why a fuzzy version was tried, found to produce far more
  false matches than intended ones across the full set of real seed
  headings (103 hits against 61 sensible ones), and removed.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

# Condition 4's heading match (see ``_heading_matches_family``) is exact
# word-token containment only -- every word of the family key, a real
# ``clause_family.synonym``, or a required rule_key's trailing segment
# must appear as a whole word in the heading. An earlier version of this
# module added a ``rapidfuzz.fuzz.token_set_ratio`` fallback (to catch a
# heading that names the issue loosely, e.g. "ACCESS BY THE SECRETARY"
# for ``audit.hhs_access``), but a full sweep of every real heading in
# the 12 Halcyon seed contracts against every family's synonyms and rule
# tails (not just the handful this module was first tested against) found
# dozens of nonsense matches at any cutoff that still caught the two
# intended cases -- e.g. "WAIVER" fuzzy-matching ``dispute_resolution``,
# "SERVICES"/"SUPPORT SERVICES" matching ``suspension``, "TERM AND
# TERMINATION" matching ``force_majeure``. Per ground rule 6 (a false
# insert/append is worse than a missed one), exact containment only was
# the right call: it is far more conservative, and the two cases fuzzy
# matching existed for (``audit.hhs_access``, ``data_protection
# .individual_rights_support``) now correctly fall through to condition 3
# instead, which fails closed to ``skip`` (no seeded presence_patterns
# for either family) rather than guessing -- see the task 9.6 report and
# missing_expected.yaml's header for the concrete effect on those two
# entries.

# ---------------------------------------------------------------------------
# Shared constants
# ---------------------------------------------------------------------------

# Condition 3's "excluding definitions, recitals and the preamble". This
# taxonomy (migrations 010/016) has no separate "recitals" family -- a
# contract's recitals are segmented under ``preamble`` -- so excluding
# ``preamble`` covers the plan's "recitals" exclusion too; see this
# module's docstring and the task report for why no separate key exists.
_EXCLUDED_FAMILIES = frozenset({"definitions", "preamble"})

# Condition 4's threshold, verbatim from the plan.
_SHORT_BODY_MAX_CHARS = 40

_HEADING_PREFIX_RE = re.compile(r"^(?:article|section)\s+\d+[a-z]?\s*[-:.)]*\s*", re.IGNORECASE)
_NUMERIC_PREFIX_RE = re.compile(r"^\d+(?:\.\d+)*\s*[-:.)]*\s*")


def _tokenize(text: str) -> set[str]:
    """Split on any run of non-alphanumeric characters (not just
    whitespace/underscore/hyphen), so trailing punctuation ("SAFEGUARDS.")
    or an em dash never fuses two words into one token, and -- just as
    importantly -- a short token like "nda" never survives as a
    substring match inside an unrelated word ("standards", "mandate").
    ``_matches_any`` relies on this being real word tokens, not substrings.
    """
    return {tok for tok in re.split(r"[^a-z0-9]+", text.lower()) if tok}


def _family_token_sets(
    family: str, synonyms: Iterable[str], required_rule_keys: Iterable[str]
) -> list[set[str]]:
    """Every token set that counts as "this heading names *family*":
    the bare family key's own words, each real ``clause_family.synonym``,
    and the trailing ``clause_issue`` segment of each required rule_key
    (e.g. ``security.safeguards`` -> ``{"safeguards"}``) -- the last one
    is what lets a heading literally titled "SAFEGUARDS" match the
    ``security`` family even though "safeguards" is not itself a family
    synonym (the 08 fixture's actual shape).
    """
    sets = [_tokenize(family.replace("_", " "))]
    for syn in synonyms:
        sets.append(_tokenize(syn))
    for rule_key in required_rule_keys:
        tail = rule_key.rsplit(".", 1)[-1]
        sets.append(_tokenize(tail.replace("_", " ")))
    return [s for s in sets if s]


def _matches_any(haystack_tokens: set[str], token_sets: list[set[str]]) -> bool:
    """True if any candidate token set is wholly contained in
    *haystack_tokens* -- real set containment, word by word, not a
    substring check on the raw string (which is what let "nda" match
    "standards" before this was fixed; see ``_tokenize``'s docstring).
    """
    return any(tokens <= haystack_tokens for tokens in token_sets)


def _heading_matches_family(
    heading: str, family: str, synonyms: Iterable[str], required_rule_keys: Iterable[str]
) -> bool:
    """True if *heading* (already lower-cased title/heading_text) plausibly
    names *family* -- used only for condition 4 (the short-body/append
    edge case), never for conditions 2/3/5.

    Exact word-token containment only (every word of the family key, a
    real ``clause_family.synonym``, or a required rule_key's trailing
    segment appears, as whole words, in the heading) -- see the comment
    block right after this module's imports for why a fuzzy fallback
    was tried and dropped.
    """
    if not heading:
        return False
    heading_tokens = _tokenize(heading)
    if not heading_tokens:
        return False
    token_sets = _family_token_sets(family, synonyms, required_rule_keys)
    return _matches_any(heading_tokens, token_sets)


def _heading_body(text: str, title: str | None, heading_text: str | None) -> str:
    """The clause's body with its own heading line stripped off, so a
    heading like "4. SAFEGUARDS" with nothing else does not count its own
    title's characters toward the 40-char threshold.
    """
    body = text or ""
    for candidate in (heading_text, title):
        if candidate and body.lstrip().startswith(candidate.strip()):
            body = body.lstrip()[len(candidate.strip()) :]
            break
    body = _HEADING_PREFIX_RE.sub("", body.lstrip())
    body = _NUMERIC_PREFIX_RE.sub("", body)
    return body.strip()


def _clause_field(clause: object, name: str, default: object = None) -> object:
    return getattr(clause, name, default)


# ---------------------------------------------------------------------------
# Decision
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GateDecision:
    """The gate's verdict for one ``(flag, family)`` pair.

    ``action`` is one of ``"insert"``, ``"append"`` or ``"skip"``
    (``"skip"`` means: do nothing -- the flag stays exactly as it is
    today, pending a human). ``reasons`` lists every condition that was
    evaluated and its outcome, most specific first, for diagnostics and
    for the CI harness that measures the per-family false-insert rate.
    ``target_ordinal`` is set only for ``"append"``: the ordinal of the
    near-empty heading clause the rung-0 language would be appended to.
    """

    action: str
    reasons: tuple[str, ...]
    family: str
    target_ordinal: int | None = None


def _pattern_search(patterns: Sequence[str] | None, clauses: Sequence[object]) -> bool:
    """True if any *patterns* regex matches any candidate clause's text."""
    if not patterns:
        return False
    for pattern in patterns:
        try:
            compiled = re.compile(pattern, re.IGNORECASE)
        except re.error:
            continue
        for clause in clauses:
            text = _clause_field(clause, "text", "") or ""
            try:
                if compiled.search(text):
                    return True
            except re.error:
                continue
    return False


def evaluate_insertion_gate(
    *,
    flag_type: str,
    zone: str,
    family: str,
    required_rule_keys: Sequence[str] = (),
    allowlist: Sequence[str] = (),
    clauses: Sequence[object] = (),
    presence_patterns: Mapping[str, Sequence[str]] | None = None,
    family_synonyms: Sequence[str] = (),
    unanchored_families: Iterable[str] = (),
) -> GateDecision:
    """Evaluate plan §R5's five deterministic N6-gate conditions.

    *flag_type*/*zone* are the flag's own fields (``"missing"`` /
    ``"unverified_missing"``, ``"red"`` / ``"yellow"``/...).
    *required_rule_keys* is the flag's ``detail["required_rule_keys"]``.
    *allowlist* is ``Settings.redline_insertion_families`` (empty today).
    *clauses* is every clause in the document -- any level, any type; this
    function does its own filtering per condition, the same shape
    ``_check_missing``'s ``all_clauses`` argument already has, so a real
    caller (task 9.7) can pass that list directly. *presence_patterns* is
    the family -> regex-list map (``FamilyIndex.presence_patterns``, from
    ``clause_family.presence_patterns``, migration 035). *family_synonyms*
    is that family's ``clause_family.synonyms``. *unanchored_families* is
    ``layer1_structural.unanchored_families_from_warnings``'s result.

    Returns a ``GateDecision``. Never raises on malformed input data
    (a bad regex, missing fields) -- those fail closed to ``"skip"``,
    per ground rule 6.
    """
    reasons: list[str] = []

    # Condition 1: red `missing`, never `unverified_missing` (or any other
    # flag_type/zone). This supersedes everything else -- an
    # unverified_missing flag is never a gate candidate at all.
    if flag_type != "missing" or zone != "red":
        reasons.append("condition1_fail:not_red_missing")
        return GateDecision(action="skip", reasons=tuple(reasons), family=family)
    reasons.append("condition1_pass:red_missing")

    # Condition 2: per-family allowlist. Checked before condition 4's
    # append route, not after -- append is an automated action exactly
    # like insert (the whole mechanism is "insertion stays disabled"
    # until a family is enabled), so a non-allowlisted family must never
    # get either action, regardless of what condition 4 would otherwise
    # route it to.
    if family not in allowlist:
        reasons.append("condition2_fail:not_allowlisted")
        return GateDecision(action="skip", reasons=tuple(reasons), family=family)
    reasons.append("condition2_pass:allowlisted")

    # Condition 5: no section_not_anchored warning names the family.
    # Also checked before condition 4's append route for the same reason:
    # an unanchored family is exactly the case where we don't trust our
    # own read of the document structure enough to touch it at all, append
    # included.
    if family in set(unanchored_families):
        reasons.append("condition5_fail:unanchored")
        return GateDecision(action="skip", reasons=tuple(reasons), family=family)
    reasons.append("condition5_pass:anchored")

    excluded = _EXCLUDED_FAMILIES

    def _is_condition3_candidate(c: object) -> bool:
        if _clause_field(c, "clause_type", "other") in excluded:
            return False
        level = int(_clause_field(c, "level", 1) or 1)
        return level >= 2 or _clause_field(c, "clause_type", "other") == "other"

    candidate_clauses = [c for c in clauses if _is_condition3_candidate(c)]
    heading_clauses = [
        c
        for c in clauses
        if _clause_field(c, "clause_type", "other") not in excluded
        and (_clause_field(c, "title") or _clause_field(c, "heading_text"))
    ]

    # Condition 4: a heading matching the family with a short (<40 char)
    # body routes to append. A heading matching the family with a *real*
    # body (>=40 chars) is the opposite signal from what condition 3
    # tests for the same family's sentences scattered elsewhere: it means
    # a section plausibly dedicated to this family already exists with
    # real content, so inserting a second, brand-new clause for the same
    # family would duplicate it. Fail-safe (ground rule 6): skip, never
    # insert, in that case.
    matches: list[object] = []
    for clause in heading_clauses:
        haystack = " ".join(
            filter(
                None,
                (
                    str(_clause_field(clause, "title") or ""),
                    str(_clause_field(clause, "heading_text") or ""),
                ),
            )
        ).lower()
        if _heading_matches_family(haystack, family, family_synonyms, required_rule_keys):
            matches.append(clause)

    if len(matches) > 1:
        # Ambiguous -- more than one heading nominally names this family.
        # Fail-safe: skip rather than guess which one to append to.
        reasons.append("condition4_skip:ambiguous_heading_match")
        return GateDecision(action="skip", reasons=tuple(reasons), family=family)

    if len(matches) == 1:
        clause = matches[0]
        body = _heading_body(
            str(_clause_field(clause, "text", "") or ""),
            _clause_field(clause, "title"),  # type: ignore[arg-type]
            _clause_field(clause, "heading_text"),  # type: ignore[arg-type]
        )
        if len(body) < _SHORT_BODY_MAX_CHARS:
            reasons.append("condition4_route:short_heading_body")
            return GateDecision(
                action="append",
                reasons=tuple(reasons),
                family=family,
                target_ordinal=_clause_field(clause, "ordinal"),  # type: ignore[arg-type]
            )
        reasons.append("condition4_skip:heading_has_body")
        return GateDecision(action="skip", reasons=tuple(reasons), family=family)

    reasons.append("condition4_pass:no_matching_heading")

    # Condition 3: operative-pattern search over every level>=2/`other`
    # clause (excluding definitions/recitals/preamble). Fails closed when
    # the family has no seeded patterns at all -- see module docstring.
    patterns = (presence_patterns or {}).get(family)
    if not patterns:
        reasons.append("condition3_fail:no_patterns")
        return GateDecision(action="skip", reasons=tuple(reasons), family=family)
    if _pattern_search(patterns, candidate_clauses):
        reasons.append("condition3_fail:pattern_found")
        return GateDecision(action="skip", reasons=tuple(reasons), family=family)
    reasons.append("condition3_pass:no_pattern_match")

    return GateDecision(action="insert", reasons=tuple(reasons), family=family)
