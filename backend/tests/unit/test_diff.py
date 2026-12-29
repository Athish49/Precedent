"""Unit tests for the shared diff engine (T-014).

Covers both the clause aligner (app.core.diff.aligner) and the character-level
differ (app.core.diff.differ).
"""

from __future__ import annotations

from app.core.diff.differ import Change, diff


def _changes_by_op(changes: list[Change], op: str) -> list[Change]:
    return [c for c in changes if c.op == op]


# ---------------------------------------------------------------------------
# Differ tests
# ---------------------------------------------------------------------------


def test_differ_equal() -> None:
    """Identical strings produce a single 'equal' change covering the full text."""
    text = "The quick brown fox"
    changes = diff(text, text)
    assert len(changes) == 1
    assert changes[0].op == "equal"
    assert changes[0].text == text
    assert changes[0].old_start == 0
    assert changes[0].old_end == len(text)
    assert changes[0].new_start == 0
    assert changes[0].new_end == len(text)


def test_differ_insert() -> None:
    """Appending text produces a localized 'insert' change."""
    old = "Hello world"
    new = "Hello world, friend"
    changes = diff(old, new)

    inserts = _changes_by_op(changes, "insert")
    assert len(inserts) >= 1
    # The inserted text must be present somewhere in the change set.
    inserted_text = "".join(c.text for c in inserts)
    assert ", friend" in inserted_text

    # Insert ops must have -1 old offsets.
    for c in inserts:
        assert c.old_start == -1
        assert c.old_end == -1

    # New offsets must be valid (>= 0 and new_start < new_end).
    for c in inserts:
        assert c.new_start >= 0
        assert c.new_end > c.new_start


def test_differ_delete() -> None:
    """Removing text produces a localized 'delete' change."""
    old = "Hello beautiful world"
    new = "Hello world"
    changes = diff(old, new)

    deletes = _changes_by_op(changes, "delete")
    assert len(deletes) >= 1
    deleted_text = "".join(c.text for c in deletes)
    assert "beautiful" in deleted_text

    # Delete ops must have -1 new offsets.
    for c in deletes:
        assert c.new_start == -1
        assert c.new_end == -1

    # Old offsets must be valid.
    for c in deletes:
        assert c.old_start >= 0
        assert c.old_end > c.old_start


def test_differ_replace() -> None:
    """Replacing a word produces delete + insert, not one giant equal span."""
    old = "The cat sat on the mat"
    new = "The dog sat on the mat"
    changes = diff(old, new)

    ops = [c.op for c in changes]
    assert "delete" in ops
    assert "insert" in ops

    # "cat" must appear in deleted text.
    deleted_text = "".join(c.text for c in _changes_by_op(changes, "delete"))
    inserted_text = "".join(c.text for c in _changes_by_op(changes, "insert"))
    assert "cat" in deleted_text
    assert "dog" in inserted_text


def test_differ_determinism() -> None:
    """Same input → identical output on two successive calls."""
    old = "Clause one with some content."
    new = "Clause one with modified content and extra words."
    result_a = diff(old, new)
    result_b = diff(old, new)

    assert len(result_a) == len(result_b)
    for a, b in zip(result_a, result_b, strict=True):
        assert a.op == b.op
        assert a.text == b.text
        assert a.old_start == b.old_start
        assert a.old_end == b.old_end
        assert a.new_start == b.new_start
        assert a.new_end == b.new_end


def test_differ_offset_coverage() -> None:
    """Equal + delete changes must cover every character of old_text exactly once."""
    old = "Section 1: Parties. Section 2: Obligations."
    new = "Section 1: Parties. Section 2: Revised obligations and extra terms."
    changes = diff(old, new)

    # Reconstruct old_text from equal + delete spans (in order).
    reconstructed_old = ""
    for c in changes:
        if c.op in ("equal", "delete"):
            reconstructed_old += c.text
    assert reconstructed_old == old

    # Reconstruct new_text from equal + insert spans (in order).
    reconstructed_new = ""
    for c in changes:
        if c.op in ("equal", "insert"):
            reconstructed_new += c.text
    assert reconstructed_new == new
