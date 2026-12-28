"""Unit tests for redline render step (T-048).

Rewritten per redlining&suggestion_implementation.md task 2.1 (P1-A):
``flag.char_start``/``char_end`` are whole-contract offsets (S2), while
``render()`` diffs ``clause.text``, whose offsets start at 0. These tests
place the clause at a non-zero whole-contract offset (5000) to prove the
rebase (``char_start = flag.char_start - clause_char_start``) is actually
exercised, instead of the old suite's offset-0 clauses which made the bug
invisible.
"""

from __future__ import annotations

import uuid
from datetime import datetime

import pytest

from app.core.diff.differ import diff
from app.schemas.analysis import FlagDTO
from app.services.redline.render import NonInterferenceError, RenderResult, render

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

CLAUSE_CHAR_START = 5000


def _flag(char_start: int | None, char_end: int | None) -> FlagDTO:
    return FlagDTO(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=None,
        flag_type="unfavorable",
        severity="medium",
        source="rule",
        char_start=char_start,
        char_end=char_end,
        detail={},
        matched_rule_id=None,
        created_at=datetime.utcnow(),
    )


def _whole_contract_flag(clause_local_start: int, clause_local_end: int) -> FlagDTO:
    """A flag whose char_start/char_end are whole-contract offsets for a
    clause that itself starts at CLAUSE_CHAR_START."""
    return _flag(CLAUSE_CHAR_START + clause_local_start, CLAUSE_CHAR_START + clause_local_end)


# ---------------------------------------------------------------------------
# 1. Basic render — tracked_changes are produced with correct op types and text
# ---------------------------------------------------------------------------


def test_basic_render_produces_tracked_changes() -> None:
    original = "The liability shall be unlimited."
    replacement = "The liability shall be limited to direct damages."
    flag = _whole_contract_flag(0, len(original))

    result = render(original, replacement, flag, clause_char_start=CLAUSE_CHAR_START)

    assert isinstance(result, RenderResult)
    ops = [c.op for c in result.tracked_changes]
    # Must contain at least one delete and one insert (something changed)
    assert "delete" in ops
    assert "insert" in ops

    # Reconstructed old text from equal+delete spans must equal original
    reconstructed_old = "".join(
        c.text for c in result.tracked_changes if c.op in ("equal", "delete")
    )
    assert reconstructed_old == original

    # Reconstructed new text from equal+insert spans must equal replacement
    reconstructed_new = "".join(
        c.text for c in result.tracked_changes if c.op in ("equal", "insert")
    )
    assert reconstructed_new == replacement


# ---------------------------------------------------------------------------
# 2. No change — all ops are "equal", interference_detected=False
# ---------------------------------------------------------------------------


def test_no_change_produces_equal_ops() -> None:
    text = "Governing law shall be New York."
    flag = _whole_contract_flag(0, len(text))

    result = render(text, text, flag, clause_char_start=CLAUSE_CHAR_START)

    assert all(c.op == "equal" for c in result.tracked_changes)
    assert result.interference_detected is False
    assert result.unanchored is False


# ---------------------------------------------------------------------------
# 3. Non-interference passes — change fully within flagged region
# ---------------------------------------------------------------------------


def test_non_interference_passes_when_change_inside_region() -> None:
    # Original: "AAAA [target word] AAAA"
    # We flag only the middle portion and replace a word inside it. The
    # clause lives at whole-contract offset CLAUSE_CHAR_START, so the flag's
    # whole-contract span must be rebased before it lines up with the
    # clause-relative tracked_changes offsets.
    prefix = "Preamble text. "
    flagged_region = "liability is unlimited in all cases"
    suffix = ". End of clause."
    original = prefix + flagged_region + suffix
    replacement = prefix + "liability is limited to direct damages" + suffix

    clause_local_start = len(prefix)
    clause_local_end = len(prefix) + len(flagged_region)
    flag = _whole_contract_flag(clause_local_start, clause_local_end)

    result = render(original, replacement, flag, clause_char_start=CLAUSE_CHAR_START)

    assert result.interference_detected is False
    assert result.unanchored is False


