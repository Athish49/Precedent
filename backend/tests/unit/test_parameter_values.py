"""Tests for app.services.contract_analysis.parameter_values (task 1.3)."""

from __future__ import annotations

import pytest

from app.services.contract_analysis.parameter_values import (
    ParsedValue,
    parse_parameter_value,
    value_appears_in,
    worst_case,
)

# --- duration_days -----------------------------------------------------

DURATION_CASES = [
    ("18 months", None, 540.0),
    ("2 years", None, 730.0),
    ("30 days", None, 30.0),
    ("1 week", None, 7.0),
    ("Net-30", None, 30.0),
    ("Net 30", None, 30.0),
    ("thirty (30) days", None, 30.0),
    ("thirty days", None, 30.0),
    ("-15 days", None, -15.0),
    ("(-15) days", None, -15.0),
]


@pytest.mark.parametrize("raw,unit,expected", DURATION_CASES)
def test_duration_days(raw: str, unit: str | None, expected: float) -> None:
    parsed = parse_parameter_value(raw, "duration_days", unit)
    assert parsed is not None, raw
    assert parsed.value == pytest.approx(expected), raw


def test_duration_days_range_takes_both_ends() -> None:
    parsed = parse_parameter_value("10-15 days", "duration_days")
    assert parsed is not None
    assert parsed.candidates == [10.0, 15.0]
    assert worst_case(parsed, "lower_is_better") == 15.0
    assert worst_case(parsed, "higher_is_better") == 10.0


def test_duration_days_range_with_to() -> None:
    parsed = parse_parameter_value("10 to 15 days", "duration_days")
    assert parsed is not None
    assert parsed.candidates == [10.0, 15.0]


def test_duration_days_business_days_ambiguous_without_param_unit() -> None:
    parsed = parse_parameter_value("5 business days", "duration_days")
    assert parsed is not None
    assert parsed.ambiguous is True
    assert parsed.normalized_unit == "business_days"


def test_duration_days_business_days_not_ambiguous_with_matching_unit() -> None:
    parsed = parse_parameter_value("5 business days", "duration_days", unit="business_days")
    assert parsed is not None
    assert parsed.ambiguous is False


def test_duration_days_unconvertible_unit_is_none() -> None:
    assert parse_parameter_value("2 calendar quarters", "duration_days") is None


def test_duration_days_no_unit_no_number_is_none() -> None:
    assert parse_parameter_value("promptly", "duration_days") is None


def test_duration_days_empty_is_none() -> None:
    assert parse_parameter_value("", "duration_days") is None
    assert parse_parameter_value(None, "duration_days") is None  # type: ignore[arg-type]


def test_duration_days_unicode_dash_range() -> None:
    parsed = parse_parameter_value("10–15 days", "duration_days")
    assert parsed is not None
    assert parsed.candidates == [10.0, 15.0]


# --- currency_usd --------------------------------------------------------

CURRENCY_CASES = [
    ("$2M", 2_000_000.0),
    ("$2 million", 2_000_000.0),
    ("1.5 million", 1_500_000.0),
    ("USD 500,000", 500_000.0),
    ("$500k", 500_000.0),
    ("$1,500,000", 1_500_000.0),
    ("2x annual Fees", 2.0),
]


@pytest.mark.parametrize("raw,expected", CURRENCY_CASES)
def test_currency_usd(raw: str, expected: float) -> None:
    parsed = parse_parameter_value(raw, "currency_usd")
    assert parsed is not None, raw
    assert parsed.value == pytest.approx(expected), raw


def test_currency_usd_non_usd_symbol_is_ambiguous_none() -> None:
    assert parse_parameter_value("€2,000,000", "currency_usd") is None


def test_currency_usd_range() -> None:
    parsed = parse_parameter_value("$1M-$2M", "currency_usd")
    assert parsed is not None
    assert parsed.candidates == [1_000_000.0, 2_000_000.0]


# --- percent --------------------------------------------------------------


def test_percent_symbol() -> None:
    parsed = parse_parameter_value("5%", "percent")
    assert parsed is not None
    assert parsed.value == pytest.approx(5.0)


def test_percent_word() -> None:
    parsed = parse_parameter_value("5 percent", "percent")
    assert parsed is not None
    assert parsed.value == pytest.approx(5.0)


