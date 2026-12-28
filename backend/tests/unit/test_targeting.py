"""Tests for app.services.redline.targeting (task 5.8 / N10): pure clause-
tree-walking and text-splicing helpers used by generate.py to target the
sub-clause that actually contains a flag, rather than always the full
level-1 clause text.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.services.document_processing.canonical import build_canonical
from app.services.document_processing.sections import segment
from app.services.document_processing.types import SectionHint
from app.services.redline import targeting
from tests.ingest_fixtures import all_cases, load_case

_MSA_CASES = ["msa_styled_docx", "msa_runin_docx", "msa_runin_pdf", "msa_scanned_pdf"]


def _clause(text: str, char_start: int, parent_id=None, clause_id=None) -> SimpleNamespace:
    return SimpleNamespace(
        id=clause_id or uuid.uuid4(),
        text=text,
        char_start=char_start,
        char_end=char_start + len(text),
        parent_id=parent_id,
    )


# ---------------------------------------------------------------------------
# find_target_clause
# ---------------------------------------------------------------------------


def test_no_children_is_a_noop() -> None:
    """Today's seed data shape: no clause has a parent_id at all. The
    level-1 clause is returned unchanged, and this must never even touch
    its own char_start/char_end to do so."""
    level1 = _clause("Full clause text here.", 100)
    other_top_level = _clause("Some other unrelated top-level clause.", 500)

    target = targeting.find_target_clause(level1, [level1, other_top_level], 105, 110)

    assert target.id == level1.id
    assert target.text == level1.text
    assert target.char_start == level1.char_start


def test_none_offsets_returns_level1_unchanged() -> None:
    level1 = _clause("Full clause text here.", 100)
    child = _clause("clause", 110, parent_id=level1.id)

    assert targeting.find_target_clause(level1, [level1, child], None, 110).id == level1.id
    assert targeting.find_target_clause(level1, [level1, child], 110, None).id == level1.id


def test_flag_fully_inside_one_child_targets_that_child() -> None:
    """Three children (1, 2, 3) under one level-1 parent; a flag fully
    inside child 2's span targets child 2 specifically, not its siblings
    or the parent."""
    level1 = _clause("A. First sentence. B. Second sentence. C. Third sentence.", 0)
    child1 = _clause("A. First sentence. ", 0, parent_id=level1.id)
    child2 = _clause("B. Second sentence. ", 19, parent_id=level1.id)
    child3 = _clause("C. Third sentence.", 39, parent_id=level1.id)
    all_clauses = [level1, child1, child2, child3]

    # "Second" sits inside child2's own span.
    flag_start = child2.text.index("Second") + child2.char_start
    flag_end = flag_start + len("Second")

    target = targeting.find_target_clause(level1, all_clauses, flag_start, flag_end)

    assert target.id == child2.id
    assert target.text == child2.text
    assert target.char_start == child2.char_start
    assert target.char_end == child2.char_end


def test_flag_crossing_two_children_falls_back_to_parent() -> None:
    """A span that straddles the boundary between child 1 and child 2 is
    fully contained by neither -- the plan's own "a span across two
    children uses the parent" -- so the level-1 parent is used instead."""
    level1 = _clause("A. First sentence. B. Second sentence.", 0)
    child1 = _clause("A. First sentence. ", 0, parent_id=level1.id)
    child2 = _clause("B. Second sentence.", 19, parent_id=level1.id)
    all_clauses = [level1, child1, child2]

    # Starts inside child1, ends inside child2 -- crosses the boundary.
    flag_start = child1.char_start + child1.text.index("sentence")
    flag_end = child2.char_start + child2.text.index("Second") + len("Second")

    target = targeting.find_target_clause(level1, all_clauses, flag_start, flag_end)

    assert target.id == level1.id


def test_descends_multiple_levels_to_deepest_containing_grandchild() -> None:
    level1 = _clause("Parent text. Child one. Grandchild inside child two. Child two tail.", 0)
    child1 = _clause("Parent text. ", 0, parent_id=level1.id)
    child2 = _clause(
        "Child one. Grandchild inside child two. Child two tail.", 13, parent_id=level1.id
    )
    grandchild = _clause(
        "Grandchild inside child two. ", child2.char_start + len("Child one. "), parent_id=child2.id
    )
    all_clauses = [level1, child1, child2, grandchild]

    flag_start = grandchild.char_start + grandchild.text.index("Grandchild")
    flag_end = flag_start + len("Grandchild")

    target = targeting.find_target_clause(level1, all_clauses, flag_start, flag_end)

    assert target.id == grandchild.id