def _old_buggy_interference(original_text: str, replacement_text: str, flag: FlagDTO) -> bool:
    """Replica of the pre-fix comparison (render.py before task 2.1): walks
    clause-relative tracked_changes but compares them directly against the
    raw, whole-contract flag.char_start/char_end -- no rebase, no
    out-of-range/unanchored guard."""
    tracked_changes = diff(original_text, replacement_text)
    char_start = flag.char_start
    char_end = flag.char_end
    old_cursor = 0
    for change in tracked_changes:
        if change.op == "equal":
            old_cursor = change.old_end
        elif change.op == "delete":
            if change.old_start < char_start or change.old_end > char_end:
                return True
            old_cursor = change.old_end
        else:
            insert_pos = old_cursor
            if insert_pos < char_start or insert_pos > char_end:
                return True
    return False


def test_old_contract_relative_comparison_would_have_falsely_flagged_interference() -> None:
    """Repro from the plan: a one-word edit strictly inside the flagged quote,
    with the clause at a non-zero offset, must NOT be interference under the
    fixed (clause-relative) comparison -- even though comparing the *raw*
    whole-contract flag.char_start/char_end against clause-relative
    tracked_changes (the old, buggy behaviour) would have flagged it."""
    prefix = "Preamble text. "
    flagged_region = "liability is unlimited in all cases"
    suffix = ". End of clause."
    original = prefix + flagged_region + suffix
    replacement = prefix + "liability is limited to direct damages" + suffix

    clause_local_start = len(prefix)
    clause_local_end = len(prefix) + len(flagged_region)
    flag = _whole_contract_flag(clause_local_start, clause_local_end)

    # Fixed behaviour: rebase onto the clause before comparing -> no interference.
    result = render(original, replacement, flag, clause_char_start=CLAUSE_CHAR_START)
    assert result.interference_detected is False

    # The old, buggy comparison (no rebase) against the same inputs would
    # have falsely flagged interference, since flag.char_start/char_end are
    # whole-contract offsets far larger than anything in `original`.
    assert _old_buggy_interference(original, replacement, flag) is True


# ---------------------------------------------------------------------------
# 4. Non-interference fails — change outside flagged region
# ---------------------------------------------------------------------------


def test_non_interference_fails_when_change_outside_region() -> None:
    # Flag covers only the middle; we change the prefix (outside)
    prefix = "Modified preamble. "
    flagged = "liability is unlimited"
    suffix = ". End of clause."
    original = "Original preamble. " + flagged + suffix
    replacement = prefix + flagged + suffix

    clause_local_start = len("Original preamble. ")
    clause_local_end = clause_local_start + len(flagged)
    flag = _whole_contract_flag(clause_local_start, clause_local_end)

    result = render(original, replacement, flag, clause_char_start=CLAUSE_CHAR_START)

    assert result.interference_detected is True
    assert result.unanchored is False


def test_strict_mode_raises_non_interference_error() -> None:
    original = "Original preamble. liability is unlimited. End of clause."
    replacement = "Changed preamble. liability is unlimited. End of clause."

    clause_local_start = len("Original preamble. ")
    clause_local_end = clause_local_start + len("liability is unlimited")
    flag = _whole_contract_flag(clause_local_start, clause_local_end)

    with pytest.raises(NonInterferenceError):
        render(original, replacement, flag, clause_char_start=CLAUSE_CHAR_START, strict=True)


def test_strict_mode_does_not_raise_when_change_inside() -> None:
    prefix = "Preamble text. "
    flagged = "liability is unlimited in all cases"
    suffix = ". End of clause."
    original = prefix + flagged + suffix
    replacement = prefix + "liability is limited to direct damages" + suffix

    clause_local_start = len(prefix)
    clause_local_end = len(prefix) + len(flagged)
    flag = _whole_contract_flag(clause_local_start, clause_local_end)

    # Should not raise
    result = render(original, replacement, flag, clause_char_start=CLAUSE_CHAR_START, strict=True)
    assert result.interference_detected is False


