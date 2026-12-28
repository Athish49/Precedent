"""Unit tests for the §R2 keyed clause aligner (task 9.1).

Covers `app.core.diff.aligner.align_by_key`, the `clause_key`-keyed
replacement for the legacy, callerless `align`/`Clause` (left untouched;
see `tests/unit/test_diff.py` and `tests/integration/test_determinism.py`,
which this task does not own).
"""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict

from app.core.diff.aligner import ClauseNode, align_by_key

# ── Helpers ───────────────────────────────────────────────────────────────


def _key() -> uuid.UUID:
    return uuid.uuid4()


def _node(
    clause_key: uuid.UUID,
    ordinal: int,
    text: str,
    *,
    level: int = 1,
    parent_key: uuid.UUID | None = None,
    section_number: str | None = None,
) -> ClauseNode:
    return ClauseNode(
        clause_key=clause_key,
        ordinal=ordinal,
        level=level,
        parent_key=parent_key,
        section_number=section_number,
        title=None,
        heading_text=None,
        clause_type="other",
        text=text,
        char_start=0,
        char_end=len(text),
    )


def _by_key(pairs, key) -> object:
    return next(p for p in pairs if p.clause_key == key)


# ── Tests ─────────────────────────────────────────────────────────────────


def test_insert_at_top_no_moved_exactly_one_insert() -> None:
    """Inserting a new top-level clause before everything else must not
    flag the surviving clauses as 'moved', even though their ordinals all
    shift by one."""
    a, b, c = _key(), _key(), _key()
    new_key = _key()

    old = [_node(a, 0, "Alpha text."), _node(b, 1, "Beta text."), _node(c, 2, "Gamma text.")]
    new = [
        _node(new_key, 0, "Brand new clause."),
        _node(a, 1, "Alpha text."),
        _node(b, 2, "Beta text."),
        _node(c, 3, "Gamma text."),
    ]

    pairs = align_by_key(old, new)

    by_change: dict[str, list] = {}
    for p in pairs:
        by_change.setdefault(p.change, []).append(p)

    assert len(by_change.get("inserted", [])) == 1
    assert by_change["inserted"][0].clause_key == new_key
    assert "moved" not in by_change
    assert len(by_change.get("unchanged", [])) == 3


def test_moved_clause_not_delete_plus_insert() -> None:
    """Same clause_key, same (normalised) content, different ordinal
    position among siblings → reported as 'moved', never as a
    delete+insert pair."""
    a, b, c = _key(), _key(), _key()

    old = [_node(a, 0, "Alpha."), _node(b, 1, "Beta."), _node(c, 2, "Gamma.")]
    # b and c swap places.
    new = [_node(a, 0, "Alpha."), _node(c, 1, "Gamma."), _node(b, 2, "Beta.")]

    pairs = align_by_key(old, new)

    assert {p.clause_key for p in pairs} == {a, b, c}
    assert all(p.change != "inserted" and p.change != "deleted" for p in pairs)
    moved = [p for p in pairs if p.change == "moved"]
    # At least one of the swapped pair must be flagged moved (the LIS
    # tie-break may credit either b or c with "staying put").
    assert len(moved) >= 1
    assert {p.clause_key for p in moved} <= {b, c}


def test_delete_in_middle_emitted_at_old_position() -> None:
    """A clause deleted from the middle shows up in the output at the
    position it used to occupy relative to its surviving old siblings,
    not merely omitted or appended at the end."""
    a, b, c = _key(), _key(), _key()

    old = [_node(a, 0, "Alpha."), _node(b, 1, "Beta."), _node(c, 2, "Gamma.")]
    new = [_node(a, 0, "Alpha."), _node(c, 1, "Gamma.")]

    pairs = align_by_key(old, new)
    ordered_keys = [p.clause_key for p in pairs]

    assert ordered_keys == [a, b, c]
    deleted = _by_key(pairs, b)
    assert deleted.change == "deleted"
    assert deleted.new is None
    assert deleted.old is not None


