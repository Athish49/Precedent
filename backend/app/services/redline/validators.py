"""Deterministic redline validators (plan §8 "Validators"; task 5.2 / P2-D + N2).

``check`` runs a fixed set of regex/rule-based checks against a proposed
replacement — never another LLM call (plan: "Do not: add an LLM judge").
Two outcomes:

- A **hard fail** (``hard_fail`` not ``None``): the replacement is empty,
  or identical to the original after normalisation. Both callers
  (``generate.py``'s phase-2 LLM path, ``operations.refine``) retry the LLM
  call exactly once on a hard fail; if it is still empty after that retry,
  ``RedlineValidationError`` is the signal to never persist it (plan §0
  item 10: an empty replacement must never be written to a redline). An
  identical-after-retry replacement is not raised — it is allowed to
  persist, with the hard-fail code recorded in
  ``rationale.validation_warnings``, since a genuinely unchanged clause is
  sometimes the correct answer (e.g. a refine instruction that asks to
  "keep it as-is").
- **Warnings** (always a list, possibly empty): numbers/currency/percent/
  durations present in the original but missing from both the replacement
  and the position language; defined terms (from the glossary, never
  capitalised-word guessing) dropped from or newly introduced into the
  replacement; unfilled ``[X]``/``{{var}}`` placeholders; an alternative
  whose text is identical to the replacement; a ``Section N(.M)``/
  ``Clause N`` cross-reference in the replacement that was not present
  (in any form) in the original or the position language, or that does
  not resolve against the contract's own ``section_number``s (task 5.4 /
  N5) -- ``Article N of GDPR``-style external references are never
  flagged.

Two more warning codes exist, produced by ``app.services.redline.targeting``
(``repair_heading``/``heading_dropped``), not by ``check`` itself, but
listed here for the same reason every code above is -- so they are
discoverable the same way. Both are purely advisory, never a hard fail:

- ``heading_changed``: a redline's replacement/alternative text starts
  with something else short and heading-shaped instead of the clause's
  own original heading -- a deliberate rewrite of the heading itself,
  left untouched. Set by ``generate.py``'s/``operations.py``'s call sites
  of ``targeting.repair_heading``.
- ``heading_dropped``: a reviewer-typed ``outcome="modified"`` edit
  (``operations.record_decision``) drops the clause's own heading the way
  ``targeting.repair_heading``'s own case 4 would -- read-only (the
  reviewer's text is never rewritten); set via ``targeting.heading_dropped``.

A third, separate code, also produced by ``targeting`` and also purely
advisory (never a hard fail, never repaired/rewritten -- detection only):

- ``subclause_marker_missing``: a genuine inline sub-item marker
  ("6.1"/"6.2"/"(a)"/"(b)"/...) that the clause's own ORIGINAL full text
  carried is missing from the final text -- warns whenever any original
  label is absent, including when the surviving items were relabelled
  to a different numbering scheme (e.g. "(a)(b)" restyled to "(i)(ii)"),
  since a cross-reference to the old labels elsewhere in the contract
  would silently break either way; never raised merely because items
  were legitimately added, or because the same labels simply shifted
  position with no label actually missing. Set by
  ``targeting.subclause_markers_missing``, wired into the same
  ``generate.py``/``operations.py`` call sites as the two heading codes
  above (the final heading-repair pass in ``generate.py``'s
  ``_generate_render_and_open``, ``operations._apply_rung_change``,
  ``operations.refine``, and ``operations.record_decision``'s
  ``outcome="modified"`` handling).

A silent, successful restoration of a heading a model simply forgot
(``targeting.repair_heading``'s own case 4, for a *generated* replacement)
deliberately produces NO warning code at all -- seeing every single
auto-repaired redline flagged, and consequently blocked behind
``operations.record_decision``'s own ``AcknowledgeRequiredError`` gate
(any non-empty ``validation_warnings`` trips it), would be strictly worse
than fixing the text silently. See the task report / ``targeting.py``'s
own docstring for the full reasoning.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from app.services.contract_analysis import evaluator, layer1_structural, parameter_values
from app.services.redline import glossary

# ---------------------------------------------------------------------------
# Hard-fail codes
# ---------------------------------------------------------------------------

HARD_FAIL_EMPTY = "empty_replacement"
HARD_FAIL_IDENTICAL = "identical_replacement"


class RedlineValidationError(ValueError):
    """Raised when a replacement is still empty after the one retry a hard
    fail earns (plan §8 "Validators"; task 5.2).

    Never raised for ``HARD_FAIL_IDENTICAL`` — that case is allowed to
    persist with a warning instead. Callers must raise this *before*
    mutating any persisted state (a ``Redline`` row, a dataclass destined
    for ``persist.persist_redline``), so a failed retry never leaves a
    clause worse off than before the attempt (plan §0 item 10).
    """


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

_CURLY_DOUBLE = {ord("“"): '"', ord("”"): '"'}
_CURLY_SINGLE = {ord("‘"): "'", ord("’"): "'"}
_WHITESPACE_RE = re.compile(r"\s+")


def _normalize(text: str | None) -> str:
    """Lowercase, whitespace-collapsed, straight-quoted form of *text*, for
    "is this actually the same text" comparisons (the hard-fail identical
    check, and the duplicate-alternative warning). Never raises on ``None``.
    """
    if not text:
        return ""
    normalised = unicodedata.normalize("NFKC", text)
    normalised = normalised.translate(_CURLY_DOUBLE).translate(_CURLY_SINGLE)
    normalised = _WHITESPACE_RE.sub(" ", normalised).strip().lower()
    return normalised


def _normalize_value(value: str) -> str:
    """Strip thousands separators and collapse whitespace so "$1,000" and
    "$1000" (or "30 days" and "30  days") compare equal. Case-insensitive
    (durations like "Months" vs "months").
    """
    stripped = value.replace(",", "")
    stripped = _WHITESPACE_RE.sub(" ", stripped).strip().lower()
    return stripped


# ---------------------------------------------------------------------------
# Numbers / currency / percent / durations
# ---------------------------------------------------------------------------

# Ordered most-specific-first so e.g. "36 months" is matched whole by the
# duration branch rather than falling through to the bare-number branch.
_VALUE_RE = re.compile(
    r"[$€£]\s?\d[\d,]*(?:\.\d+)?%?"
    r"|\d[\d,]*(?:\.\d+)?\s?%"
    r"|\d[\d,]*(?:\.\d+)?\s*(?:day|days|month|months|year|years|week|weeks|hour|hours)\b"
    r"|\b\d[\d,]*(?:\.\d+)?\b",
    re.IGNORECASE,
)

# A number immediately preceded by one of these words is a cross-reference
# (e.g. "Section 5.2", "Clause 3", "Exhibit 1"), not a contract value —
# task 5.4 owns cross-reference integrity; this validator must not also
# warn about it as a "dropped value".
_CROSSREF_WORDS = {"section", "clause", "article", "exhibit", "schedule", "appendix", "§"}

_LIST_MARKER_TAIL_RE = re.compile(r"^[.)]")


def _extract_values(text: str) -> set[str]:
    """Numbers/currency/percent/durations in *text*, excluding cross-
    reference numbers (``Section 5.2``) and bare numbered-list markers
    (``1.`` / ``2)`` at the start of a line) — neither is a "contract
    value" a redline could legitimately be accused of dropping.
    """
    values: set[str] = set()
    for match in _VALUE_RE.finditer(text):
        raw = match.group(0).strip()

        prefix = text[: match.start()]
        prefix_word = re.search(r"([A-Za-z§]+)\s*$", prefix)
        if prefix_word and prefix_word.group(1).lower() in _CROSSREF_WORDS:
            continue

        is_bare_number = raw.replace(",", "").isdigit()
        if is_bare_number:
            line_start = prefix.rfind("\n") + 1
            at_line_start = prefix[line_start:].strip() == ""
            tail = text[match.end() : match.end() + 1]
            if at_line_start and _LIST_MARKER_TAIL_RE.match(tail or ""):
                continue

        values.add(raw)
    return values


def _value_present(value: str, haystacks: list[str]) -> bool:
    needle = _normalize_value(value)
    for haystack in haystacks:
        if haystack and needle in _normalize_value(haystack):
            return True
    return False


# ---------------------------------------------------------------------------
# Unfilled placeholders
# ---------------------------------------------------------------------------

_PLACEHOLDER_RE = re.compile(r"\[[^\[\]\n]{1,60}\]|\{\{[^{}\n]{1,60}\}\}")


# ---------------------------------------------------------------------------
# Task 5.4 / N5: Section/Clause cross-reference integrity.
# ---------------------------------------------------------------------------

# "Section 5.2", "Clause 3", "§5.2(a)(i)" -- deliberately NOT "Article":
# this contract's own structure (post task 7.9 / U2) is only ever cited as
# "Section"/"Clause"/"§" by this codebase's own extraction (sections.py),
# so an "Article N" reference is always either a GDPR/statute-style
# external citation or, at worst, ambiguous -- never flagged either way
# (plan §0 item 10: silence beats a guessed false positive here, since the
# spec's own example of what to skip is "Article N of GDPR").
_SECTION_REF_RE = re.compile(
    r"\b(?:Section|Clause|§)\s*(\d+(?:\.\d+)*(?:\([A-Za-z0-9]+\))*)",
    re.IGNORECASE,
)

# A reference is internal (cites this contract) when it has no "of ..."
# tail at all, or when that tail names this contract itself ("of this/the
# Agreement/Contract/Lease/Order"). Anything else after "of" -- "of GDPR",
# "of the Code", "of the Data Protection Act" -- is an external citation
# (the spec's own "Article N of GDPR" example) and must never be compared
# against this contract's section_numbers.
_INTERNAL_OF_TARGET_RE = re.compile(
    r"\s*of\s+(?:this|the)\s+(?:agreement|contract|lease|order)\b", re.IGNORECASE
)
_OF_TAIL_RE = re.compile(r"\s*of\b")


def _is_external_section_reference(text: str, match_end: int) -> bool:
    """True when the ``Section``/``Clause``/``§`` match ending at
    *match_end* in *text* is followed by an "of <some other document>"
    tail that does not name this contract -- e.g. "Article 5 of GDPR",
    "Section 32 of the Data Protection Act".
    """
    tail = text[match_end : match_end + 48]
    if _OF_TAIL_RE.match(tail) is None:
        return False
    return _INTERNAL_OF_TARGET_RE.match(tail) is None


def _normalize_section_ref(value: str) -> str:
    """Casefolded, trailing-period-stripped form of a section number for
    set-membership comparisons -- "5.2." and "5.2" (or "Section 5.2" and a
    bare stored ``section_number`` of "5.2") are the same reference.
    """
    return value.strip().rstrip(".").lower()


def _extract_section_references(text: str | None) -> set[tuple[str, str]]:
    """``(display, normalized)`` pairs for every internal ``Section
    N(.M)``/``Clause N``/``§N`` reference in *text*.

    External references (``Article 5 of GDPR``) are excluded entirely --
    on *both* sides of every comparison this validator makes, so an
    external citation is simply invisible to it rather than needing a
    special-case allowance at each call site (plan 5.4 step: "skip
    `Article N of GDPR`-style external references").
    """
    if not text:
        return set()
    refs: set[tuple[str, str]] = set()
    for match in _SECTION_REF_RE.finditer(text):
        if _is_external_section_reference(text, match.end()):
            continue
        refs.add((match.group(0).strip(), _normalize_section_ref(match.group(1))))
    return refs


# ---------------------------------------------------------------------------
# Task 5.3 / N4: S2 re-check (red-line matcher + parameter zone) and
# placeholder filling from contract_field.
# ---------------------------------------------------------------------------

# Red-line condition types this re-check can evaluate without an LLM --
# same restriction layer1_structural.py itself applies (`parameter` needs an
# extracted value handled separately below via zone_for_parameter;
# `semantic` needs a model judgement this deterministic pass can't make).
_DETERMINISTIC_RED_LINE_TYPES = frozenset({"phrase", "regex"})

_ZONE_RANK = {"green": 0, "yellow": 1, "red": 2}

# A placeholder's inner text must be at least this long to be matched
# against a parameter's key/label/field_key -- a single character (or two)
# would spuriously substring-match almost any identifier.
_MIN_PLACEHOLDER_MATCH_LEN = 3


def _candidate_zone(text: str, parameter: Any, context: dict[str, Any] | None) -> str | None:
    """Best-effort zone for *parameter* re-extracted from *text*.

    The first numeric/currency/percent/duration token in *text* (reusing
    ``_extract_values`` above) that ``parameter_values.parse_parameter_value``
    can parse as *parameter*'s own ``value_type``, worst-cased
    (``parameter_values.worst_case``) and run through
    ``evaluator.zone_for_parameter`` -- all three reused, never
    reimplemented (plan §8 "N4"). ``None`` ("no finding") when nothing in
    *text* parses as this parameter's type: guessing which number in a
    whole clause is "the" parameter value would risk a false positive,
    which is worse than missing a real regression (plan §0 item 10).
    """
    value_type = getattr(parameter, "value_type", None)
    if not value_type:
        return None
    for raw in _extract_values(text):
        parsed = parameter_values.parse_parameter_value(
            raw, value_type, getattr(parameter, "unit", None)
        )
        if parsed is None:
            continue
        value = parameter_values.worst_case(parsed, getattr(parameter, "direction", None))
        return evaluator.zone_for_parameter(parameter, value, context)
    return None


# "three (3) months" -- a common drafting style spelling out a number in
# words with the digit repeated parenthetically -- defeats `_VALUE_RE`'s
# duration branch, which needs the digit directly adjacent to the unit
# word: the digit sits inside the parens, so only the bare number "3" is
# extracted (the closing paren breaks `\d...\s*(?:day|...)`), and that
# bare "3" then gets parsed against *parameter*'s own declared ``unit``
# (e.g. "days") rather than the unit actually written in the text (e.g.
# "months") -- silently misreading a real duration as a far smaller (or
# larger) one. Stripping the parens before extraction (here only, not in
# `_extract_values` itself, which other, unrelated callers also use) lets
# "three (3) months" normalize to "three 3 months", where the digit is
# now directly adjacent to its own unit word and the duration branch
# matches "3 months" whole.
_PARENTHESIZED_NUMBER_RE = re.compile(r"\((\d[\d,]*(?:\.\d+)?)\)")

# "a 3-month notice period" / "within 3 calendar months" -- the digit and
# its unit word are separated by a hyphen or a scale word ("calendar",
# "consecutive", "full") rather than sitting directly adjacent, which
# `_VALUE_RE`'s duration branch requires. Without closing that gap first,
# only the bare "3" is extracted and misread against *parameter*'s own
# declared unit, same failure mode as the parenthetical case above.
# Collapsing the gap to a single space ("3 month...") lets the duration
# branch match whole.
_SPLIT_DURATION_RE = re.compile(
    r"(\d)(?:\s*[-\u2010-\u2015]\s*|\s+(?:calendar|consecutive|full)\s+)"
    r"(?=(?:day|week|month|year|hour)s?\b)",
    re.IGNORECASE,
)

# "$5 million" / "$2.5bn" -- `_VALUE_RE` extracts only the bare "$5"/"$2.5",
# silently dropping the scale word and understating the real value by
# several orders of magnitude. There is no safe way to multiply this back
# in here (the scale word's own numeric factor is exactly the kind of
# guess plan §0 item 10 rules out), so a currency/plain-number value with
# a dropped scale word is never trusted as a genuinely verified "green" --
# see its use below.
_SCALED_NUMBER_RE = re.compile(r"\d\s*(?:thousand|million|billion|mm|bn|[kmb])\b", re.IGNORECASE)


def worst_candidate_zone(text: str, parameter: Any, context: dict[str, Any] | None) -> str | None:
    """The worst zone among *every* numeric/currency/percent/duration token
    in *text* that parses as *parameter*'s own ``value_type`` -- unlike
    ``_candidate_zone`` above, which only ever looks at one arbitrary
    match (``_extract_values`` returns a ``set``, whose iteration order is
    not guaranteed stable across runs or processes), so a caller
    re-verifying whether an *edited* text is actually safe cannot rely on
    "the first token happened to be the safe one" -- that would make the
    same text's verified-safe/needs-approval outcome depend on set
    iteration order rather than on what the text actually says.

    Each candidate token is parsed (``parameter_values.parse_parameter_value``),
    worst-cased (``parameter_values.worst_case``) and zoned
    (``evaluator.zone_for_parameter``), same three calls ``_candidate_zone``
    already makes -- only the "stop at the first parseable one" behaviour
    differs here.

    ``None`` when nothing in *text* parses as this parameter's type at all
    (not even one candidate) -- same "no finding" fail-safe meaning
    ``_candidate_zone`` gives that case; a caller treating ``None`` as
    "unverified" (not as "green") stays on the fail-safe side (plan §0
    item 10) rather than this function ever guessing a value to look for.
    """
    value_type = getattr(parameter, "value_type", None)
    if not value_type:
        return None
    unwrapped = _PARENTHESIZED_NUMBER_RE.sub(r"\1", text)
    unwrapped = _SPLIT_DURATION_RE.sub(r"\1 ", unwrapped)
    worst: str | None = None
    for raw in _extract_values(unwrapped):
        parsed = parameter_values.parse_parameter_value(
            raw, value_type, getattr(parameter, "unit", None)
        )
        if parsed is None:
            continue
        value = parameter_values.worst_case(parsed, getattr(parameter, "direction", None))
        zone = evaluator.zone_for_parameter(parameter, value, context)
        if worst is None or _ZONE_RANK.get(zone, 0) > _ZONE_RANK.get(worst, 0):
            worst = zone
    if (
        worst == "green"
        and value_type in ("currency_usd", "number")
        and _SCALED_NUMBER_RE.search(unwrapped)
    ):
        # A "million"/"billion"/"k"/"mm"/"bn" scale word next to a number
        # this module extracted as a bare digit (dropping the scale) means
        # the "green" above only ever looked at the understated value --
        # never a positive confirmation of the real one. Unverified, not a
        # pass (plan §0 item 10).
        worst = "yellow"
    return worst


def fill_placeholders(
    text: str,
    rule: Any | None,
    field_values: dict[str, Any] | None,
) -> str:
    """Fill ``[X]``/``{{var}}`` placeholders in *text* from *field_values*
    (``field_repo.values_in_force``-shaped ``{field_key: value}``) via each
    of *rule*'s parameters' own ``field_key`` (task 5.3 / N3).

    This is a deliberate code-level substitution -- unlike the term/role
    sending in the prompt (task 5.3 step 3), which the model must adapt
    itself, a known ``contract_field`` value is a fact the model should
    never be asked to reproduce or guess at.

    A placeholder is filled only when exactly one of *rule*'s field-bound
    parameters (``field_key`` set, with a non-``None`` value present in
    *field_values*) is unambiguously named by it -- the placeholder's own
    text contains, or is contained in, that parameter's
    ``key``/``label``/``field_key`` (case- and whitespace-insensitive, at
    least ``_MIN_PLACEHOLDER_MATCH_LEN`` characters). Anything else (no
    match, more than one candidate match, or a matched parameter with no
    field value) is left exactly as it was -- ``check``'s own
    ``unfilled_placeholder`` warning already reports it; this function
    never guesses a value (plan §0 item 10).
    """
    if not text or not field_values or rule is None:
        return text
    parameters = getattr(rule, "parameters", None) or []
    bound = [
        (parameter, field_values[parameter.field_key])
        for parameter in parameters
        if getattr(parameter, "field_key", None)
        and parameter.field_key in field_values
        and field_values[parameter.field_key] is not None
    ]
    if not bound:
        return text

    def _replace(match: re.Match) -> str:
        placeholder = match.group(0)
        inner = _normalize(placeholder.strip("[]{} "))
        if len(inner) < _MIN_PLACEHOLDER_MATCH_LEN:
            return placeholder
        candidates = []
        for parameter, value in bound:
            identifiers = {
                _normalize(str(getattr(parameter, "key", "") or "")),
                _normalize(str(getattr(parameter, "label", "") or "")),
                _normalize(str(getattr(parameter, "field_key", "") or "")),
            }
            identifiers.discard("")
            if any(
                len(ident) >= _MIN_PLACEHOLDER_MATCH_LEN and (inner in ident or ident in inner)
                for ident in identifiers
            ):
                candidates.append(value)
        if len(candidates) == 1:
            return str(candidates[0])
        return placeholder

    return _PLACEHOLDER_RE.sub(_replace, text)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def check(
    original: str,
    replacement: str,
    *,
    alternatives: list[str] | None = None,
    position_language: str | None = None,
    terms: dict[str, tuple[int, int]] | None = None,
    flagged_quote: str | None = None,
    rule: Any | None = None,
    parameter: Any | None = None,
    context: dict[str, Any] | None = None,
    alternative_zones: list[str | None] | None = None,
    valid_section_numbers: Any | None = None,
) -> tuple[str | None, list[dict]]:
    """Run every deterministic check against one proposed *replacement*.

    Args:
        original: The clause text (or, for refine, the original clause
            text) the replacement is revising.
        replacement: The candidate replacement text to validate.
        alternatives: The wording of each alternative offered alongside
            *replacement* (just ``.text``, not the full
            ``AlternativeProposal``/``AlternativeOut``) — flagged if any
            one of them is identical to *replacement* after normalisation.
        position_language: The playbook position language (or, for
            refine, the stored ``rationale["playbook_position"]``) a
            dropped value may legitimately be "explained" by — e.g. a
            rung that itself specifies a different term length. ``None``
            when there is no playbook position (the free-form path).
        terms: The defined-term glossary for *original*
            (``glossary.defined_terms(original)``) — never recomputed
            here, since callers already have the clause text this was
            built from and some callers (refine) build it from a
            differently-scoped text than *original* itself.
        flagged_quote: The exact flagged phrase (the verified quote S2
            anchored this flag to, e.g. "36 months") the replacement was
            supposed to fix (task 5.3 / N4). Warned as
            ``breaching_value_retained`` when it is still present,
            verbatim, in the replacement or an alternative. ``None`` skips
            this check entirely (no quote was anchored) -- never a false
            positive from guessing.
        rule: The ``ResolvedRule`` (or duck-typed equivalent) the flag
            matched, or ``None``. Supplies ``red_lines`` for the phrase/
            regex re-check (task 5.3 / N4, U5's public
            ``layer1_structural.find_red_line_matches``, negation guard
            included) -- a red line found in the replacement or an
            alternative warns ``red_line_match``. ``None`` skips this
            check (no rule, nothing to re-check against).
        parameter: The single ``RuleParameterResponse`` (or duck-typed
            equivalent) the flag's own deciding value belongs to, or
            ``None``. Supplies ``value_type``/``direction``/limits for the
            parameter zone re-check (``parameter_values.parse_parameter_value``
            + ``evaluator.zone_for_parameter``, both reused): a replacement
            whose own re-extracted value zones anything but green warns
            ``replacement_zone_not_green``; an alternative whose
            re-extracted zone is worse than its own rung's zone (from
            *alternative_zones*) warns ``alternative_zone_regression``.
            ``None`` skips both (no parameter to re-check).
        context: The contract's own context dict, passed through to
            ``zone_for_parameter`` so a ``context_overrides`` entry is
            reflected in the re-check exactly as it was in the original
            evaluation.
        alternative_zones: The *rung's own* zone for each entry in
            *alternatives*, same order/length (``None`` for an entry with
            no known rung) -- what the alternative is allowed to be no
            worse than. Only consulted together with *parameter*.
        valid_section_numbers: An iterable of the contract's own
            ``Clause.section_number`` values -- including children (task
            7.9 / U2's dotted/parenthesised paths, e.g. ``"5.2"``,
            ``"2(a)"``) -- that a ``Section N(.M)``/``Clause N``
            cross-reference in the replacement must resolve against
            (task 5.4 / N5). Every such reference in the replacement is
            also required to already appear, in some form, in *original*
            or *position_language* (never required to be new); either
            failure warns ``invented_cross_reference``. ``None`` skips
            the "does it resolve" half of the check (callers that don't
            have the contract's section numbers at hand still get the
            "was it in the source" half) -- it never causes a false
            positive by treating "unknown" as "invalid". An external
            reference (``Article 5 of GDPR``, ``Section 32 of the Data
            Protection Act``) is never flagged either way.

    Returns:
        ``(hard_fail, warnings)``. ``hard_fail`` is ``None``,
        ``HARD_FAIL_EMPTY`` or ``HARD_FAIL_IDENTICAL``. On a hard fail,
        ``warnings`` is always ``[]`` — the caller is expected to retry
        before caring about warnings at all. Each warning is a small JSON-
        plain dict (``{"code": ..., ...}``) suitable for storing verbatim
        in a JSONB ``rationale`` column.
    """
    alternatives = alternatives or []
    terms = terms or {}

    stripped = (replacement or "").strip()
    if not stripped:
        return HARD_FAIL_EMPTY, []

    if _normalize(replacement) == _normalize(original):
        return HARD_FAIL_IDENTICAL, []

    warnings: list[dict] = []

    # Numbers/currency/percent/durations dropped and not explained by the
    # position language.
    haystacks = [replacement, position_language or ""]
    for value in sorted(_extract_values(original)):
        if not _value_present(value, haystacks):
            warnings.append({"code": "value_dropped", "value": value})

    # Defined terms dropped from, or newly introduced into, the
    # replacement — strictly against the glossary, never a capitalised-
    # word guess.
    for term in sorted(terms):
        if term not in replacement:
            warnings.append({"code": "term_dropped", "term": term})
    for term in sorted(glossary.defined_terms(replacement)):
        if term not in terms:
            warnings.append({"code": "term_introduced", "term": term})

    # Unfilled `[X]` / `{{var}}` placeholders left in the replacement.
    for match in _PLACEHOLDER_RE.finditer(replacement):
        warnings.append({"code": "unfilled_placeholder", "placeholder": match.group(0)})

    # An alternative identical to the replacement itself.
    normalised_replacement = _normalize(replacement)
    for alternative_text in alternatives:
        if alternative_text and _normalize(alternative_text) == normalised_replacement:
            warnings.append({"code": "duplicate_alternative", "text": alternative_text})

    # Task 5.3 / N4: the breaching value S2 flagged must not survive,
    # verbatim, into the replacement or any alternative.
    if flagged_quote:
        if _value_present(flagged_quote, [replacement]):
            warnings.append(
                {"code": "breaching_value_retained", "value": flagged_quote, "where": "replacement"}
            )
        for i, alternative_text in enumerate(alternatives):
            if alternative_text and _value_present(flagged_quote, [alternative_text]):
                warnings.append(
                    {
                        "code": "breaching_value_retained",
                        "value": flagged_quote,
                        "where": f"alternative:{i}",
                    }
                )

    # Task 5.3 / N4: re-check with U5's public phrase/regex red-line
    # matcher (negation guard included) -- a red line this rule carries
    # must not fire on the replacement or any alternative.
    if rule is not None:
        deterministic_red_lines = [
            red_line
            for red_line in (getattr(rule, "red_lines", None) or [])
            if getattr(red_line, "condition_type", None) in _DETERMINISTIC_RED_LINE_TYPES
        ]
        for red_line in deterministic_red_lines:
            if layer1_structural.find_red_line_matches(replacement, red_line):
                warnings.append(
                    {
                        "code": "red_line_match",
                        "red_line_key": getattr(red_line, "key", None),
                        "where": "replacement",
                    }
                )
        for i, alternative_text in enumerate(alternatives):
            if not alternative_text:
                continue
            for red_line in deterministic_red_lines:
                if layer1_structural.find_red_line_matches(alternative_text, red_line):
                    warnings.append(
                        {
                            "code": "red_line_match",
                            "red_line_key": getattr(red_line, "key", None),
                            "where": f"alternative:{i}",
                        }
                    )

    # Task 5.3 / N4: re-check with parse_parameter_value + zone_for_parameter
    # -- the replacement must come out green (or no finding); each
    # alternative no worse than its own rung's zone.
    if parameter is not None:
        replacement_zone = _candidate_zone(replacement, parameter, context)
        if replacement_zone is not None and replacement_zone != "green":
            warnings.append(
                {
                    "code": "replacement_zone_not_green",
                    "zone": replacement_zone,
                    "parameter": getattr(parameter, "key", None),
                }
            )
        zones = alternative_zones or []
        for i, alternative_text in enumerate(alternatives):
            if not alternative_text:
                continue
            rung_zone = zones[i] if i < len(zones) else None
            if rung_zone is None:
                continue
            alternative_zone = _candidate_zone(alternative_text, parameter, context)
            if alternative_zone is not None and _ZONE_RANK.get(
                alternative_zone, 2
            ) > _ZONE_RANK.get(rung_zone, 0):
                warnings.append(
                    {
                        "code": "alternative_zone_regression",
                        "zone": alternative_zone,
                        "rung_zone": rung_zone,
                        "parameter": getattr(parameter, "key", None),
                        "where": f"alternative:{i}",
                    }
                )

    # Task 5.4 / N5: a Section/Clause cross-reference invented by the
    # replacement -- not present, in any form, in the original or the
    # position language, or not resolving against the contract's own
    # section_numbers (when known) -- is warned. External references
    # (Article N of GDPR) never reach either side of this comparison;
    # see `_extract_section_references`.
    source_refs = {normalized for _, normalized in _extract_section_references(original)}
    source_refs |= {normalized for _, normalized in _extract_section_references(position_language)}
    valid_refs = (
        {_normalize_section_ref(str(number)) for number in valid_section_numbers if number}
        if valid_section_numbers is not None
        else None
    )
    already_reported: set[str] = set()
    for display, normalized in sorted(_extract_section_references(replacement)):
        if normalized in already_reported:
            continue
        if normalized not in source_refs:
            warnings.append(
                {
                    "code": "invented_cross_reference",
                    "reference": display,
                    "reason": "not_in_source",
                }
            )
            already_reported.add(normalized)
        elif valid_refs is not None and normalized not in valid_refs:
            warnings.append(
                {
                    "code": "invented_cross_reference",
                    "reference": display,
                    "reason": "unresolved",
                }
            )
            already_reported.add(normalized)

    return None, warnings