def test_no_fully_containing_child_stops_at_current_node() -> None:
    """Zero children fully contain the flag's span (it falls entirely
    outside every child, e.g. in a gap/heading between them) -- stop at
    the current node rather than raising or guessing."""
    level1 = _clause("A gap. Child text here.", 0)
    child = _clause("Child text here.", 7, parent_id=level1.id)
    all_clauses = [level1, child]

    # Inside the "A gap." prefix, before the child even starts.
    target = targeting.find_target_clause(level1, all_clauses, 0, 5)

    assert target.id == level1.id


# ---------------------------------------------------------------------------
# splice_replacement
# ---------------------------------------------------------------------------


def test_splice_replacement_middle_span() -> None:
    level1_text = "A. First sentence. B. Second sentence. C. Third sentence."
    # child2's span, mirroring test_flag_fully_inside_one_child_targets_that_child.
    target_char_start = 19
    target_char_end = 39
    assert level1_text[target_char_start:target_char_end] == "B. Second sentence. "

    result = targeting.splice_replacement(
        level1_text, 0, target_char_start, target_char_end, "B2. Revised second sentence. "
    )

    assert result == "A. First sentence. B2. Revised second sentence. C. Third sentence."
    # Nothing outside the target span changed.
    assert result[:target_char_start] == level1_text[:target_char_start]
    assert result[result.index("C. Third") :] == level1_text[level1_text.index("C. Third") :]


def test_splice_replacement_full_span_is_identity() -> None:
    """Splicing across the clause's entire own span (the level-1-is-the-
    target no-op case, if it were ever routed through this function
    explicitly) is just the replacement text verbatim."""
    level1_text = "Whole clause text."
    result = targeting.splice_replacement(level1_text, 50, 50, 50 + len(level1_text), "New text.")
    assert result == "New text."


def test_splice_replacement_rebases_by_level1_char_start() -> None:
    level1_text = "0123456789"
    # Contract-level offsets: level1 starts at 1000, target span is
    # [1003, 1006) -- clause-relative [3, 6).
    result = targeting.splice_replacement(level1_text, 1000, 1003, 1006, "XYZ")
    assert result == "012XYZ6789"


def test_splice_replacement_out_of_range_raises() -> None:
    with pytest.raises(ValueError):
        targeting.splice_replacement("short", 0, 10, 20, "replacement")


def test_splice_replacement_negative_start_raises() -> None:
    with pytest.raises(ValueError):
        targeting.splice_replacement("some text", 100, 0, 5, "replacement")


# ---------------------------------------------------------------------------
# splice_replacement -- trailing-separator reattachment fix: a
# non-last child's own span always carries its trailing whitespace/
# separator (sections.py's own child-span convention: a child's char_end
# runs up to its next sibling's own char_start), so this function reads
# that whitespace straight off the ORIGINAL span before splicing and always
# reattaches it, regardless of what the replacement text itself did with
# its own trailing whitespace.
# ---------------------------------------------------------------------------


def test_splice_replacement_middle_child_restores_missing_separator() -> None:
    """A middle child (has both a previous and a next sibling): the
    model's replacement for it drops the trailing separator its own span
    included -- the fix puts it back, so the next sibling's own marker
    still starts its own paragraph."""
    level1_text = "6. Confidentiality.\n\n(a) A.\n\n(b) B.\n\n(c) C."
    a_start = level1_text.index("(a)")
    b_start = level1_text.index("(b)")
    assert level1_text[a_start:b_start] == "(a) A.\n\n"

    result = targeting.splice_replacement(level1_text, 0, a_start, b_start, "(a) Rewritten A.")

    assert result == "6. Confidentiality.\n\n(a) Rewritten A.\n\n(b) B.\n\n(c) C."


def test_splice_replacement_middle_child_already_correct_separator_not_doubled() -> None:
    """Same middle-child span, but the replacement already reproduces the
    original separator exactly -- must not end up doubled."""
    level1_text = "6. Confidentiality.\n\n(a) A.\n\n(b) B.\n\n(c) C."
    a_start = level1_text.index("(a)")
    b_start = level1_text.index("(b)")

    result = targeting.splice_replacement(
        level1_text, 0, a_start, b_start, "(a) Rewritten A.\n\n"
    )

    assert result == "6. Confidentiality.\n\n(a) Rewritten A.\n\n(b) B.\n\n(c) C."