def test_insert_on_tree_boundary_correct_parent() -> None:
    """An insert between two existing children of the same parent must be
    attributed to that parent, not to a sibling or the document root."""
    parent = _key()
    x, y, z = _key(), _key(), _key()

    old = [
        _node(parent, 0, "Parent lead-in."),
        _node(x, 1, "Child X.", level=2, parent_key=parent),
        _node(y, 2, "Child Y.", level=2, parent_key=parent),
    ]
    new = [
        _node(parent, 0, "Parent lead-in."),
        _node(x, 1, "Child X.", level=2, parent_key=parent),
        _node(z, 2, "Child Z.", level=2, parent_key=parent),  # new, between X and Y
        _node(y, 3, "Child Y.", level=2, parent_key=parent),
    ]

    pairs = align_by_key(old, new)
    inserted = _by_key(pairs, z)

    assert inserted.change == "inserted"
    assert inserted.parent_key == parent
    assert inserted.level == 2
    # x and y must stay matched/unchanged, not swept up as moved by the
    # new sibling's insertion.
    assert _by_key(pairs, x).change == "unchanged"
    assert _by_key(pairs, y).change == "unchanged"


def test_renumbered_flag_independent_of_change() -> None:
    """Same content, different section_number label → renumbered=True with
    change left as 'unchanged' (no tree-position change)."""
    a = _key()
    old = [_node(a, 0, "Same text.", section_number="5")]
    new = [_node(a, 0, "Same text.", section_number="6")]

    pairs = align_by_key(old, new)
    assert pairs[0].change == "unchanged"
    assert pairs[0].renumbered is True


def test_modified_takes_precedence_over_moved() -> None:
    """A clause that both moved and had its text edited reports as
    'modified' (content changes take precedence in the single `change`
    field; see align_by_key's docstring for the tradeoff)."""
    a, b = _key(), _key()
    old = [_node(a, 0, "Alpha."), _node(b, 1, "Beta.")]
    new = [_node(b, 0, "Beta, modified."), _node(a, 1, "Alpha.")]

    pairs = align_by_key(old, new)
    assert _by_key(pairs, b).change == "modified"


def test_structural_mover_does_not_displace_untouched_sibling() -> None:
    """A clause that changed parent must not, by sheer old-ordinal luck,
    win the LIS tie-break in its new group and bump out a sibling that
    never actually moved.

    New top-level order: A, O, B, where O used to be a child of some
    other (now-irrelevant) parent. A's and B's old ordinals (5, 6) are
    already strictly increasing on their own -- excluding O's foreign old
    ordinal (1) from the group's LIS input is what keeps both of them
    out of `moved`.
    """
    other_parent = _key()
    a, o, b = _key(), _key(), _key()

    old = [
        _node(a, 5, "Alpha."),
        _node(o, 1, "Orphan.", level=2, parent_key=other_parent),
        _node(b, 6, "Beta."),
    ]
    new = [
        _node(a, 0, "Alpha."),
        _node(o, 1, "Orphan.", level=1, parent_key=None),  # promoted to top level
        _node(b, 2, "Beta."),
    ]

    pairs = align_by_key(old, new)

    assert _by_key(pairs, a).change == "unchanged"
    assert _by_key(pairs, b).change == "unchanged"
    assert _by_key(pairs, o).change == "moved"


def test_determinism() -> None:
    """Running the same alignment twice gives byte-identical results."""
    a, b, c, d = _key(), _key(), _key(), _key()
    old = [
        _node(a, 0, "Alpha."),
        _node(b, 1, "Beta."),
        _node(c, 2, "Gamma."),
    ]
    new = [
        _node(b, 0, "Beta modified."),
        _node(c, 1, "Gamma."),
        _node(d, 2, "Delta, brand new."),
    ]

    def run() -> str:
        pairs = align_by_key(old, new)
        return json.dumps(
            [
                {
                    **{k: v for k, v in asdict(p).items() if k not in ("old", "new")},
                    "clause_key": str(p.clause_key),
                    "parent_key": str(p.parent_key) if p.parent_key else None,
                }
                for p in pairs
            ],
            sort_keys=True,
        )

    assert run() == run() == run()
