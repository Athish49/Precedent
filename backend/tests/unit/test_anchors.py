"""Unit tests for task 5.9 (P2-A part 1 / plan §8 "Anchored edits"):
``app/services/redline/anchors.py``.

This module is pure and standalone -- nothing else imports it yet (task
5.10 wires it in). These tests exercise ``apply_edits``, ``replace_span``
and ``sentence_bounds`` directly, with no DB or app fixtures involved.
"""

from __future__ import annotations

from app.services.redline.anchors import apply_edits, replace_span, sentence_bounds

# ---------------------------------------------------------------------------
# apply_edits
# ---------------------------------------------------------------------------


class TestApplyEditsBasic:
    def test_single_edit_exact_match(self):
        text = "The Vendor shall pay within thirty (30) days."
        new_text, errors = apply_edits(text, [{"find": "thirty (30)", "replace": "sixty (60)"}])
        assert errors == []
        assert new_text == "The Vendor shall pay within sixty (60) days."

    def test_multiple_non_overlapping_edits_applied_in_reverse_order(self):
        text = "Alpha shall notify Beta within ten (10) days of any Default."
        edits = [
            {"find": "Alpha", "replace": "Acme Corp"},
            {"find": "ten (10)", "replace": "thirty (30)"},
            {"find": "Default", "replace": "Breach"},
        ]
        new_text, errors = apply_edits(text, edits)
        assert errors == []
        assert new_text == ("Acme Corp shall notify Beta within thirty (30) days of any Breach.")

    def test_no_edits_returns_text_unchanged(self):
        text = "Nothing to change here."
        new_text, errors = apply_edits(text, [])
        assert new_text == text
        assert errors == []


class TestApplyEditsNotFound:
    def test_find_with_zero_occurrences_errors(self):
        text = "The Licensee shall pay the Licensor promptly."
        new_text, errors = apply_edits(
            text, [{"find": "nonexistent phrase", "replace": "whatever"}]
        )
        assert new_text == text  # nothing applied
        assert len(errors) == 1
        assert errors[0].reason == "not_found"
        assert errors[0].find == "nonexistent phrase"

    def test_one_edit_not_found_others_still_apply(self):
        text = "Vendor shall deliver Goods within ten (10) days."
        edits = [
            {"find": "ten (10)", "replace": "twenty (20)"},
            {"find": "this text is absent", "replace": "irrelevant"},
        ]
        new_text, errors = apply_edits(text, edits)
        assert new_text == "Vendor shall deliver Goods within twenty (20) days."
        assert len(errors) == 1
        assert errors[0].reason == "not_found"


class TestApplyEditsAmbiguous:
    def test_find_matching_twice_errors(self):
        text = "The party shall notify the other party within 10 days."
        new_text, errors = apply_edits(text, [{"find": "party", "replace": "Party"}])
        assert new_text == text
        assert len(errors) == 1
        assert errors[0].reason == "ambiguous"

    def test_ambiguous_edit_does_not_block_unrelated_edit(self):
        text = "The party shall notify the other party within 10 days."
        edits = [
            {"find": "party", "replace": "Party"},  # ambiguous, 2 matches
            {"find": "10 days", "replace": "30 days"},  # unique
        ]
        new_text, errors = apply_edits(text, edits)
        assert "30 days" in new_text
        assert len(errors) == 1
        assert errors[0].reason == "ambiguous"


class TestApplyEditsOverlap:
    def test_overlapping_edits_both_rejected(self):
        # "thirty (30) days" and "(30) days of notice" overlap on
        # "(30) days".
        text = "Payment is due within thirty (30) days of notice."
        edits = [
            {"find": "thirty (30) days", "replace": "sixty (60) days"},
            {"find": "(30) days of notice", "replace": "(30) days of written notice"},
        ]
        new_text, errors = apply_edits(text, edits)
        # Neither overlapping edit applied -> text unchanged.
        assert new_text == text
        reasons = {e.reason for e in errors}
        assert reasons == {"overlap"}
        assert len(errors) == 2

    def test_non_overlapping_edits_apply_despite_unrelated_overlap_elsewhere(self):
        text = "Payment is due within thirty (30) days. Notice period is five (5) days."
        edits = [
            {"find": "thirty (30) days", "replace": "sixty (60) days"},
            {"find": "(30) days.", "replace": "(30) calendar days."},  # overlaps edit 1
            {"find": "five (5) days", "replace": "ten (10) days"},  # independent
        ]
        new_text, errors = apply_edits(text, edits)
        assert "ten (10) days" in new_text
        assert "sixty (60) days" not in new_text  # rejected due to overlap
        assert "thirty (30) days" in new_text  # left untouched since rejected
        overlap_errors = [e for e in errors if e.reason == "overlap"]
        assert len(overlap_errors) == 2


