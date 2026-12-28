"""Unit-aware, sign-aware parameter value parsing (task 1.3 / plan item P1-B).

``layer2_content._parse_parameter_value`` takes the first number in the
model's extracted text and drops the unit entirely: "18 months" and
"2 years" both read as the bare number of days under a ``duration_days``
parameter, "$2M" becomes ``2``, "Net-30" becomes ``-30`` (which can come out
*green* under ``lower_is_better``), and "10-15 days" takes only ``10``. Those
are fail-open: a clause that actually grants an 18-month cap scores as if it
granted 18 days.

This module is pure and side-effect free; it does not touch
``layer2_content.py`` (a later task wires it in) and raises nothing — every
input either parses to a ``ParsedValue`` or returns ``None``, matching the
evaluator's existing fail-safe-to-red behaviour on ``None``.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# Unit-conversion constants, documented rather than hidden: a "month" is
# treated as 30 days and a "year" as 365 days for the purpose of comparing
# against day-denominated limits. This is an approximation (not calendar-
# accurate) but matches how playbook authors write limits like "18 months"
# or "2 years" against a green_limit expressed in days.
_DAYS_PER_UNIT: dict[str, float] = {
    "day": 1.0,
    "days": 1.0,
    "week": 7.0,
    "weeks": 7.0,
    "month": 30.0,
    "months": 30.0,
    "year": 365.0,
    "years": 365.0,
}

_BUSINESS_DAY_WORDS = ("business day", "business days", "working day", "working days")

_SPELLED_OUT_NUMBERS: dict[str, int] = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}

_SCALE_WORDS: dict[str, float] = {
    "k": 1_000.0,
    "thousand": 1_000.0,
    "m": 1_000_000.0,
    "million": 1_000_000.0,
    "mm": 1_000_000.0,
    "b": 1_000_000_000.0,
    "billion": 1_000_000_000.0,
}

# Unicode dash variants (hyphen-minus, en dash, em dash, minus sign, figure
# dash, non-breaking hyphen) normalised to a plain ASCII hyphen before any
# other parsing, so range/sign detection does not have to special-case them.
_DASH_CHARS = "‐‑‒–—−-"
_DASH_RE = re.compile("[" + re.escape(_DASH_CHARS) + "]")

# A number token: optional sign, digits with optional thousands separators
# and a decimal point. Sign is captured separately so callers can apply the
# token-start rule themselves.
_NUMBER_CORE = r"\d[\d,]*(?:\.\d+)?|\.\d+"
_NUMBER_TOKEN_RE = re.compile(rf"({_NUMBER_CORE})")

_CURRENCY_SYMBOL_RE = re.compile(r"[$]")
_NON_USD_SYMBOL_RE = re.compile(r"[€£¥₹]")
_PERCENT_RE = re.compile(r"%")


@dataclass
class ParsedValue:
    """Result of parsing one free-text extracted parameter value.

    ``value`` is the primary (worst-case, for a range) parsed value: a float
    for numeric types, or the trimmed string/bool for enum/boolean. For a
    range, ``candidates`` holds both ends (low, high) as floats and
    ``value`` is left as the first/lower one; callers needing the worst case
    for comparison should call :func:`worst_case` with the parameter's
    direction instead of reading ``value`` directly.
    """

    value: float | str | bool
    normalized_unit: str | None = None
    candidates: list[float] = field(default_factory=list)
    ambiguous: bool = False


def _normalize_text(raw: str) -> str:
    text = unicodedata.normalize("NFKC", raw)
    text = _DASH_RE.sub("-", text)
    return text


def _spelled_out_to_number(text: str) -> float | None:
    """Parse a simple spelled-out integer up to ninety-nine (e.g. "thirty",
    "twenty five", "thirty-five"). Returns ``None`` if it isn't one."""
    cleaned = text.strip().lower().replace("-", " ")
    parts = [p for p in cleaned.split() if p]
    if not parts or len(parts) > 2:
        return None
    if len(parts) == 1:
        return float(_SPELLED_OUT_NUMBERS[parts[0]]) if parts[0] in _SPELLED_OUT_NUMBERS else None
    tens, ones = parts
    if tens not in _SPELLED_OUT_NUMBERS or ones not in _SPELLED_OUT_NUMBERS:
        return None
    tens_val = _SPELLED_OUT_NUMBERS[tens]
    ones_val = _SPELLED_OUT_NUMBERS[ones]
    if tens_val % 10 != 0 or tens_val == 0 or ones_val >= 10:
        return None
    return float(tens_val + ones_val)


