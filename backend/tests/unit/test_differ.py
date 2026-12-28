"""Unit tests for task 5.1 (P2-B / plan §8 "Word diff"): word-level
tracked changes.

``diff(old, new, mode="word")`` tokenises on ``\\w+|\\s+|[^\\w\\s]``, maps
tokens to synthetic characters (the ``diff_linesToChars`` trick), diffs,
and maps back to real character offsets -- so a changed word comes back as
one whole-word insert/delete rather than a run of overlapping character
fragments. The ``Change`` shape itself is unchanged from char mode.

``tests/unit/test_diff.py`` already covers char-mode behaviour in detail
(``diff(old, new)`` with no ``mode`` argument); this file adds the
word-mode cases from task 5.1 plus an explicit regression check that char
mode -- the default -- is unaffected by the new parameter.
"""

from __future__ import annotations

import dataclasses
import re

from app.core.diff.differ import Change, diff
from app.services.redline.operations import _changes_to_json

_TOKEN_RE = re.compile(r"\w+|\s+|[^\w\s]")


def _changes_by_op(changes: list[Change], op: str) -> list[Change]:
    return [c for c in changes if c.op == op]


def _token_boundary_offsets(text: str) -> set[int]:
    """Every offset that starts or ends a token under the word-mode
    tokeniser, plus 0 and len(text) (covers the empty-string edge case)."""
    offsets = {0, len(text)}
    for m in _TOKEN_RE.finditer(text):
        offsets.add(m.start())
        offsets.add(m.end())
    return offsets


def _assert_whole_token_boundaries(changes: list[Change], old_text: str, new_text: str) -> None:
    """Task 5.1's actual requirement: word mode never splits a token in
    half. Every change's old_start/old_end (when not -1, i.e. not a pure
    insert) must land on a token boundary of old_text; likewise
    new_start/new_end against new_text. This is the property the one real
    bug found during development violated (a shared trailing "s" sliding
    out of "days"/"months" into the next equal run) -- substring-presence
    checks on joined text do not catch that class of bug, only this
    boundary check does.
    """
    old_boundaries = _token_boundary_offsets(old_text)
    new_boundaries = _token_boundary_offsets(new_text)
    for c in changes:
        if c.old_start != -1:
            assert c.old_start in old_boundaries, (c.op, c.text, c.old_start)
            assert c.old_end in old_boundaries, (c.op, c.text, c.old_end)
        if c.new_start != -1:
            assert c.new_start in new_boundaries, (c.op, c.text, c.new_start)
            assert c.new_end in new_boundaries, (c.op, c.text, c.new_end)


def _assert_offsets_reconstruct(changes: list[Change], old_text: str, new_text: str) -> None:
    reconstructed_old = "".join(c.text for c in changes if c.op in ("equal", "delete"))
    reconstructed_new = "".join(c.text for c in changes if c.op in ("equal", "insert"))
    assert reconstructed_old == old_text
    assert reconstructed_new == new_text

    for c in changes:
        if c.op == "insert":
            assert c.old_start == -1 and c.old_end == -1
            assert c.new_start >= 0 and c.new_end > c.new_start
            assert new_text[c.new_start : c.new_end] == c.text
        elif c.op == "delete":
            assert c.new_start == -1 and c.new_end == -1
            assert c.old_start >= 0 and c.old_end > c.old_start
            assert old_text[c.old_start : c.old_end] == c.text
        else:  # equal
            assert old_text[c.old_start : c.old_end] == c.text
            assert new_text[c.new_start : c.new_end] == c.text


# ---------------------------------------------------------------------------
# Word mode: number swap, party-name swap, whole-phrase rewrite.
# ---------------------------------------------------------------------------


def test_word_mode_number_swap_is_whole_word() -> None:
    old = "The term shall be thirty (30) days from the effective date."
    new = "The term shall be six (6) months from the effective date."

    changes = diff(old, new, mode="word")
    _assert_offsets_reconstruct(changes, old, new)
    _assert_whole_token_boundaries(changes, old, new)

    deletes = _changes_by_op(changes, "delete")
    inserts = _changes_by_op(changes, "insert")

    deleted_text = "".join(c.text for c in deletes)
    inserted_text = "".join(c.text for c in inserts)

    # The whole changed words come back intact, not fragmented into
    # overlapping character runs (e.g. no stray single-letter "t" shared
    # between "thirty" and "six").
    assert "thirty" in deleted_text
    assert "30" in deleted_text
    assert "days" in deleted_text
    assert "six" in inserted_text
    assert "6" in inserted_text
    assert "months" in inserted_text


def test_word_mode_party_name_swap_is_whole_word() -> None:
    old = "This Agreement is entered into by and between Acme Corp and the Counterparty."
    new = "This Agreement is entered into by and between Globex Inc and the Counterparty."

    changes = diff(old, new, mode="word")
    _assert_offsets_reconstruct(changes, old, new)
    _assert_whole_token_boundaries(changes, old, new)

    deleted_text = "".join(c.text for c in _changes_by_op(changes, "delete"))
    inserted_text = "".join(c.text for c in _changes_by_op(changes, "insert"))

    assert "Acme" in deleted_text
    assert "Corp" in deleted_text
    assert "Globex" in inserted_text
    assert "Inc" in inserted_text

    # No fragment of "Acme"/"Corp" should leak into the inserted text (and
    # vice versa) -- that would indicate char-level fragmentation instead
    # of a clean whole-word replace.
    assert "Globex" not in deleted_text
    assert "Acme" not in inserted_text


