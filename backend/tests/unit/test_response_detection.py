"""Unit tests for the N14 counterparty-response classifier (task 9.2).

Pure function under test: `app.services.redline.response_detection.classify`.
No DB, no LLM, no network -- all fixtures are plain strings.
"""

from __future__ import annotations

from app.services.redline.response_detection import _Hunk, _hunks_match, classify

ORIGINAL_SIMPLE = "Tenant shall pay rent within 30 days of the invoice date."
OUR_FINAL_SIMPLE = "Tenant shall pay rent within 15 days of the invoice date."

ORIGINAL_TWO_EDITS = (
    "Tenant shall pay rent within 30 days of the invoice date. "
    "Landlord shall give 10 days notice before entering the premises."
)
OUR_FINAL_TWO_EDITS = (
    "Tenant shall pay rent within 15 days of the invoice date. "
    "Landlord shall give 20 days notice before entering the premises."
)


def test_accepted_next_text_equals_our_final():
    kind, detail = classify(ORIGINAL_SIMPLE, OUR_FINAL_SIMPLE, OUR_FINAL_SIMPLE, {})
    assert kind == "accepted"
    assert detail["reason"] == "next_text_equals_our_final"


def test_accepted_when_our_final_is_a_deletion_and_they_delete_too():
    """Fail-safe edge case: if our redline proposed deleting the clause
    (our_final == "") and the counterparty's next round also has it gone,
    that is them taking our proposal -- `accepted`, not `removed`. The
    equality check must run before the emptiness/removed check."""
    kind, detail = classify(ORIGINAL_SIMPLE, "", "", {})
    assert kind == "accepted"
    assert detail["reason"] == "next_text_equals_our_final"


def test_ignored_next_text_equals_original():
    kind, detail = classify(ORIGINAL_SIMPLE, OUR_FINAL_SIMPLE, ORIGINAL_SIMPLE, {})
    assert kind == "ignored"
    assert detail["reason"] == "next_text_equals_original"


def test_ignored_edge_case_no_changes_anywhere():
    """next_text identical to original, with our_final also identical to
    original -- a redline that in fact proposed nothing. `accepted` is
    never the right label for a no-op redline (we have no actual proposal
    for them to have taken), so this reads as `ignored`, flagged with
    `no_op_redline` in `detail` so a caller can distinguish it from a real
    counterparty response to a real proposal."""
    kind, detail = classify(ORIGINAL_SIMPLE, ORIGINAL_SIMPLE, ORIGINAL_SIMPLE, {})
    assert kind == "ignored"
    assert detail["no_op_redline"] is True


def test_removed_empty_next_text():
    kind, detail = classify(ORIGINAL_SIMPLE, OUR_FINAL_SIMPLE, "", {})
    assert kind == "removed"
    assert detail["reason"] == "next_text_empty_or_near_empty"


def test_removed_low_similarity_unrelated_clause():
    original = (
        "Tenant shall pay rent within 30 days of the invoice date under this lease agreement."
    )
    our_final = (
        "Tenant shall pay rent within 15 days of the invoice date under this lease agreement."
    )
    next_text = (
        "Force Majeure. Neither party is liable for delays caused by "
        "events beyond reasonable control."
    )
    kind, detail = classify(original, our_final, next_text, {})
    assert kind == "removed"
    assert detail["reason"] == "low_similarity_to_both"
    assert detail["similarity_to_original"] < 50.0
    assert detail["similarity_to_our_final"] < 50.0


def test_accepted_with_changes_all_our_hunks_present_plus_extra():
    next_text = OUR_FINAL_SIMPLE + " This clause may be amended in writing."
    kind, detail = classify(ORIGINAL_SIMPLE, OUR_FINAL_SIMPLE, next_text, {})
    assert kind == "accepted_with_changes"
    assert detail["matched_hunks"] == detail["total_hunks"]
    assert detail["total_hunks"] >= 1


