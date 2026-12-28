"""Tests for task 5.2 / N2 — the defined-term glossary extractor."""

from __future__ import annotations

from app.services.redline.glossary import defined_terms


def test_means_pattern_straight_quotes() -> None:
    text = 'This Agreement defines "Confidential Information" means any non-public data.'
    terms = defined_terms(text)
    assert "Confidential Information" in terms


def test_means_pattern_curly_quotes() -> None:
    text = "This Agreement defines “Confidential Information” means any non-public data."
    terms = defined_terms(text)
    assert "Confidential Information" in terms


def test_paren_pattern_straight_quotes() -> None:
    text = (
        "Vendor may disclose certain confidential information "
        '(the "Confidential Information") to its affiliates.'
    )
    terms = defined_terms(text)
    assert "Confidential Information" in terms


def test_paren_pattern_curly_quotes() -> None:
    text = (
        "Vendor may disclose certain confidential information "
        "(the “Confidential Information”) to its affiliates."
    )
    terms = defined_terms(text)
    assert "Confidential Information" in terms


def test_paren_pattern_with_article_a_or_an() -> None:
    text = 'The parties designate a start date (an "Effective Date") for this Agreement.'
    terms = defined_terms(text)
    assert "Effective Date" in terms


def test_span_is_within_text_bounds() -> None:
    text = '"Confidential Information" means any non-public data.'
    terms = defined_terms(text)
    start, end = terms["Confidential Information"]
    assert 0 <= start < end <= len(text)


def test_no_definitions_returns_empty_dict() -> None:
    text = "The parties agree to the standard terms set out below."
    assert defined_terms(text) == {}


def test_plain_capitalised_phrase_is_not_a_defined_term() -> None:
    """Negative case for 'glossary, not capitalised-word guessing': a bare
    capitalised phrase with no quotes/means/parenthetical construct is never
    picked up, however contract-term-shaped it looks."""
    text = "The Governing Law of this Agreement shall be the State of Delaware."
    terms = defined_terms(text)
    assert terms == {}


def test_repeated_definition_keeps_first_span() -> None:
    text = '"Term" means the duration of this Agreement. Later, (the "Term") is referenced again.'
    terms = defined_terms(text)
    assert "Term" in terms
    # The stored span is the first (means) match, starting at index 0, not
    # the later parenthetical restatement.
    assert terms["Term"] == (0, len('"Term" means'))
