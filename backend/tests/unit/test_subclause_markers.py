"""Unit tests for ``targeting.subclause_markers_missing`` -- a separate,
narrower, read-only warning from ``heading_dropped``/``repair_heading``
(see ``targeting.py``'s own module-level comment right before the
function): a level-1 clause's own ``.text`` can carry inline sub-paragraph
numbering ("6.1"/"6.2"/"(a)"/"(b)") within its body (``sections.py``'s own
``_classify_break`` splits these into separate level>=2 ``Clause`` rows for
analysis, even though Layer 1/2 flagging always matches text against the
level-1 clause -- generation itself can still be narrowed to a nested
child, per ``targeting.find_target_clause``, when a flag's span falls
fully inside one). A wholesale LLM rewrite can drop/merge/renumber those
markers the same way a dropped top-level heading used to -- this is never
repaired (a reviewer/model can legitimately add/remove/reletter sub-items),
only detected.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from app.services.redline import targeting

_HEADING = "6. Confidentiality."

_OLD_TWO_ITEMS = (
    f"{_HEADING}\n\n"
    "Each party shall protect Confidential Information as follows:\n\n"
    "(a) Each party shall use reasonable care.\n\n"
    "(b) Each party shall not disclose Confidential Information to third "
    "parties.\n"
)


# ---------------------------------------------------------------------------
# Case 0: nothing to do.
# ---------------------------------------------------------------------------


def test_no_heading_text_returns_false_cheaply():
    assert targeting.subclause_markers_missing(None, _OLD_TWO_ITEMS, "anything") is False


def test_blank_heading_text_returns_false():
    assert targeting.subclause_markers_missing("   ", _OLD_TWO_ITEMS, "anything") is False


def test_magicmock_heading_text_never_qualifies():
    # A loosely-typed test double's auto-created truthy attribute must
    # never be mistaken for a real heading string.
    assert targeting.subclause_markers_missing(MagicMock(), _OLD_TWO_ITEMS, "anything") is False


def test_clause_with_no_subitems_returns_false_cheaply():
    old = f"{_HEADING}\n\nSupplier shall comply with applicable law.\n"
    new = f"{_HEADING}\n\nSupplier must comply with all applicable law at all times.\n"
    assert targeting.subclause_markers_missing(_HEADING, old, new) is False


# ---------------------------------------------------------------------------
# Real removal / real addition.
# ---------------------------------------------------------------------------


def test_subitem_dropped_warns():
    new = (
        f"{_HEADING}\n\n"
        "Each party shall protect Confidential Information as follows:\n\n"
        "(a) Each party shall use reasonable care.\n"
    )
    assert targeting.subclause_markers_missing(_HEADING, _OLD_TWO_ITEMS, new) is True


def test_subitem_legitimately_added_does_not_warn():
    new = (
        f"{_HEADING}\n\n"
        "Each party shall protect Confidential Information as follows:\n\n"
        "(a) Each party shall use reasonable care.\n\n"
        "(b) Each party shall not disclose Confidential Information to third "
        "parties.\n\n"
        "(c) Each party shall return Confidential Information on request.\n"
    )
    assert targeting.subclause_markers_missing(_HEADING, _OLD_TWO_ITEMS, new) is False


def test_identity_no_change_does_not_warn():
    assert targeting.subclause_markers_missing(_HEADING, _OLD_TWO_ITEMS, _OLD_TWO_ITEMS) is False


# ---------------------------------------------------------------------------
# Reletter-after-deletion vs. pure reletter (no removal).
# ---------------------------------------------------------------------------


def _three_items(c_text: str) -> str:
    return f"{_HEADING}\n\n(a) First.\n\n(b) Second.\n\n(c) {c_text}\n"


def test_reletter_after_real_removal_warns():
    # (a)(b)(c) -> (a)(b): whatever was (c) is genuinely gone, even though
    # the surviving items kept their own letters (no relettering actually
    # happened here, but this is the baseline "real removal" case).
    old = _three_items("Third.")
    new = f"{_HEADING}\n\n(a) First.\n\n(b) Second.\n"
    assert targeting.subclause_markers_missing(_HEADING, old, new) is True


def test_pure_reletter_with_same_count_does_not_double_count():
    # (a)(b)(c) -> (a)(b)(c): same three labels present, different content
    # under (c) -- nothing is actually missing.
    old = _three_items("Third.")
    new = _three_items("Third, renamed and reworded.")
    assert targeting.subclause_markers_missing(_HEADING, old, new) is False


def test_middle_item_removed_and_tail_relettered_warns():
    # (a)(b)(c) -> (a)(b): content that used to be (b) is dropped and (c)'s
    # content shifts up to become the new (b) -- same label SET survives
    # ((a),(b)) but the old (c) marker is genuinely gone.
    old = _three_items("Third.")
    new = f"{_HEADING}\n\n(a) First.\n\n(b) Third (shifted up).\n"
    assert targeting.subclause_markers_missing(_HEADING, old, new) is True


# ---------------------------------------------------------------------------
# Roman numerals nested under alpha items.
# ---------------------------------------------------------------------------


def test_roman_subsubitem_under_alpha_dropped_warns():
    old = (
        f"{_HEADING}\n\n"
        "(a) Obligations:\n\n"
        "(i) first sub-obligation.\n\n"
        "(ii) second sub-obligation.\n"
    )
    new = f"{_HEADING}\n\n(a) Obligations:\n\n(i) first sub-obligation.\n"
    assert targeting.subclause_markers_missing(_HEADING, old, new) is True


def test_roman_subsubitem_under_alpha_preserved_does_not_warn():
    text = (
        f"{_HEADING}\n\n"
        "(a) Obligations:\n\n"
        "(i) first sub-obligation.\n\n"
        "(ii) second sub-obligation.\n"
    )
    assert targeting.subclause_markers_missing(_HEADING, text, text) is False


# ---------------------------------------------------------------------------
# Mid-sentence prose that merely looks marker-shaped -- never a marker at
# all, on either side, consistent with sections.py's own classification.
# ---------------------------------------------------------------------------


def test_marker_like_text_mid_sentence_is_never_detected_as_a_marker():
    old = f"{_HEADING}\n\nSupplier shall use (a) reasonable efforts to comply.\n"
    new = f"{_HEADING}\n\nSupplier shall use reasonable efforts to comply, in all respects.\n"
    assert targeting.subclause_markers_missing(_HEADING, old, new) is False


def test_marker_like_text_mid_sentence_on_new_side_is_never_detected():
    # The new side gaining a coincidental "(a) ..." mid-sentence must not
    # mask a REAL drop elsewhere -- but this test only confirms the
    # mid-sentence occurrence itself is inert when nothing else changed.
    old = f"{_HEADING}\n\nSupplier shall act in good faith.\n"
    new = f"{_HEADING}\n\nSupplier shall act, as a matter of (a) general practice, in good faith.\n"
    assert targeting.subclause_markers_missing(_HEADING, old, new) is False


# ---------------------------------------------------------------------------
# Numeric sub-clause markers (6.1 / 6.2), and items collapsed into one
# paragraph of prose (still a real drop).
# ---------------------------------------------------------------------------


def test_numeric_subclause_marker_dropped_warns():
    old = (
        f"{_HEADING}\n\n"
        "6.1 Scope. Supplier shall provide the Services.\n\n"
        "6.2 Term. This Agreement continues until terminated.\n"
    )
    new = (
        f"{_HEADING}\n\n"
        "Supplier shall provide the Services, and this Agreement continues "
        "until terminated.\n"
    )
    assert targeting.subclause_markers_missing(_HEADING, old, new) is True


def test_numeric_subclause_markers_preserved_does_not_warn():
    text = (
        f"{_HEADING}\n\n"
        "6.1 Scope. Supplier shall provide the Services.\n\n"
        "6.2 Term. This Agreement continues until terminated.\n"
    )
    assert targeting.subclause_markers_missing(_HEADING, text, text) is False


def test_repeated_alpha_labels_under_different_numeric_parents_losing_one_warns():
    # 6.1 and 6.2 each have their own "(a)"/"(b)" -- a plain set would
    # only ever see {"a", "b"} on both sides and miss that 6.2's own
    # "(b)" specifically went missing while 6.1's "(b)" survived.
    old = (
        f"{_HEADING}\n\n"
        "6.1 Reporting. The parties shall report as follows:\n\n"
        "(a) Supplier shall report monthly.\n\n"
        "(b) Customer shall acknowledge receipt.\n\n"
        "6.2 Remediation. The parties shall remediate as follows:\n\n"
        "(a) Supplier shall propose a remediation plan.\n\n"
        "(b) Customer shall approve the plan within 5 days.\n"
    )
    new = (
        f"{_HEADING}\n\n"
        "6.1 Reporting. The parties shall report as follows:\n\n"
        "(a) Supplier shall report monthly.\n\n"
        "(b) Customer shall acknowledge receipt.\n\n"
        "6.2 Remediation. The parties shall remediate as follows:\n\n"
        "(a) Supplier shall propose a remediation plan.\n"
    )
    assert targeting.subclause_markers_missing(_HEADING, old, new) is True


def test_repeated_alpha_labels_under_different_numeric_parents_all_kept_does_not_warn():
    text = (
        f"{_HEADING}\n\n"
        "6.1 Reporting. The parties shall report as follows:\n\n"
        "(a) Supplier shall report monthly.\n\n"
        "(b) Customer shall acknowledge receipt.\n\n"
        "6.2 Remediation. The parties shall remediate as follows:\n\n"
        "(a) Supplier shall propose a remediation plan.\n\n"
        "(b) Customer shall approve the plan within 5 days.\n"
    )
    assert targeting.subclause_markers_missing(_HEADING, text, text) is False


def test_items_collapsed_inline_into_one_paragraph_warns():
    old = _three_items("Third.")
    new = (
        f"{_HEADING}\n\n"
        "First, Second, and Third shall all apply without any separate "
        "enumeration.\n"
    )
    assert targeting.subclause_markers_missing(_HEADING, old, new) is True


def test_restyled_from_alpha_to_roman_warns():
    # (a)(b) -> (i)(ii): the labels a reviewer/cross-reference elsewhere in
    # the contract would rely on are genuinely gone, even though the new
    # text still enumerates two items.
    old = f"{_HEADING}\n\n(a) First.\n\n(b) Second.\n"
    new = f"{_HEADING}\n\n(i) First.\n\n(ii) Second.\n"
    assert targeting.subclause_markers_missing(_HEADING, old, new) is True


# ---------------------------------------------------------------------------
# New text formatted with single newlines instead of blank-line paragraph
# breaks -- must not cause a false warning when nothing is actually missing.
# ---------------------------------------------------------------------------


def test_new_text_using_single_newlines_is_still_recognized():
    new_single_newline = (
        f"{_HEADING}\n"
        "(a) Each party shall use reasonable care.\n"
        "(b) Each party shall not disclose Confidential Information to third "
        "parties.\n"
    )
    result = targeting.subclause_markers_missing(_HEADING, _OLD_TWO_ITEMS, new_single_newline)
    assert result is False


def test_new_text_using_single_newlines_still_catches_a_real_drop():
    new_single_newline = f"{_HEADING}\n(a) Each party shall use reasonable care.\n"
    assert targeting.subclause_markers_missing(_HEADING, _OLD_TWO_ITEMS, new_single_newline) is True


# ---------------------------------------------------------------------------
# Run-in heading interaction: `repair_heading`'s own case 4 can glue the
# clause's very first sub-item marker onto the SAME line as the restored
# heading (a run-in heading's separator is ". ", not a paragraph break) --
# must not be mistaken for a dropped marker when nothing was actually lost.
# ---------------------------------------------------------------------------

_RUNIN_HEADING = "6. Confidentiality."
_RUNIN_OLD = f"{_RUNIN_HEADING} Each party shall:\n\n(a) A.\n\n(b) B."


def test_runin_heading_restore_does_not_hide_the_first_marker():
    # The model dropped the run-in heading sentence entirely;
    # repair_heading's case 4 restores it, gluing "(a)" onto the same
    # line -- both markers are still genuinely present afterward.
    restored, code = targeting.repair_heading(_RUNIN_HEADING, _RUNIN_OLD, "(a) A.\n\n(b) B.")
    assert code is None
    assert targeting.subclause_markers_missing(_RUNIN_HEADING, _RUNIN_OLD, restored) is False


def test_runin_heading_restore_still_catches_a_real_drop():
    restored, code = targeting.repair_heading(_RUNIN_HEADING, _RUNIN_OLD, "(a) A.")
    assert code is None
    assert targeting.subclause_markers_missing(_RUNIN_HEADING, _RUNIN_OLD, restored) is True


def test_bare_number_heading_does_not_false_positive_on_first_numeric_child():
    # heading_text is a BARE number with no title at all ("6.") -- its
    # own first numeric child ("6.1 Scope. A.") starts with the exact
    # same leading digits as the heading, which must never be mistaken
    # for the run-in-heading-glue shape and stripped down to "1 Scope.
    # A.", wrongly losing the "6.1" marker.
    bare_heading = "6."
    old = f"{bare_heading}\n\n6.1 Scope. A.\n\n6.2 Term. B."
    new = "6.1 Scope. A.\n\n6.2 Term. B."
    assert targeting.subclause_markers_missing(bare_heading, old, new) is False


def test_bare_number_heading_still_catches_a_real_numeric_drop():
    bare_heading = "6."
    old = f"{bare_heading}\n\n6.1 Scope. A.\n\n6.2 Term. B."
    new = "6.1 Scope. A."
    assert targeting.subclause_markers_missing(bare_heading, old, new) is True


def test_marker_like_text_at_paragraph_start_does_count_as_a_marker():
    # Matches sections.py's own classification: a candidate line that
    # genuinely OPENS its own paragraph/line with "(a) ..." is a real
    # marker, even though the same characters mid-sentence are not (see
    # the mid-sentence tests above). This clause's own real sub-item
    # text ("(a) reasonable efforts to mitigate...") is itself exactly
    # this shape.
    old = f"{_HEADING}\n\n(a) reasonable efforts to mitigate the breach.\n"
    new = f"{_HEADING}\n\nSupplier shall act without delay.\n"
    assert targeting.subclause_markers_missing(_HEADING, old, new) is True