# --- number ---------------------------------------------------------------


def test_number_plain() -> None:
    parsed = parse_parameter_value("3", "number")
    assert parsed is not None
    assert parsed.value == pytest.approx(3.0)


def test_number_with_separators() -> None:
    parsed = parse_parameter_value("1,234", "number")
    assert parsed is not None
    assert parsed.value == pytest.approx(1234.0)


def test_number_range() -> None:
    parsed = parse_parameter_value("10-15", "number")
    assert parsed is not None
    assert parsed.candidates == [10.0, 15.0]


def test_number_none_when_absent() -> None:
    assert parse_parameter_value("none stated", "number") is None


# --- boolean / enum --------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected", [("true", True), ("Yes", True), ("no", False), ("False", False)]
)
def test_boolean(raw: str, expected: bool) -> None:
    parsed = parse_parameter_value(raw, "boolean")
    assert parsed is not None
    assert parsed.value is expected


def test_boolean_unparseable_is_none() -> None:
    assert parse_parameter_value("maybe", "boolean") is None


def test_enum_passthrough_trimmed() -> None:
    parsed = parse_parameter_value("  Net 30  ", "enum")
    assert parsed is not None
    assert parsed.value == "Net 30"


# --- sign parsing ("Net-30" not negative; real signs preserved) ----------


def test_sign_only_at_token_start_hyphen_between_word_and_digit() -> None:
    parsed = parse_parameter_value("Net-30 days", "duration_days")
    assert parsed is not None
    assert parsed.value == pytest.approx(30.0)


def test_sign_preserved_after_whitespace() -> None:
    parsed = parse_parameter_value("penalty -30", "number")
    assert parsed is not None
    assert parsed.value == pytest.approx(-30.0)


def test_sign_preserved_after_open_paren() -> None:
    parsed = parse_parameter_value("(-30)", "number")
    assert parsed is not None
    assert parsed.value == pytest.approx(-30.0)


def test_sign_not_applied_mid_token_like_hyphenated_word() -> None:
    parsed = parse_parameter_value("Net-30", "number")
    assert parsed is not None
    assert parsed.value == pytest.approx(30.0)


# --- spelled-out numbers ----------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("thirty", 30.0),
        ("twenty-five", 25.0),
        ("twenty five", 25.0),
        ("ninety nine", 99.0),
    ],
)
def test_spelled_out_numbers(raw: str, expected: float) -> None:
    parsed = parse_parameter_value(raw, "duration_days")
    assert parsed is not None
    assert parsed.value == pytest.approx(expected)


# --- value_appears_in -------------------------------------------------------


def test_value_appears_in_true() -> None:
    parsed = ParsedValue(value=540.0)
    assert value_appears_in("liability capped at 540 days", parsed)


def test_value_appears_in_false_for_invented_number() -> None:
    parsed = ParsedValue(value=99.0)
    assert not value_appears_in("liability capped at 18 months", parsed)


def test_value_appears_in_handles_separators() -> None:
    parsed = ParsedValue(value=1500000.0)
    assert value_appears_in("a cap of $1,500,000", parsed)


def test_value_appears_in_range_checks_either_candidate() -> None:
    parsed = ParsedValue(value=10.0, candidates=[10.0, 15.0])
    assert value_appears_in("between 10 and 15 days", parsed)


def test_value_appears_in_non_numeric() -> None:
    parsed = ParsedValue(value="Net 30")
    assert value_appears_in("payment terms: Net 30", parsed)
    assert not value_appears_in("payment terms: Net 60", parsed)


# --- worst_case --------------------------------------------------------


def test_worst_case_no_range_returns_value() -> None:
    parsed = ParsedValue(value=42.0)
    assert worst_case(parsed, "lower_is_better") == 42.0


def test_worst_case_lower_is_better_takes_max() -> None:
    parsed = ParsedValue(value=10.0, candidates=[10.0, 15.0])
    assert worst_case(parsed, "lower_is_better") == 15.0


def test_worst_case_higher_is_better_takes_min() -> None:
    parsed = ParsedValue(value=10.0, candidates=[10.0, 15.0])
    assert worst_case(parsed, "higher_is_better") == 10.0