# ---------------------------------------------------------------------------
# 5. None char_start/char_end — flag is unanchored, check skipped
# ---------------------------------------------------------------------------


def test_none_char_start_marks_unanchored_and_skips_interference_check() -> None:
    original = "The quick brown fox"
    replacement = "The slow red fox"
    flag = _flag(char_start=None, char_end=None)

    result = render(original, replacement, flag, clause_char_start=CLAUSE_CHAR_START)

    # tracked_changes are still produced
    assert len(result.tracked_changes) > 0
    # No interference detected (check skipped) and flagged as unanchored
    assert result.interference_detected is False
    assert result.unanchored is True


def test_none_char_start_strict_does_not_raise() -> None:
    original = "Some clause text here."
    replacement = "Completely different text here."
    flag = _flag(char_start=None, char_end=None)

    # strict=True must not raise when there is no region to check against
    result = render(original, replacement, flag, clause_char_start=CLAUSE_CHAR_START, strict=True)
    assert result.interference_detected is False
    assert result.unanchored is True


def test_rebased_span_outside_clause_text_marks_unanchored() -> None:
    """A flag whose whole-contract span doesn't actually fall within this
    clause's text (e.g. stale offsets, or the flag belongs to a different
    clause) must be treated as unanchored rather than silently comparing
    against a nonsensical rebased span."""
    original = "Short clause text."
    replacement = "Short revised text."
    # Rebased span (flag.char_start - clause_char_start, ...) would be
    # negative here -- well outside [0, len(original_text)].
    flag = _flag(char_start=10, char_end=20)

    result = render(original, replacement, flag, clause_char_start=CLAUSE_CHAR_START)

    assert result.interference_detected is False
    assert result.unanchored is True


# ---------------------------------------------------------------------------
# 6. Determinism — same inputs always produce same output
# ---------------------------------------------------------------------------


def test_render_uses_word_mode_diff() -> None:
    """Task 5.1: ``render()`` must call ``diff(..., mode="word")``, not the
    char-mode default. A single-letter change inside a word ("organization"
    -> "organisation") distinguishes the two: char mode isolates just the
    changed letter ("z"/"s"); word mode replaces the whole token. This
    pins the wiring itself, not just word-mode's own behaviour (which
    ``test_differ.py`` covers directly) -- reverting render.py's call to
    the char-mode default would pass every other test in this file but
    fail this one.
    """
    original = "The organization will comply with this clause."
    replacement = "The organisation will comply with this clause."
    flag = _whole_contract_flag(0, len(original))

    result = render(original, replacement, flag, clause_char_start=CLAUSE_CHAR_START)

    deleted_text = "".join(c.text for c in result.tracked_changes if c.op == "delete")
    inserted_text = "".join(c.text for c in result.tracked_changes if c.op == "insert")

    assert deleted_text == "organization"
    assert inserted_text == "organisation"


# ---------------------------------------------------------------------------
# 7. allowed_span (task 5.10 / P2-A part 2 step 4)
# ---------------------------------------------------------------------------


def test_allowed_span_none_keeps_pre_task_behaviour() -> None:
    """`allowed_span=None` (the default) must behave exactly as before this
    parameter existed -- the flag's own rebased span is the allowed region."""
    prefix = "Modified preamble. "
    flagged = "liability is unlimited"
    suffix = ". End of clause."
    original = "Original preamble. " + flagged + suffix
    replacement = prefix + flagged + suffix

    clause_local_start = len("Original preamble. ")
    clause_local_end = clause_local_start + len(flagged)
    flag = _whole_contract_flag(clause_local_start, clause_local_end)

    result = render(
        original, replacement, flag, clause_char_start=CLAUSE_CHAR_START, allowed_span=None
    )
    assert result.interference_detected is True