def _has_sign_at_token_start(text: str, number_start: int) -> str | None:
    """Return "+"/"-" if a sign immediately precedes ``number_start`` *and*
    that sign is itself at a token start (start of string, or preceded by
    whitespace / an opening parenthesis). A hyphen directly after a letter
    or digit (e.g. "Net-30") is punctuation, not a sign."""
    if number_start == 0:
        return None
    prev_char = text[number_start - 1]
    if prev_char not in "+-":
        return None
    sign_pos = number_start - 1
    if sign_pos == 0:
        return prev_char
    before_sign = text[sign_pos - 1]
    if before_sign.isspace() or before_sign == "(":
        return prev_char
    return None


def _parse_signed_number(text: str, match: re.Match[str]) -> float:
    num = float(match.group(1).replace(",", ""))
    sign = _has_sign_at_token_start(text, match.start(1))
    if sign == "-":
        num = -num
    return num


def _extract_numbers(text: str) -> list[float]:
    """All plain numeric tokens in ``text``, honouring the sign-at-token-
    start rule (so "Net-30" -> 30, not -30)."""
    return [_parse_signed_number(text, m) for m in _NUMBER_TOKEN_RE.finditer(text)]


def _is_ambiguous_unit_word(word: str) -> bool:
    return word.rstrip(".,;:") in {
        "quarter",
        "quarters",
        "calendar quarter",
        "calendar quarters",
        "fiscal quarter",
        "fiscal quarters",
    }


def parse_parameter_value(raw: str, value_type: str, unit: str | None = None) -> ParsedValue | None:
    """Parse ``raw`` free text extracted for a rule parameter of type
    ``value_type`` (``duration_days`` | ``currency_usd`` | ``percent`` |
    ``number`` | ``boolean`` | ``enum``), returning ``None`` when the value
    cannot be read safely (the caller/evaluator already treats ``None`` as
    red, so this fails *safe*, never guesses)."""
    if raw is None:
        return None
    text = _normalize_text(raw).strip()
    if not text:
        return None

    if value_type == "duration_days":
        return _parse_duration_days(text, unit)
    if value_type == "currency_usd":
        return _parse_currency_usd(text)
    if value_type == "percent":
        return _parse_percent(text)
    if value_type == "number":
        return _parse_number(text)
    if value_type == "boolean":
        return _parse_boolean(text)
    if value_type == "enum":
        return ParsedValue(value=text, normalized_unit=None)
    return None


def _find_unit_word(text: str, number_end: int) -> str | None:
    """The unit word (plus any adjoining word like "business") immediately
    following a parsed number, e.g. "18 months" -> "months", "30 business
    days" -> "business days"."""
    tail = text[number_end:].lstrip()
    if not tail:
        return None
    lowered = tail.lower()
    for phrase in _BUSINESS_DAY_WORDS:
        if lowered.startswith(phrase):
            return phrase
    match = re.match(r"[a-zA-Z]+", tail)
    return match.group(0).lower() if match else None