def test_accepted_with_changes_phrasing_drift_on_our_edit():
    """The counterparty kept our substantive edit but phrased it slightly
    differently ('15' -> '15 business') rather than appending a separate
    sentence -- this must still match, because our inserted token run is a
    contiguous subrun of theirs, not because the whole hunk is byte-equal."""
    next_text = "Tenant shall pay rent within 15 business days of the invoice date."
    kind, detail = classify(ORIGINAL_SIMPLE, OUR_FINAL_SIMPLE, next_text, {})
    assert kind == "accepted_with_changes"
    assert detail["matched_hunks"] == detail["total_hunks"] == 1


def test_whitespace_noise_in_original_does_not_inflate_matches():
    """A raw newline in `original` that neither `our_final` nor `next_text`
    carries must not register as a spurious hunk that both sides trivially
    "match" on, which would otherwise turn a real `countered` into a false
    `partially_accepted`. Diffing must happen on whitespace-normalized text,
    not on the raw rewritten original."""
    original = (
        "Tenant shall pay rent within 30 days of the invoice date.\n"
        "Landlord shall give 10 days notice before entering the premises."
    )
    our_final = (
        "Tenant shall pay rent within 15 days of the invoice date. "
        "Landlord shall give 20 days notice before entering the premises."
    )
    next_text = (
        "Tenant shall pay rent within 45 days of the invoice date. "
        "Landlord shall give 10 days notice before entering the premises."
    )
    kind, detail = classify(original, our_final, next_text, {})
    assert kind == "countered"
    assert detail["matched_hunks"] == 0
    assert detail["total_hunks"] == 2


def test_partially_accepted_some_hunks_present():
    # Counterparty took the rent-days edit but reverted the notice-days
    # edit back to the original -- one of our two substitutions survives.
    next_text = (
        "Tenant shall pay rent within 15 days of the invoice date. "
        "Landlord shall give 10 days notice before entering the premises."
    )
    kind, detail = classify(ORIGINAL_TWO_EDITS, OUR_FINAL_TWO_EDITS, next_text, {})
    assert kind == "partially_accepted"
    assert detail["total_hunks"] == 2
    assert detail["matched_hunks"] == 1
    assert detail["ratio"] == 0.5


def test_countered_none_of_our_hunks_present():
    # Counterparty made their own, different edits to both numbers instead
    # of taking either of ours.
    next_text = (
        "Tenant shall pay rent within 45 days of the invoice date. "
        "Landlord shall give 10 days notice before entering the premises."
    )
    kind, detail = classify(ORIGINAL_TWO_EDITS, OUR_FINAL_TWO_EDITS, next_text, {})
    assert kind == "countered"
    assert detail["matched_hunks"] == 0
    assert detail["total_hunks"] == 2


def test_cross_reference_mapped_renumber_reads_as_accepted():
    """A section got renumbered between rounds (4.2 -> 5.1) and the
    counterparty changed nothing else -- rewriting through key_map must
    absorb the pure renumbering so this still reads as `accepted`, not a
    false `countered`."""
    original = "Tenant shall pay rent within 30 days, as set out in Section 4.2."
    our_final = "Tenant shall pay rent within 15 days, as set out in Section 4.2."
    next_text = "Tenant shall pay rent within 15 days, as set out in Section 5.1."
    kind, detail = classify(original, our_final, next_text, {"4.2": "5.1"})
    assert kind == "accepted"
    assert {"old": "4.2", "new": "5.1"} in detail["cross_references_rewritten"]