def test_word_mode_whole_phrase_rewrite_is_whole_word() -> None:
    old = "The liability of either party shall be unlimited under this clause."
    new = "The liability of either party shall be capped at the contract value."

    changes = diff(old, new, mode="word")
    _assert_offsets_reconstruct(changes, old, new)
    _assert_whole_token_boundaries(changes, old, new)

    deleted_text = "".join(c.text for c in _changes_by_op(changes, "delete"))
    inserted_text = "".join(c.text for c in _changes_by_op(changes, "insert"))

    assert "unlimited" in deleted_text
    assert "under" in deleted_text
    assert "this" in deleted_text
    assert "clause" in deleted_text

    assert "capped" in inserted_text
    assert "at" in inserted_text
    assert "the" in inserted_text
    assert "contract" in inserted_text
    assert "value" in inserted_text

    # Shared prefix "The liability of either party shall be " stays a
    # single equal run rather than being chopped up.
    equals = _changes_by_op(changes, "equal")
    assert any(c.text.startswith("The liability of either party shall be") for c in equals)


def test_word_mode_identical_strings_are_single_equal_run() -> None:
    text = "Governing law shall be the State of New York."
    changes = diff(text, text, mode="word")
    assert len(changes) == 1
    assert changes[0].op == "equal"
    assert changes[0].text == text


def test_word_mode_determinism() -> None:
    old = "The indemnifying party shall bear all costs and expenses."
    new = "The indemnifying party shall bear reasonable costs."

    result_a = diff(old, new, mode="word")
    result_b = diff(old, new, mode="word")

    assert len(result_a) == len(result_b)
    for a, b in zip(result_a, result_b, strict=True):
        assert a.op == b.op
        assert a.text == b.text
        assert a.old_start == b.old_start
        assert a.old_end == b.old_end
        assert a.new_start == b.new_start
        assert a.new_end == b.new_end


# ---------------------------------------------------------------------------
# operations._changes_to_json must use mode="word" too (spec: "S3 passes
# mode='word' in render and operations._changes_to_json").
# ---------------------------------------------------------------------------


def test_changes_to_json_uses_word_mode() -> None:
    old = "The organization will comply."
    new = "The organisation will comply."

    got = _changes_to_json(old, new)
    expected = [dataclasses.asdict(c) for c in diff(old, new, mode="word")]
    assert got == expected

    # Pin the distinguishing behaviour directly: char mode would isolate
    # just "z"/"s"; word mode (what _changes_to_json must use) replaces the
    # whole token. Reverting _changes_to_json's call to char mode would
    # pass the dict-equality assertion above trivially (both sides char
    # mode) but fail this one.
    deleted = "".join(d["text"] for d in got if d["op"] == "delete")
    inserted = "".join(d["text"] for d in got if d["op"] == "insert")
    assert deleted == "organization"
    assert inserted == "organisation"


# ---------------------------------------------------------------------------
# Char mode (default) regression: unchanged from pre-5.1 behaviour.
# ---------------------------------------------------------------------------


def test_char_mode_is_default_and_unchanged() -> None:
    """``diff(old, new)`` with no mode argument keeps diffing at the
    character level, exactly as before task 5.1 introduced ``mode``."""
    old = "The cat sat on the mat"
    new = "The dog sat on the mat"

    changes_default = diff(old, new)
    changes_explicit_char = diff(old, new, mode="char")

    assert len(changes_default) == len(changes_explicit_char)
    for a, b in zip(changes_default, changes_explicit_char, strict=True):
        assert a.op == b.op
        assert a.text == b.text
        assert a.old_start == b.old_start
        assert a.old_end == b.old_end
        assert a.new_start == b.new_start
        assert a.new_end == b.new_end

    ops = [c.op for c in changes_default]
    assert "delete" in ops
    assert "insert" in ops
    deleted_text = "".join(c.text for c in changes_default if c.op == "delete")
    inserted_text = "".join(c.text for c in changes_default if c.op == "insert")
    assert "cat" in deleted_text
    assert "dog" in inserted_text


def test_char_mode_can_fragment_within_a_word() -> None:
    """Char mode may legitimately produce sub-word fragments (that's the
    whole reason word mode exists): a one-letter change inside a word is
    diffed as a single-character delta, not a whole-word replace."""
    old = "The organization will comply."
    new = "The organisation will comply."

    changes = diff(old, new, mode="char")
    deleted_text = "".join(c.text for c in changes if c.op == "delete")
    inserted_text = "".join(c.text for c in changes if c.op == "insert")

    # Char mode isolates just the changed letter ("z" -> "s"), not the
    # whole word.
    assert deleted_text == "z"
    assert inserted_text == "s"


def test_word_mode_single_letter_change_still_whole_word() -> None:
    """The same single-letter change, under word mode, replaces the whole
    token rather than isolating the one changed character."""
    old = "The organization will comply."
    new = "The organisation will comply."

    changes = diff(old, new, mode="word")
    deleted_text = "".join(c.text for c in changes if c.op == "delete")
    inserted_text = "".join(c.text for c in changes if c.op == "insert")

    assert deleted_text == "organization"
    assert inserted_text == "organisation"
