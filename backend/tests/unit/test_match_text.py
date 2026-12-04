"""Tests for contract_analysis.match_text (task 1.4)."""

import string

import pytest

from app.services.contract_analysis.match_text import (
    find_quote,
    matching_view,
    phrase_pattern,
)

# ---- matching_view ----------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "",
        "plain ascii text",
        "curly “quotes” and ‘apostrophes’",
        "| table | pipes |\n| --- | --- |",
        "unicode spaces​and‌zero‍width",
        "soft­hyphen and﻿bom",
        "mixed | “table” |   | \n---|---|---\n",
        "a" * 500,
    ],
)
def test_matching_view_is_length_invariant(text: str) -> None:
    assert len(matching_view(text)) == len(text)


def test_matching_view_folds_curly_quotes() -> None:
    text = "the Vendor provided “as is” with ‘no’ warranty"
    view = matching_view(text)
    assert '"as is"' in view
    assert "'no'" in view
    assert len(view) == len(text)


def test_matching_view_replaces_double_spaces_preserved_length() -> None:
    text = "liability  cap"
    view = matching_view(text)
    assert len(view) == len(text)
    # double spaces are whitespace already; view must not collapse them,
    # only replace non-plain-space whitespace-like chars.
    assert view == text


def test_matching_view_replaces_table_pipes_and_separator_row() -> None:
    text = "| No. | Term |\n| --- | --- |\n| 1 | unlimited liability |"
    view = matching_view(text)
    assert len(view) == len(text)
    assert "|" not in view
    assert "---" not in view
    assert "unlimited liability" in view


def test_matching_view_table_header_no_does_not_contain_pipe() -> None:
    text = "| No. | Clause |"
    view = matching_view(text)
    assert "No." in view
    assert "|" not in view


def test_matching_view_replaces_nbsp_and_zero_width() -> None:
    text = "Vendor shall accept​unlimited liability"
    view = matching_view(text)
    assert len(view) == len(text)
    assert " " not in view
    assert "​" not in view


def test_matching_view_newline_inside_phrase_preserved_as_is() -> None:
    text = "unlimited\nliability"
    view = matching_view(text)
    assert len(view) == len(text)
    assert view == text  # newline not altered, only used by callers via \s+


# ---- phrase_pattern -----------------------------------------------------


def test_phrase_pattern_matches_double_space() -> None:
    pattern = phrase_pattern("unlimited liability")
    assert pattern.search("the Vendor accepts unlimited  liability here")


def test_phrase_pattern_matches_line_break() -> None:
    pattern = phrase_pattern("unlimited liability")
    text = matching_view("Vendor accepts unlimited\nliability under this clause")
    assert pattern.search(text)


def test_phrase_pattern_case_insensitive() -> None:
    pattern = phrase_pattern("Unlimited Liability")
    assert pattern.search("vendor accepts UNLIMITED LIABILITY here")


def test_phrase_pattern_word_boundary() -> None:
    pattern = phrase_pattern("cap")
    assert pattern.search("there is a cap on damages")
    assert not pattern.search("there is a capital requirement")


def test_phrase_pattern_punctuation_edge_no_spurious_boundary() -> None:
    pattern = phrase_pattern("$1.5M")
    assert pattern.search("the limit is $1.5M total")


# ---- find_quote ----------------------------------------------------------


def test_find_quote_exact_match() -> None:
    clause = "Vendor shall indemnify Customer for unlimited liability."
    match = find_quote(clause, "unlimited liability")
    assert match is not None
    assert clause[match.start : match.end] == "unlimited liability"
    assert match.fuzzy is False


def test_find_quote_curly_quote_in_source() -> None:
    clause = "The software is provided “as is” without warranty."
    match = find_quote(clause, 'provided "as is" without')
    assert match is not None
    assert clause[match.start : match.end] == "provided “as is” without"


def test_find_quote_table_pipes_omitted_in_model_quote() -> None:
    clause = "| No. | Term | Value |\n| 1 | liability cap | $1M |"
    match = find_quote(clause, "liability cap")
    assert match is not None
    assert clause[match.start : match.end] == "liability cap"


def test_find_quote_whitespace_mismatch_line_break() -> None:
    clause = "Vendor accepts unlimited\nliability under this section."
    match = find_quote(clause, "unlimited liability")
    assert match is not None
    assert "unlimited" in clause[match.start : match.end]
    assert "liability" in clause[match.start : match.end]


def test_find_quote_one_character_difference_fuzzy_fallback() -> None:
    clause = "Vendor accepts unlimited liability for all damages arising hereunder."
    # Model echoed quote differs by one character (typo'd "liabilty").
    match = find_quote(clause, "unlimited liabilty for all damages")
    assert match is not None
    assert match.fuzzy is True
    assert clause[match.start : match.end] != ""


def test_find_quote_absent_returns_none() -> None:
    clause = "Vendor shall pay the invoice within thirty days."
    assert find_quote(clause, "unlimited liability for consequential damages") is None


def test_find_quote_empty_quote_returns_none() -> None:
    assert find_quote("some clause text", "") is None


def test_find_quote_offsets_refer_to_original_text_not_view() -> None:
    clause = "| No. | Vendor’s liability | unlimited |"
    match = find_quote(clause, "Vendor's liability")
    assert match is not None
    # the substring sliced out of the ORIGINAL text (with its curly quote
    # and pipes) must correspond exactly to the match span.
    original_slice = clause[match.start : match.end]
    assert original_slice == "Vendor’s liability"


@pytest.mark.parametrize("junk", list(string.punctuation))
def test_find_quote_handles_punctuation_only_quote_gracefully(junk: str) -> None:
    # Must not raise for any punctuation-only quote, even if no match found.
    find_quote("some ordinary clause text here", junk)