def test_splice_replacement_middle_child_wrong_single_newline_corrected() -> None:
    """The replacement supplies SOME trailing whitespace, but not the
    clause's own real separator (a single "\\n" where the original used a
    blank-line "\\n\\n") -- still corrected to the real one, not merely
    preserved as given."""
    level1_text = "6. Confidentiality.\n\n(a) A.\n\n(b) B.\n\n(c) C."
    a_start = level1_text.index("(a)")
    b_start = level1_text.index("(b)")

    result = targeting.splice_replacement(level1_text, 0, a_start, b_start, "(a) Rewritten A.\n")

    assert result == "6. Confidentiality.\n\n(a) Rewritten A.\n\n(b) B.\n\n(c) C."


def test_splice_replacement_middle_child_extra_newlines_corrected() -> None:
    """The replacement supplies MORE trailing whitespace than the
    original separator -- also corrected down to the real one, not left
    as an inflated run."""
    level1_text = "6. Confidentiality.\n\n(a) A.\n\n(b) B.\n\n(c) C."
    a_start = level1_text.index("(a)")
    b_start = level1_text.index("(b)")

    result = targeting.splice_replacement(
        level1_text, 0, a_start, b_start, "(a) Rewritten A.\n\n\n\n"
    )

    assert result == "6. Confidentiality.\n\n(a) Rewritten A.\n\n(b) B.\n\n(c) C."


def test_splice_replacement_last_child_no_next_sibling_no_spurious_separator() -> None:
    """The LAST child of the LAST section -- nothing follows it at all,
    so its own span has no trailing whitespace to extract. The
    replacement is spliced in exactly as given, with no exception and no
    separator manufactured out of nothing."""
    level1_text = "6. Confidentiality.\n\n(a) A.\n\n(b) B."
    b_start = level1_text.index("(b)")
    end = len(level1_text)
    assert level1_text[b_start:end] == "(b) B."  # no trailing whitespace at all

    result = targeting.splice_replacement(level1_text, 0, b_start, end, "(b) Rewritten B.")

    assert result == "6. Confidentiality.\n\n(a) A.\n\n(b) Rewritten B."


def test_splice_replacement_last_child_among_siblings_keeps_section_tail() -> None:
    """The last child still under its OWN section (not the document's last
    section) carries the section's own trailing separator in its span
    (char_end == the section's own char_end, per sections.py) -- that
    separator is reattached exactly like any other. Real level-1 text
    stops at the section's own end (the next section is a SEPARATE
    level-1 clause, never part of this one's own text), so only
    `level1_text` itself -- not a concatenation with a following
    section -- is ever passed as *level1_text* here."""
    level1_text = "6. Confidentiality.\n\n(a) A.\n\n(b) B.\n\n"
    b_start = level1_text.index("(b)")
    b_end = len(level1_text)  # runs up through the section's own trailing "\n\n"

    result = targeting.splice_replacement(level1_text, 0, b_start, b_end, "(b) Rewritten B.")

    assert result == "6. Confidentiality.\n\n(a) A.\n\n(b) Rewritten B.\n\n"


def test_splice_replacement_child_with_its_own_children_restores_outer_separator() -> None:
    """A child that itself has further nested children -- e.g. "(a)" has
    its own "(i)"/"(ii)" sub-items. Only the OUTER target's own trailing
    separator (relative to its next sibling, "(b)") is restored; this
    fix never reaches inside the replacement text to fix up any inner
    structure the model's reply itself may have mangled -- that is a
    documented limit, not a regression, since the model was shown (and
    is replacing) the whole "(a)" subtree as one unit."""
    level1_text = "6. Confidentiality.\n\n(a) A, split into:\n\n(i) X.\n\n(ii) Y.\n\n(b) B."
    a_start = level1_text.index("(a)")
    b_start = level1_text.index("(b)")
    original_a_span = level1_text[a_start:b_start]
    assert "(i)" in original_a_span and "(ii)" in original_a_span

    # Model's reply rewrites "(a)" wholesale, dropping the outer trailing
    # separator before "(b)" but also gluing its own inner items together.
    replacement = "(a) Rewritten A, split into: (i) Rewritten X.(ii) Rewritten Y."

    result = targeting.splice_replacement(level1_text, 0, a_start, b_start, replacement)

    # Outer separator before the next sibling "(b)" is restored...
    assert result == "6. Confidentiality.\n\n" + replacement + "\n\n(b) B."
    # ...but the inner "(i)"/"(ii)" glue the model itself introduced is
    # left exactly as the model wrote it -- not this function's job.
    assert "(i) Rewritten X.(ii) Rewritten Y." in result
    # The known limit, confirmed rather than merely asserted inline:
    # `subclause_markers_missing` still correctly flags the inner
    # "(ii)" marker lost to the model's own glue, since this fix never
    # reaches inside the replacement text to repair it.
    assert targeting.subclause_markers_missing("6. Confidentiality.", level1_text, result)