def test_allowed_span_admits_edit_in_quotes_sentence_but_outside_exact_span() -> None:
    """An edit that lands in the quote's containing sentence, but outside
    the exact quoted span, must NOT be interference once `allowed_span` is
    widened to the sentence -- even though the same edit against the flag's
    own narrow span alone (the default, see the test above) would be."""
    original = "Preamble sentence here. The liability is unlimited in scope. Final sentence."
    quote = "unlimited"
    quote_start = original.index(quote)
    quote_end = quote_start + len(quote)
    flag = _whole_contract_flag(quote_start, quote_end)

    # Edit the word right after the quote ("scope" -> "any field"), still
    # inside the same sentence but outside [quote_start, quote_end) itself.
    replacement = original.replace("unlimited in scope", "capped in any field", 1)

    # Without allowed_span: this falls outside the flag's own narrow span.
    bare_result = render(original, replacement, flag, clause_char_start=CLAUSE_CHAR_START)
    assert bare_result.interference_detected is True

    sentence_start = original.index("The liability")
    sentence_end = original.index("Final sentence")  # up to (not including) the next sentence
    result = render(
        original,
        replacement,
        flag,
        clause_char_start=CLAUSE_CHAR_START,
        allowed_span=(sentence_start, sentence_end),
    )
    assert result.interference_detected is False


def test_allowed_span_still_flags_edit_outside_the_widened_region() -> None:
    """An edit outside even the widened `allowed_span` is still interference."""
    original = "Preamble sentence here. The liability is unlimited in scope. Final sentence."
    quote = "unlimited"
    quote_start = original.index(quote)
    quote_end = quote_start + len(quote)
    flag = _whole_contract_flag(quote_start, quote_end)

    # Edit the preamble, well outside the quote's own sentence.
    replacement = original.replace("Preamble sentence here.", "Different preamble.", 1)

    sentence_start = original.index("The liability")
    sentence_end = original.index("Final sentence")
    result = render(
        original,
        replacement,
        flag,
        clause_char_start=CLAUSE_CHAR_START,
        allowed_span=(sentence_start, sentence_end),
    )
    assert result.interference_detected is True


def test_allowed_span_strict_raises_only_when_edit_falls_outside_it() -> None:
    """`strict=True` with `allowed_span` set only raises for a change
    genuinely outside the widened region (task 5.10's 4th required test)."""
    original = "Preamble sentence here. The liability is unlimited in scope. Final sentence."
    quote = "unlimited"
    quote_start = original.index(quote)
    quote_end = quote_start + len(quote)
    flag = _whole_contract_flag(quote_start, quote_end)
    sentence_start = original.index("The liability")
    sentence_end = original.index("Final sentence")

    inside_replacement = original.replace("unlimited in scope", "capped in any field", 1)
    # Does not raise: the edit lands inside the sentence allowed_span covers.
    result = render(
        original,
        inside_replacement,
        flag,
        clause_char_start=CLAUSE_CHAR_START,
        allowed_span=(sentence_start, sentence_end),
        strict=True,
    )
    assert result.interference_detected is False

    outside_replacement = original.replace("Preamble sentence here.", "Different preamble.", 1)
    with pytest.raises(NonInterferenceError):
        render(
            original,
            outside_replacement,
            flag,
            clause_char_start=CLAUSE_CHAR_START,
            allowed_span=(sentence_start, sentence_end),
            strict=True,
        )


def test_determinism() -> None:
    original = "The indemnifying party shall bear all costs and expenses."
    replacement = "The indemnifying party shall bear reasonable costs."
    flag = _whole_contract_flag(0, len(original))

    result_a = render(original, replacement, flag, clause_char_start=CLAUSE_CHAR_START)
    result_b = render(original, replacement, flag, clause_char_start=CLAUSE_CHAR_START)

    assert len(result_a.tracked_changes) == len(result_b.tracked_changes)
    for a, b in zip(result_a.tracked_changes, result_b.tracked_changes, strict=True):
        assert a.op == b.op
        assert a.text == b.text
        assert a.old_start == b.old_start
        assert a.old_end == b.old_end
        assert a.new_start == b.new_start
        assert a.new_end == b.new_end

    assert result_a.interference_detected == result_b.interference_detected
    assert result_a.unanchored == result_b.unanchored