def _parse_duration_days(text: str, unit: str | None) -> ParsedValue | None:
    # Spelled-out form, e.g. "thirty (30) days" or "thirty days" — prefer the
    # explicit digit if both are present (handled by the numeric path below
    # since "thirty (30) days" also contains a numeric token).
    numeric_matches = list(_NUMBER_TOKEN_RE.finditer(text))
    if not numeric_matches:
        words = text.split("(")[0].split()
        unit_word: str | None = None
        number_words = words
        lowered = " ".join(words).lower()
        for phrase in _BUSINESS_DAY_WORDS:
            if lowered.endswith(phrase):
                unit_word = phrase
                number_words = words[: -len(phrase.split())]
                break
        if unit_word is None and words:
            last = words[-1].lower().rstrip(".,;:")
            if last.rstrip("s") + "s" in _DAYS_PER_UNIT or last in _DAYS_PER_UNIT:
                unit_word = last
                number_words = words[:-1]
        spelled = _spelled_out_to_number(" ".join(number_words)) if number_words else None
        if spelled is None:
            return None
        if unit_word in _BUSINESS_DAY_WORDS:
            if unit and "business" in unit.lower():
                return ParsedValue(value=spelled, normalized_unit="business_days")
            return ParsedValue(value=spelled, normalized_unit="business_days", ambiguous=True)
        if unit_word is None:
            if unit is None or "day" in unit.lower():
                return ParsedValue(value=spelled, normalized_unit="days")
        factor = _unit_to_days_factor(unit_word, unit)
        if factor is None:
            return None
        return ParsedValue(value=spelled * factor, normalized_unit="days")

    # Range: two (or more) numbers joined by "-" or "to", same unit context.
    range_match = re.search(rf"({_NUMBER_CORE})\s*(?:-|to)\s*({_NUMBER_CORE})", text, re.IGNORECASE)
    if range_match:
        low = float(range_match.group(1).replace(",", ""))
        high = float(range_match.group(2).replace(",", ""))
        unit_word = _find_unit_word(text, range_match.end())
        factor = _unit_to_days_factor(unit_word, unit)
        if factor is None:
            return None
        return ParsedValue(
            value=low * factor,
            normalized_unit="days",
            candidates=[low * factor, high * factor],
        )

    match = numeric_matches[0]
    num = _parse_signed_number(text, match)
    unit_word = _find_unit_word(text, match.end(1))
    if unit_word in _BUSINESS_DAY_WORDS:
        if unit and "business" in unit.lower():
            return ParsedValue(value=num, normalized_unit="business_days")
        return ParsedValue(value=num, normalized_unit="business_days", ambiguous=True)
    factor = _unit_to_days_factor(unit_word, unit)
    if factor is None:
        if unit_word and _is_ambiguous_unit_word(unit_word):
            return None
        if unit_word is None:
            # No unit word in the text at all — trust the parameter's own
            # declared unit if it says days; otherwise this is ambiguous.
            if unit is None or "day" in unit.lower():
                return ParsedValue(value=num, normalized_unit="days")
            return None
        return None
    return ParsedValue(value=num * factor, normalized_unit="days")


def days_per_unit(unit: str | None) -> float | None:
    """Public lookup into the day-conversion table above, for callers (the
    evaluator) that must express an already-converted day count back in a
    parameter's declared ``unit`` (``months``/``years``/``weeks``) before
    comparing it with limits authored in that unit (task 1.5 / plan §R7:
    ``duration_days`` values are always parsed to a day count, but a
    playbook can declare ``green_limit``/``yellow_limit`` in months, so the
    comparison has to convert back). Returns ``None`` for ``"days"``/unset
    (no conversion needed) and for anything not in the table, such as
    ``"business days"`` — those are never day-converted in the first place
    (see ``_parse_duration_days``), so they must not be divided here either.
    """
    if not unit:
        return None
    return _DAYS_PER_UNIT.get(unit.strip().lower())


def _unit_to_days_factor(unit_word: str | None, declared_unit: str | None) -> float | None:
    if unit_word is not None:
        singular = unit_word.rstrip("s")
        if unit_word in _DAYS_PER_UNIT:
            return _DAYS_PER_UNIT[unit_word]
        if singular + "s" in _DAYS_PER_UNIT:
            return _DAYS_PER_UNIT[singular + "s"]
        return None
    if declared_unit:
        lowered = declared_unit.lower()
        if lowered in _DAYS_PER_UNIT:
            return _DAYS_PER_UNIT[lowered]
    return None