def test_splice_replacement_blank_replacement_text_left_as_is() -> None:
    """A blank/empty replacement text is never "corrected" into a bare
    separator with nothing in front of it -- spliced in exactly as given
    (empty), regardless of what trailing whitespace the original span
    had."""
    level1_text = "6. Confidentiality.\n\n(a) A.\n\n(b) B."
    a_start = level1_text.index("(a)")
    b_start = level1_text.index("(b)")

    result = targeting.splice_replacement(level1_text, 0, a_start, b_start, "")

    assert result == "6. Confidentiality.\n\n(b) B."

    # A whitespace-only (not truly empty) replacement is likewise never
    # "corrected" -- `.strip()` being falsy is what the implementation
    # treats as "nothing to reattach a separator onto", same as a fully
    # empty string, so it is spliced in exactly as given too.
    result_whitespace_only = targeting.splice_replacement(
        level1_text, 0, a_start, b_start, "   \n"
    )
    assert result_whitespace_only == "6. Confidentiality.\n\n   \n(b) B."


# ---------------------------------------------------------------------------
# splice_replacement -- real MSA fixture round-trip: strong invariant check
# that splicing a child's own original text (unchanged, just re-spliced
# back in through the real function) always exactly reproduces the real
# level-1 clause's full original text, for EVERY real child clause
# `sections.segment` actually produces on the 4 real MSA fixtures -- not
# just the hand-built examples above.
# ---------------------------------------------------------------------------


def _hints_from_extract(extract_dict: dict) -> list[SectionHint]:
    raw_clauses = (extract_dict.get("output", {}).get("value", {}) or {}).get("clauses") or []
    return [
        SectionHint(
            section_number=c.get("section_number"),
            title=c.get("title"),
            family=c.get("family"),
        )
        for c in raw_clauses
    ]


def test_all_msa_fixture_cases_present() -> None:
    assert set(_MSA_CASES) <= set(all_cases())


@pytest.mark.parametrize("case", _MSA_CASES)
def test_msa_fixture_child_round_trips_through_splice_replacement(case: str) -> None:
    """For every real child clause (level >= 2) `sections.segment`
    produces from a real MSA fixture, splicing that child's OWN original
    text back into its level-1 ancestor's full text via
    `splice_replacement` must exactly reproduce the level-1 ancestor's
    own original text -- the strongest possible invariant check that the
    now-unconditional separator reattachment never corrupts a
    replacement that already matches the original exactly (reattaching
    the same separator onto text that already ends in it, after its own
    trailing whitespace is stripped, is idempotent)."""
    extract_dict, parse_blocks, _answers = load_case(case)
    document = build_canonical(parse_blocks)
    hints = _hints_from_extract(extract_dict)
    clauses, _warnings = segment(document, hints)

    by_ordinal = {c.ordinal: c for c in clauses}

    def _level1_ancestor(clause):
        current = clause
        while current.parent_ordinal is not None:
            current = by_ordinal[current.parent_ordinal]
        return current

    children = [c for c in clauses if c.level >= 2]
    assert children, f"expected at least one real nested child clause in fixture {case!r}"

    saw_trailing_separator = False
    for child in children:
        level1 = _level1_ancestor(child)
        assert level1.level == 1

        # Sanity: the child's own text really is the exact slice of the
        # level-1 ancestor's text at the child's (level-1-relative) span
        # -- the premise `splice_replacement` itself relies on.
        rel_start = child.char_start - level1.char_start
        rel_end = child.char_end - level1.char_start
        assert level1.text[rel_start:rel_end] == child.text

        if child.text != child.text.rstrip():
            saw_trailing_separator = True

        result = targeting.splice_replacement(
            level1.text,
            level1.char_start,
            child.char_start,
            child.char_end,
            child.text.rstrip(),
        )
        assert result == level1.text

    assert saw_trailing_separator, (
        f"expected at least one child with a non-empty trailing separator in fixture {case!r}"
    )