class TestApplyEditsNormalisation:
    def test_whitespace_normalisation_allows_near_match(self):
        # Original text has a single space; the model's `find` has a
        # double space / different whitespace run.
        text = "The Vendor shall pay within thirty (30) days."
        new_text, errors = apply_edits(
            text, [{"find": "thirty  (30)  days", "replace": "sixty (60) days"}]
        )
        assert errors == []
        assert new_text == "The Vendor shall pay within sixty (60) days."

    def test_curly_quote_normalisation_allows_near_match(self):
        text = "The Vendor’s obligations survive termination."
        new_text, errors = apply_edits(
            text, [{"find": "The Vendor's obligations", "replace": "Vendor's duties"}]
        )
        assert errors == []
        assert new_text == "Vendor's duties survive termination."

    def test_dash_normalisation_allows_near_match(self):
        # Original uses an en dash; model's find uses an ASCII hyphen.
        text = "The term is twenty–24 months."
        new_text, errors = apply_edits(
            text, [{"find": "twenty-24 months", "replace": "thirty-six months"}]
        )
        assert errors == []
        assert new_text == "The term is thirty-six months."

    def test_exact_match_preferred_over_normalised_when_both_exist(self):
        # If an exact match exists, normalisation fallback is not used,
        # so a text with two "visually equal but byte-different"
        # candidates is not conflated.
        text = "plain quotes 'here' and curly quotes ‘here’"
        new_text, errors = apply_edits(text, [{"find": "'here'", "replace": "[HERE]"}])
        assert errors == []
        assert new_text == "plain quotes [HERE] and curly quotes ‘here’"


# ---------------------------------------------------------------------------
# replace_span
# ---------------------------------------------------------------------------


class TestReplaceSpan:
    def test_basic_replacement(self):
        text = "The quick brown fox."
        result = replace_span(text, 4, 9, "slow")
        assert result == "The slow brown fox."

    def test_replacement_at_start(self):
        text = "Hello world"
        assert replace_span(text, 0, 5, "Goodbye") == "Goodbye world"

    def test_replacement_at_end(self):
        text = "Hello world"
        assert replace_span(text, 6, 11, "there") == "Hello there"

    def test_empty_span_is_insertion(self):
        text = "Hello world"
        assert replace_span(text, 5, 5, ",") == "Hello, world"

    def test_full_text_replacement(self):
        text = "Old clause text."
        assert replace_span(text, 0, len(text), "New clause text.") == "New clause text."

    def test_invalid_span_raises(self):
        text = "short"
        try:
            replace_span(text, 3, 1, "x")
        except ValueError:
            pass
        else:
            raise AssertionError("expected ValueError for inverted span")

    def test_out_of_bounds_span_raises(self):
        text = "short"
        try:
            replace_span(text, 0, 100, "x")
        except ValueError:
            pass
        else:
            raise AssertionError("expected ValueError for out-of-bounds span")


# ---------------------------------------------------------------------------
# sentence_bounds
# ---------------------------------------------------------------------------


class TestSentenceBounds:
    def test_span_in_middle_of_sentence_widens_to_sentence(self):
        text = "First sentence here. The Vendor shall pay promptly. Third one follows."
        # "shall pay" sits inside the second sentence.
        start = text.index("shall pay")
        end = start + len("shall pay")
        s_start, s_end = sentence_bounds(text, start, end)
        assert text[s_start:s_end] == "The Vendor shall pay promptly."

    def test_span_at_sentence_start_boundary(self):
        text = "First sentence here. Second sentence here."
        start = text.index("Second")
        end = start + len("Second")
        s_start, s_end = sentence_bounds(text, start, end)
        assert text[s_start:s_end] == "Second sentence here."

    def test_span_at_sentence_end_boundary(self):
        text = "First sentence here. Second sentence here."
        end = text.index(".", text.index("First")) + 1
        start = end - len("here.")
        s_start, s_end = sentence_bounds(text, start, end)
        assert text[s_start:s_end] == "First sentence here."

    def test_span_spanning_multiple_sentences_widens_to_cover_all(self):
        text = "Alpha one. Beta two. Gamma three."
        start = text.index("one.") - len("Alpha ")  # inside first sentence
        end = text.index("Gamma")  # into the third sentence's start
        s_start, s_end = sentence_bounds(text, start, end)
        result = text[s_start:s_end]
        assert result.startswith("Alpha one.")
        assert "Gamma three." in result

    def test_single_sentence_whole_text(self):
        text = "Only one sentence without a trailing period"
        s_start, s_end = sentence_bounds(text, 5, 8)
        assert (s_start, s_end) == (0, len(text))

    def test_span_covering_entire_text(self):
        text = "One sentence. Another sentence."
        s_start, s_end = sentence_bounds(text, 0, len(text))
        assert (s_start, s_end) == (0, len(text))

    def test_does_not_get_fooled_by_decimal_numbers_simple_case(self):
        # "3.5" has no whitespace after the '.', so our heuristic should
        # not treat it as a sentence boundary.
        text = "The rate is 3.5 percent under this clause."
        start = text.index("3.5")
        end = start + len("3.5")
        s_start, s_end = sentence_bounds(text, start, end)
        assert text[s_start:s_end] == text  # whole text is one sentence