def test_unmapped_cross_reference_retarget_is_not_silently_accepted():
    """The counterparty retargeted the cross-reference to a section NOT in
    key_map, while also taking our substantive number edit. This must not
    be reported as a clean `accepted` -- the plan calls this case out
    explicitly ("a retargeted cross-reference reads as countered"); here,
    since our one substantive hunk IS present, the fail-safe outcome is
    `accepted_with_changes` rather than a false `accepted`."""
    original = "Tenant shall pay rent within 30 days, as set out in Section 4.2."
    our_final = "Tenant shall pay rent within 15 days, as set out in Section 4.2."
    next_text = "Tenant shall pay rent within 15 days, as set out in Section 9.9."
    kind, _ = classify(original, our_final, next_text, {"4.2": "5.1"})
    assert kind != "accepted"
    assert kind == "accepted_with_changes"


def test_unmapped_cross_reference_retarget_alone_reads_as_countered():
    """Plan's explicit N14 test case: "a retargeted cross-reference reads
    as countered." Here the redline made no substantive edit at all (a
    pure renumbering-adjacent no-op); the counterparty's next round
    retargets the reference to a section outside key_map. With no
    substantive hunk of ours to find, this must not read as `accepted` or
    `ignored` -- it is a genuine, unexplained change: `countered`."""
    original = "Tenant shall pay rent as set out in Section 4.2."
    next_text = "Tenant shall pay rent as set out in Section 9.9."
    kind, detail = classify(original, original, next_text, {"4.2": "5.1"})
    assert kind == "countered"
    assert detail["reason"] == "no_op_redline_but_next_text_changed"


def test_cross_reference_inside_our_insertion_mapped_reads_as_accepted():
    """Realistic N14 shape: our redline itself *added* a cross-reference
    (not present in `original`), and the only thing that changed next round
    is that reference getting renumbered through key_map. Control for the
    unmapped-retarget-inside-insertion test below."""
    original = "Tenant shall pay rent monthly."
    our_final = "Tenant shall pay rent monthly, as set out in Section 4.2."
    next_text = "Tenant shall pay rent monthly, as set out in Section 5.1."
    kind, detail = classify(original, our_final, next_text, {"4.2": "5.1"})
    assert kind == "accepted"
    assert {"old": "4.2", "new": "5.1"} in detail["cross_references_rewritten"]


def test_cross_reference_inside_our_insertion_unmapped_reads_as_countered():
    """Same shape as above, but the counterparty's next round retargets our
    newly-added reference to a section OUTSIDE key_map. Our inserted text
    ('as set out in Section 5.1.') is then not a contiguous subrun of
    theirs ('as set out in Section 9.9.'), so the hunk does not match --
    this is the realistic version of the plan's "a retargeted cross-
    reference reads as countered" test (the other variant, with no
    substantive edit at all, is covered separately)."""
    original = "Tenant shall pay rent monthly."
    our_final = "Tenant shall pay rent monthly, as set out in Section 4.2."
    next_text = "Tenant shall pay rent monthly, as set out in Section 9.9."
    kind, detail = classify(original, our_final, next_text, {"4.2": "5.1"})
    assert kind == "countered"
    assert detail["matched_hunks"] == 0


def test_cross_reference_rewrite_does_not_mangle_longer_subsection_label():
    """'Section 4.2' must not be rewritten inside 'Section 4.2.1' -- the
    boundary check requires a '.' to be followed by whitespace/end, not
    just any non-word character, so a sub-subsection label is left alone."""
    original = "See Section 4.2.1 for details. Tenant shall pay rent monthly."
    our_final = "See Section 4.2.1 for details. Tenant shall pay rent weekly."
    next_text = "See Section 4.2.1 for details. Tenant shall pay rent weekly."
    kind, detail = classify(original, our_final, next_text, {"4.2": "5.1"})
    assert kind == "accepted"
    # Nothing should have been rewritten: "4.2" never appears as a
    # standalone label, only as a prefix of "4.2.1".
    assert detail["cross_references_rewritten"] == []