def _parse_currency_usd(text: str) -> ParsedValue | None:
    if _NON_USD_SYMBOL_RE.search(text):
        return None

    range_match = re.search(
        rf"({_NUMBER_CORE})\s*([a-zA-Z]*)\s*(?:-|to)\s*\$?\s*({_NUMBER_CORE})\s*([a-zA-Z]*)",
        text,
    )
    scale_word_match = re.search(r"\b(thousand|million|billion|k|mm|m|b)\b", text, re.IGNORECASE)

    numeric_matches = list(_NUMBER_TOKEN_RE.finditer(text))
    if not numeric_matches:
        return None

    if range_match and range_match.group(1) != range_match.group(3):
        low = float(range_match.group(1).replace(",", ""))
        high = float(range_match.group(3).replace(",", ""))
        low_scale = _SCALE_WORDS.get(range_match.group(2).strip().lower(), None)
        high_scale = _SCALE_WORDS.get(range_match.group(4).strip().lower(), None)
        scale = high_scale or low_scale or 1.0
        return ParsedValue(
            value=low * scale,
            normalized_unit="usd",
            candidates=[low * scale, high * scale],
        )

    match = numeric_matches[0]
    num = _parse_signed_number(text, match)

    scale = 1.0
    if scale_word_match:
        scale = _SCALE_WORDS.get(scale_word_match.group(1).lower(), 1.0)
    else:
        tail = text[match.end(1) :].lstrip()
        suffix_match = re.match(r"([a-zA-Z]+)", tail)
        if suffix_match:
            suffix = suffix_match.group(1).lower()
            if suffix in _SCALE_WORDS:
                scale = _SCALE_WORDS[suffix]

    return ParsedValue(value=num * scale, normalized_unit="usd")


def _parse_percent(text: str) -> ParsedValue | None:
    numeric_matches = list(_NUMBER_TOKEN_RE.finditer(text))
    if not numeric_matches:
        return None
    match = numeric_matches[0]
    num = _parse_signed_number(text, match)
    return ParsedValue(value=num, normalized_unit="percent")


def _parse_number(text: str) -> ParsedValue | None:
    range_match = re.search(rf"({_NUMBER_CORE})\s*(?:-|to)\s*({_NUMBER_CORE})", text)
    if range_match and range_match.group(1) != range_match.group(2):
        low = float(range_match.group(1).replace(",", ""))
        high = float(range_match.group(2).replace(",", ""))
        return ParsedValue(value=low, normalized_unit=None, candidates=[low, high])
    numbers = _extract_numbers(text)
    if not numbers:
        return None
    return ParsedValue(value=numbers[0], normalized_unit=None)


def _parse_boolean(text: str) -> ParsedValue | None:
    lowered = text.strip().lower()
    if lowered in ("true", "yes", "y"):
        return ParsedValue(value=True)
    if lowered in ("false", "no", "n"):
        return ParsedValue(value=False)
    return None


def worst_case(parsed: ParsedValue, direction: str) -> float | str | bool:
    """The worst-case end of ``parsed`` for comparison purposes: the maximum
    when a smaller value is safer (``lower_is_better``), the minimum when a
    larger value is safer (``higher_is_better``). Non-numeric values and
    values with no range are returned as-is."""
    if not parsed.candidates:
        return parsed.value
    if direction == "higher_is_better":
        return min(parsed.candidates)
    return max(parsed.candidates)


def value_appears_in(text: str, parsed: ParsedValue) -> bool:
    """True if the number ``parsed`` carries can be found in ``text`` (a
    model quote or the clause text) after normalising separators/dashes —
    used to reject a numeric value the model invented rather than read."""
    if not isinstance(parsed.value, (int, float)):
        return str(parsed.value).casefold() in _normalize_text(text).casefold()

    normalized = _normalize_text(text)
    candidates = parsed.candidates or [parsed.value]
    for candidate in candidates:
        for repr_str in _number_representations(candidate):
            if repr_str in normalized:
                return True
    return False


def _number_representations(num: float) -> list[str]:
    reprs = set()
    if num == int(num):
        i = int(num)
        reprs.add(str(i))
        reprs.add(f"{i:,}")
        reprs.add(str(abs(i)))
        reprs.add(f"{abs(i):,}")
    reprs.add(str(num))
    reprs.add(f"{num:,}")
    return list(reprs)