def test_cross_reference_rewrite_does_not_cascade_through_chained_renames():
    """{"4.2": "5.1", "5.1": "6.0"} must not cascade on one piece of text:
    a '5.1' produced by rewriting '4.2' must not itself be rewritten again
    into '6.0' in the same pass. Both references are pre-existing in
    `original`/`our_final` (a no-op redline) and next_text reflects both
    renumbered independently -- a cascade would turn the second "5.1" into
    "6.0" twice, producing "6.0 and 6.0" in the rewritten original/final,
    which would then fail to equal next_text."""
    original = "See Section 4.2 and Section 5.1."
    next_text = "See Section 5.1 and Section 6.0."
    kind, detail = classify(original, original, next_text, {"4.2": "5.1", "5.1": "6.0"})
    assert kind == "ignored"
    assert {"old": "4.2", "new": "5.1"} in detail["cross_references_rewritten"]
    assert {"old": "5.1", "new": "6.0"} in detail["cross_references_rewritten"]


def test_hunk_anchor_tolerance_rejects_same_text_edit_at_wrong_position():
    """Our edit and their edit both substitute '30' -> something at a
    position in `original`, but at two *different* occurrences of '30'
    more than `_HUNK_CONTEXT_TOKENS` apart -- same deleted/inserted text
    is not enough to count as the same hunk if it is not anchored at
    (roughly) the same place. Confirmed by temporarily disabling the
    anchor-distance check during development: without it, this fixture
    wrongly returns `accepted_with_changes` instead of `countered`."""
    original = (
        "Tenant shall pay rent within 30 days of invoice. "
        "Landlord shall give 30 days notice before termination."
    )
    our_final = (
        "Tenant shall pay rent within 15 days of invoice. "
        "Landlord shall give 30 days notice before termination."
    )
    next_text = (
        "Tenant shall pay rent within 30 days of invoice. "
        "Landlord shall give 15 days notice before termination."
    )
    kind, detail = classify(original, our_final, next_text, {})
    assert kind == "countered"
    assert detail["matched_hunks"] == 0
    assert detail["total_hunks"] == 1


def test_cross_reference_rewrite_handles_section_sign_without_space():
    original = "Tenant shall pay rent as set out in §4.2."
    our_final = original
    next_text = "Tenant shall pay rent as set out in §5.1."
    kind, detail = classify(original, our_final, next_text, {"4.2": "5.1"})
    assert kind == "ignored"
    assert {"old": "4.2", "new": "5.1"} in detail["cross_references_rewritten"]


def test_cross_reference_rewrite_handles_parenthesized_subreference():
    """'Section 4.2(a)' is a common form where the label is immediately
    followed by '(' rather than whitespace/punctuation -- the boundary
    lookahead must accept it so a pure renumber here is absorbed too."""
    original = "As provided in Section 4.2(a) of this agreement."
    our_final = original
    next_text = "As provided in Section 5.1(a) of this agreement."
    kind, detail = classify(original, our_final, next_text, {"4.2": "5.1"})
    assert kind == "ignored"
    assert {"old": "4.2", "new": "5.1"} in detail["cross_references_rewritten"]


def test_hunk_anchor_tolerance_accepts_drift_up_to_three_tokens_exactly():
    """Direct test of `_hunks_match`'s anchor tolerance, isolated from
    diff-match-patch's fusing behavior (see
    `test_adjacent_edit_may_fuse_into_one_hunk_and_read_as_countered`),
    since realistic diff fixtures rarely produce controlled, nonzero
    drift. 3 tokens apart matches; 4 does not; a pure deletion never
    matches a non-empty insert at the same anchor."""
    base = {"old_text_norm": "X", "new_text_norm": "Y"}
    within = _Hunk(old_token_start=0, old_token_end=0, **base)
    at_limit = _Hunk(old_token_start=3, old_token_end=3, **base)
    beyond_limit = _Hunk(old_token_start=4, old_token_end=4, **base)
    assert _hunks_match(within, at_limit) is True
    assert _hunks_match(within, beyond_limit) is False

    pure_delete = _Hunk(old_token_start=0, old_token_end=0, old_text_norm="X", new_text_norm="")
    pure_insert_same_anchor = _Hunk(
        old_token_start=0, old_token_end=0, old_text_norm="X", new_text_norm="Z"
    )
    assert _hunks_match(pure_delete, pure_insert_same_anchor) is False


def test_adjacent_edit_may_fuse_into_one_hunk_and_read_as_countered():
    """Known, documented limit: if the counterparty's edit sits within one
    token of ours (here, changing the plural 'days' right next to the
    number we changed), diff-match-patch's `diff_cleanupSemantic` fuses the
    number and the adjacent word into a single delete/insert pair ('30
    days' -> '15 day'), rather than two separate hunks. Our hunk's deleted
    text ('30') then doesn't equal theirs ('30 days'), so this reads as
    `countered` rather than `accepted_with_changes` -- the conservative
    direction per working-agreement #6, so the matcher is intentionally
    not loosened to subrun-match the *deleted* side too (that would risk
    a token of ours coincidentally appearing in an unrelated deletion)."""
    original = "Tenant shall pay rent within 30 days of the invoice date."
    our_final = "Tenant shall pay rent within 15 days of the invoice date."
    next_text = "Tenant shall pay rent within 15 day of the invoice date."
    kind, detail = classify(original, our_final, next_text, {})
    assert kind == "countered"
    assert detail["matched_hunks"] == 0


def test_detail_is_json_serializable_across_all_six_kinds():
    import json

    fixtures = [
        classify(ORIGINAL_SIMPLE, OUR_FINAL_SIMPLE, OUR_FINAL_SIMPLE, {}),  # accepted
        classify(ORIGINAL_SIMPLE, OUR_FINAL_SIMPLE, ORIGINAL_SIMPLE, {}),  # ignored
        classify(ORIGINAL_SIMPLE, OUR_FINAL_SIMPLE, "", {}),  # removed
        classify(
            ORIGINAL_SIMPLE,
            OUR_FINAL_SIMPLE,
            OUR_FINAL_SIMPLE + " This clause may be amended in writing.",
            {},
        ),  # accepted_with_changes
        classify(
            ORIGINAL_TWO_EDITS,
            OUR_FINAL_TWO_EDITS,
            "Tenant shall pay rent within 15 days of the invoice date. "
            "Landlord shall give 10 days notice before entering the premises.",
            {},
        ),  # partially_accepted
        classify(
            ORIGINAL_TWO_EDITS,
            OUR_FINAL_TWO_EDITS,
            "Tenant shall pay rent within 45 days of the invoice date. "
            "Landlord shall give 10 days notice before entering the premises.",
            {},
        ),  # countered
    ]
    seen_kinds = {kind for kind, _ in fixtures}
    assert seen_kinds == {
        "accepted",
        "ignored",
        "removed",
        "accepted_with_changes",
        "partially_accepted",
        "countered",
    }
    for _kind, detail in fixtures:
        json.dumps(detail)  # raises if anything isn't JSON-clean


def test_classify_is_deterministic():
    args = (ORIGINAL_TWO_EDITS, OUR_FINAL_TWO_EDITS, ORIGINAL_SIMPLE, {"4.2": "5.1"})
    assert classify(*args) == classify(*args)


def test_module_is_pure_no_db_llm_or_network_imports():
    import ast
    from pathlib import Path

    module_path = (
        Path(__file__).parent.parent.parent
        / "app"
        / "services"
        / "redline"
        / "response_detection.py"
    )
    tree = ast.parse(module_path.read_text())
    banned = (
        "sqlalchemy",
        "asyncpg",
        "psycopg",
        "httpx",
        "requests",
        "anthropic",
        "app.db",
        "app.core.llm",
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module] if node.module else []
        else:
            continue
        for name in names:
            assert not any(name.startswith(b) for b in banned), f"unexpected import: {name}"
