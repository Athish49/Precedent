"""Tests for document_processing/clause_matching.py (task 7.7; plan §R2).

Pure module, no DB, no network. Builds small synthetic `ClauseLike` sets by
hand to exercise each pass and the measured-threshold edge cases.
"""

from __future__ import annotations

from uuid import uuid4

from rapidfuzz import fuzz

from app.services.document_processing.clause_matching import (
    ClauseLike,
    match_clauses,
    normalize_text,
)

CONFIDENTIALITY_TEXT = (
    "Each party shall keep the other party's Confidential Information "
    "confidential and shall not disclose it to any third party without "
    "prior written consent, except as required by law or regulation."
)

PAYMENT_TEXT = (
    "Customer shall pay all invoiced amounts within Net 30 days of the "
    "invoice date. Late payments accrue interest at 1.5% per month."
)

DISPUTES_TEXT = (
    "All disputes under this Agreement shall be resolved through binding arbitration in New York."
)


def _c(
    ordinal,
    text,
    *,
    level=1,
    parent_ordinal=None,
    section_number=None,
    title=None,
    clause_type="other",
    clause_key=None,
):
    return ClauseLike(
        ordinal=ordinal,
        level=level,
        parent_ordinal=parent_ordinal,
        section_number=section_number,
        title=title,
        text=text,
        clause_type=clause_type,
        clause_key=clause_key or uuid4(),
    )


def test_identity_reuse_same_input_twice():
    prev = [
        _c(0, CONFIDENTIALITY_TEXT, title="Confidentiality", clause_type="confidentiality"),
        _c(1, PAYMENT_TEXT, title="Payment", clause_type="payment"),
    ]
    new = [
        _c(0, CONFIDENTIALITY_TEXT, title="Confidentiality", clause_type="confidentiality"),
        _c(1, PAYMENT_TEXT, title="Payment", clause_type="payment"),
    ]
    result = match_clauses(prev, new)
    assert result[0].clause_key == prev[0].clause_key
    assert result[1].clause_key == prev[1].clause_key
    assert result[0].method == "hash"
    assert result[1].method == "hash"
    # keys unique per version
    assert len({m.clause_key for m in result.values()}) == len(result)


def test_insert_at_top_keeps_all_keys():
    prev = [
        _c(0, CONFIDENTIALITY_TEXT, title="Confidentiality", clause_type="confidentiality"),
        _c(1, PAYMENT_TEXT, title="Payment", clause_type="payment"),
    ]
    new = [
        _c(0, "A brand new introductory recital that did not exist before.", title="Recitals"),
        _c(1, CONFIDENTIALITY_TEXT, title="Confidentiality", clause_type="confidentiality"),
        _c(2, PAYMENT_TEXT, title="Payment", clause_type="payment"),
    ]
    result = match_clauses(prev, new)
    assert result[1].clause_key == prev[0].clause_key
    assert result[2].clause_key == prev[1].clause_key
    assert result[0].method == "new"
    assert len({m.clause_key for m in result.values()}) == 3


def test_move_is_matched_by_hash_regardless_of_position():
    prev = [
        _c(0, CONFIDENTIALITY_TEXT, title="Confidentiality", clause_type="confidentiality"),
        _c(1, PAYMENT_TEXT, title="Payment", clause_type="payment"),
    ]
    # Swap order in the new version.
    new = [
        _c(0, PAYMENT_TEXT, title="Payment", clause_type="payment"),
        _c(1, CONFIDENTIALITY_TEXT, title="Confidentiality", clause_type="confidentiality"),
    ]
    result = match_clauses(prev, new)
    assert result[0].clause_key == prev[1].clause_key
    assert result[1].clause_key == prev[0].clause_key


def test_heading_rename_matches_on_body_text():
    prev = [_c(0, CONFIDENTIALITY_TEXT, title="Confidentiality", clause_type="confidentiality")]
    new = [_c(0, CONFIDENTIALITY_TEXT, title="Non-Disclosure", clause_type="confidentiality")]
    result = match_clauses(prev, new)
    assert result[0].clause_key == prev[0].clause_key
    assert result[0].method == "hash"


def test_deletion_leaves_clause_unmatched_and_consumed():
    prev = [
        _c(0, CONFIDENTIALITY_TEXT, title="Confidentiality", clause_type="confidentiality"),
        _c(1, PAYMENT_TEXT, title="Payment", clause_type="payment"),
    ]
    new = [_c(0, CONFIDENTIALITY_TEXT, title="Confidentiality", clause_type="confidentiality")]
    result = match_clauses(prev, new)
    assert result[0].clause_key == prev[0].clause_key
    assert len(result) == 1


def test_number_edit_renumbers_but_norm_hash_still_matches():
    prev = [
        _c(0, "9.1 Term. This Agreement commences on the Effective Date.", title="Term"),
        _c(
            1,
            "9.2 Termination. Either party may terminate on 30 days notice.",
            title="Termination",
        ),
    ]
    # Section inserted above both, renumbering 9.1->10.1 and 9.2->10.2, and
    # the leading label changes correspondingly -- raw text_sha256 would
    # miss this, norm-hash must catch it since the label is stripped.
    new = [
        _c(0, "9.1 New Section. Something entirely new.", title="New Section"),
        _c(1, "10.1 Term. This Agreement commences on the Effective Date.", title="Term"),
        _c(
            2,
            "10.2 Termination. Either party may terminate on 30 days notice.",
            title="Termination",
        ),
    ]
    result = match_clauses(prev, new)
    assert result[1].clause_key == prev[0].clause_key
    assert result[1].method == "norm_hash"
    assert result[2].clause_key == prev[1].clause_key
    assert result[2].method == "norm_hash"
    assert result[0].method == "new"


def test_relative_label_child_match_after_parent_renumber():
    prev_parent = _c(
        0,
        "Confidentiality parent section body.",
        title="Confidentiality",
        clause_type="confidentiality",
    )
    prev_children = [
        _c(
            1,
            "The receiving party shall protect confidential information using reasonable care.",
            level=2,
            parent_ordinal=0,
            section_number="11.1",
            title="Standard of Care",
        ),
        _c(
            2,
            "This section survives termination of the agreement for five years.",
            level=2,
            parent_ordinal=0,
            section_number="11.2",
            title="Survival",
        ),
    ]
    prev = [prev_parent, *prev_children]

    # Parent renumbered 11 -> 12 and both children's wording changed enough
    # that fuzzy alone would be ambiguous/weak, but the relative label
    # ("1", "2") is unchanged and unique on both sides.
    new_parent = _c(
        0,
        "Confidentiality parent section body, reworded.",
        title="Confidentiality",
        clause_type="confidentiality",
    )
    new_children = [
        _c(
            1,
            "Completely reworded obligation about care and protection measures now required.",
            level=2,
            parent_ordinal=0,
            section_number="12.1",
            title="Standard of Care",
        ),
        _c(
            2,
            "Completely reworded survival clause lasting a totally different period now.",
            level=2,
            parent_ordinal=0,
            section_number="12.2",
            title="Survival",
        ),
    ]
    new = [new_parent, *new_children]

    result = match_clauses(prev, new)
    assert result[0].clause_key == prev_parent.clause_key
    assert result[1].clause_key == prev_children[0].clause_key
    assert result[1].method == "title"
    assert result[2].clause_key == prev_children[1].clause_key
    assert result[2].method == "title"


def test_within_parent_counter_edit_matches_via_local_pass():
    prev_parent = _c(0, PAYMENT_TEXT, title="Payment", clause_type="payment")
    # A liability-cap counter-edit (the plan's own measured example: "a cap
    # rewrite scores 78" on token_set_ratio) that scores well below the 85
    # fuzzy threshold but should be caught by the 60/10 local pass.
    prev_child_text = (
        "The aggregate liability of either party under this Agreement for any "
        "claim shall not exceed the total fees actually paid during the "
        "preceding twelve calendar months of this engagement."
    )
    prev_child = _c(1, prev_child_text, level=2, parent_ordinal=0, title="Liability Cap")
    other_prev_child = _c(
        2,
        DISPUTES_TEXT,
        level=2,
        parent_ordinal=0,
        title="Disputes",
    )
    prev = [prev_parent, prev_child, other_prev_child]

    new_parent = _c(0, PAYMENT_TEXT, title="Payment", clause_type="payment")
    new_child_text = (
        "The aggregate liability of either party under this Agreement for any "
        "claim shall not exceed one hundred thousand dollars regardless of the "
        "number or nature of claims brought."
    )
    new_child = _c(1, new_child_text, level=2, parent_ordinal=0, title="Liability Cap")
    other_new_child = _c(
        2,
        DISPUTES_TEXT,
        level=2,
        parent_ordinal=0,
        title="Disputes",
    )
    new = [new_parent, new_child, other_new_child]

    # Confirm the premise: the local pass's scorer (token_set_ratio) lands
    # at about 75, well clear of both the 60 floor and the 85 fuzzy
    # threshold, so this exercises the 60/10 pass and not the 85 fuzzy pass
    # or an accident of the test data.
    score = fuzz.token_set_ratio(normalize_text(prev_child_text), normalize_text(new_child_text))
    assert 70 <= score < 80

    result = match_clauses(prev, new)
    assert result[0].clause_key == prev_parent.clause_key
    assert result[2].clause_key == other_prev_child.clause_key  # exact hash
    assert result[1].clause_key == prev_child.clause_key
    assert result[1].method == "local"
    assert 60 <= result[1].score < 85


NEAR_MISS_PREV_TEXT = (
    "The Processor shall notify the Controller of any data breach within "
    "seventy two hours of becoming aware of it."
)
NEAR_MISS_NEW_TEXT = (
    "The Controller may conduct an on-site audit of the Processor data "
    "protection practices once per calendar year."
)


def test_near_miss_siblings_stay_unmatched():
    # Two genuinely different clauses within the same template, close in
    # content (the measured 9.3/9.4 false-positive case: 50/5 would have
    # matched this, 60/10 must not). Confirm the local-pass scorer
    # (token_set_ratio -- see `_local_pass`'s docstring for why) actually
    # lands below 60 before asserting the behaviour, so this test is
    # checking the threshold and not something else.
    assert (
        50
        <= fuzz.token_set_ratio(
            normalize_text(NEAR_MISS_PREV_TEXT), normalize_text(NEAR_MISS_NEW_TEXT)
        )
        < 60
    )

    prev_parent = _c(0, "Data Processing parent section.", title="Data Processing")
    prev_children = [
        _c(1, NEAR_MISS_PREV_TEXT, level=2, parent_ordinal=0, title="Data Retrieval"),
    ]
    prev = [prev_parent, *prev_children]

    new_parent = _c(0, "Data Processing parent section.", title="Data Processing")
    new_children = [
        _c(1, NEAR_MISS_NEW_TEXT, level=2, parent_ordinal=0, title="Audit Rights"),
    ]
    new = [new_parent, *new_children]

    result = match_clauses(prev, new)
    # The parent matches (identical text); the lone child is genuinely a
    # different clause and must not be forced into a match.
    assert result[0].clause_key == prev_parent.clause_key
    assert result[1].method == "new"
    assert result[1].clause_key != prev_children[0].clause_key


def test_length_guard_blocks_true_pair_outside_ratio():
    short_text = (
        "Confidential Information means any non-public information disclosed by either party."
    )
    # Counterparty appended a large amount of text; min/max length ratio
    # falls below 0.25, so even though the fuzzy score is high this must
    # NOT be matched by the fuzzy/local passes (hash/norm-hash also miss
    # since the text differs).
    long_text = short_text + " " + ("Additional boilerplate sentence. " * 40)
    assert min(len(short_text), len(long_text)) / max(len(short_text), len(long_text)) < 0.25

    # Identical titles too: the length guard also applies to the exact-title
    # pass (`_unique_key_pass`), so a shared title must not override it.
    prev = [_c(0, short_text, title="Confidential Information", clause_type="confidentiality")]
    new = [_c(0, long_text, title="Confidential Information", clause_type="confidentiality")]
    result = match_clauses(prev, new)
    assert result[0].method == "new"
    assert result[0].clause_key != prev[0].clause_key


def test_split_annotation_on_unmatched_longer_fragment():
    combined = (
        "The Processor shall notify the Controller of any data breach within 72 hours "
        "and shall also provide a copy of all personal data processed on request."
    )
    prev = [_c(0, combined, title="Breach and Data Copy")]

    notify_part = "The Processor shall notify the Controller of any data breach within 72 hours."
    copy_part = "The Processor shall provide a copy of all personal data processed on request."
    new = [
        _c(0, notify_part, title="Breach Notification"),
        _c(1, copy_part, title="Data Copy"),
    ]
    result = match_clauses(prev, new)
    # copy_part's token set is fully contained in combined's, so it wins
    # the any-type fuzzy pass (token_set_ratio 100) and carries the key
    # forward; notify_part is left over and gets split_from_key via the
    # partial_ratio pass (partial_ratio ~99 against the longer `combined`).
    assert result[1].clause_key == prev[0].clause_key
    assert result[1].method == "any_fuzzy"
    assert result[0].method == "new"
    assert result[0].split_from_key == prev[0].clause_key


def test_merge_two_prev_into_one_new_leaves_one_unmatched():
    part_a = _c(
        0, "The receiving party shall keep information confidential.", title="Confidentiality A"
    )
    part_b = _c(
        1,
        "The receiving party shall not use information for other purposes.",
        title="Confidentiality B",
    )
    prev = [part_a, part_b]

    merged_text = (
        "The receiving party shall keep information confidential and shall not use "
        "information for other purposes."
    )
    new = [_c(0, merged_text, title="Confidentiality")]
    result = match_clauses(prev, new)
    assert len(result) == 1
    # part_b's text is a token_set_ratio-100 subset of the merged text
    # (part_a's is not, at ~86), so the merge resolves to part_b's key via
    # the any-type fuzzy pass; part_a is left behind, one-to-one.
    assert result[0].clause_key == part_b.clause_key
    assert result[0].method == "any_fuzzy"


def test_keys_unique_per_version_with_duplicated_boilerplate():
    boilerplate = "This Agreement is governed by the laws of the State of Delaware."
    prev = [
        _c(0, boilerplate, title="Governing Law"),
        _c(1, boilerplate, title="Governing Law Duplicate"),
    ]
    new = [
        _c(0, boilerplate, title="Governing Law"),
        _c(1, boilerplate, title="Governing Law Duplicate"),
    ]
    result = match_clauses(prev, new)
    keys = [m.clause_key for m in result.values()]
    assert len(keys) == len(set(keys))


def test_no_section_number_relative_label_pass_is_noop():
    care_text = (
        "The receiving party shall protect confidential information with "
        "reasonable care at all times."
    )
    prev_parent = _c(
        0, "Confidentiality parent.", title="Confidentiality", clause_type="confidentiality"
    )
    prev_child = _c(1, care_text, level=2, parent_ordinal=0, title="Standard of Care")
    prev = [prev_parent, prev_child]

    new_parent = _c(
        0, "Confidentiality parent.", title="Confidentiality", clause_type="confidentiality"
    )
    new_child = _c(1, care_text, level=2, parent_ordinal=0, title="Standard of Care")
    new = [new_parent, new_child]

    # No section_number on either side anywhere: the relative-label pass
    # must be a no-op, not an error, and the hash pass still matches.
    result = match_clauses(prev, new)
    assert result[1].clause_key == prev_child.clause_key
    assert result[1].method == "hash"


def test_local_pass_margin_blocks_ambiguous_pair_but_allows_clear_one():
    # p1 and p2 are both plausible matches for n1 (token_set_ratio ~83 and
    # ~82, a margin well below the required 10) so n1 must stay unmatched.
    # p3/n2 is a genuinely clear local-pass match (margin well over 10 above
    # every other candidate), so it must match.
    p1 = (
        "The aggregate liability of either party for any claim shall not exceed "
        "the total fees actually paid under this Agreement in the preceding "
        "twelve calendar months."
    )
    p2 = (
        "The aggregate liability of either party for any claim shall not exceed "
        "one hundred thousand dollars in the aggregate during the term of this "
        "Agreement."
    )
    n1 = (
        "The aggregate liability of either party for any claim shall not exceed "
        "two times the fees paid under this Agreement during the prior six "
        "month period."
    )
    p3 = (
        "The receiving party shall return or destroy all confidential "
        "information within thirty days of termination of this Agreement."
    )
    n2 = (
        "The receiving party shall delete or permanently erase all "
        "confidential information within ninety days following expiration of "
        "this Agreement and confirm the deletion in writing to the disclosing "
        "party."
    )

    score_p1_n1 = fuzz.token_set_ratio(normalize_text(p1), normalize_text(n1))
    score_p2_n1 = fuzz.token_set_ratio(normalize_text(p2), normalize_text(n1))
    assert 60 <= score_p1_n1 < 85
    assert 60 <= score_p2_n1 < 85
    assert abs(score_p1_n1 - score_p2_n1) < 10

    prev_parent = _c(0, "Parent.", title="Parent")
    pc1 = _c(1, p1, level=2, parent_ordinal=0, title="Liability A")
    pc2 = _c(2, p2, level=2, parent_ordinal=0, title="Liability B")
    pc3 = _c(3, p3, level=2, parent_ordinal=0, title="Confidentiality Return")
    prev = [prev_parent, pc1, pc2, pc3]

    new_parent = _c(0, "Parent.", title="Parent")
    nc1 = _c(1, n1, level=2, parent_ordinal=0, title="Liability Cap")
    nc2 = _c(2, n2, level=2, parent_ordinal=0, title="Confidentiality Return")
    new = [new_parent, nc1, nc2]

    result = match_clauses(prev, new)
    assert result[1].method == "new"  # ambiguous: stays unmatched
    assert result[2].method == "local"
    assert result[2].clause_key == pc3.clause_key


def test_relative_label_pass_does_not_override_hash_on_sub_clause_insertion():
    # Inserting a sub-clause shifts every later sibling's relative label.
    # Hash (and norm-hash) must win on the untouched siblings before the
    # relative-label pass gets a chance to pair a shifted label with the
    # wrong sibling.
    text_a = "The receiving party shall keep information confidential at all times."
    text_b = "The receiving party shall not use information for any other purpose."
    text_c = "This obligation survives termination of the Agreement for five years."

    prev_parent = _c(0, "Confidentiality.", title="Confidentiality")
    prev_a = _c(1, text_a, level=2, parent_ordinal=0, section_number="11.1", title="A")
    prev_b = _c(2, text_b, level=2, parent_ordinal=0, section_number="11.2", title="B")
    prev_c = _c(3, text_c, level=2, parent_ordinal=0, section_number="11.3", title="C")
    prev = [prev_parent, prev_a, prev_b, prev_c]

    # A brand-new sub-clause is inserted as 11.2, pushing B to 11.3 and C to
    # 11.4. A naive relative-label pass run before hash would pair
    # (prev B, label "2") with (new X, label "2") and (prev C, label "3")
    # with (new B, label "3") -- both wrong.
    text_x = "The parties shall jointly appoint an independent auditor each year."
    new_parent = _c(0, "Confidentiality.", title="Confidentiality")
    new_a = _c(1, text_a, level=2, parent_ordinal=0, section_number="11.1", title="A")
    new_x = _c(2, text_x, level=2, parent_ordinal=0, section_number="11.2", title="X")
    new_b = _c(3, text_b, level=2, parent_ordinal=0, section_number="11.3", title="B")
    new_c = _c(4, text_c, level=2, parent_ordinal=0, section_number="11.4", title="C")
    new = [new_parent, new_a, new_x, new_b, new_c]

    result = match_clauses(prev, new)
    assert result[1].clause_key == prev_a.clause_key
    assert result[1].method == "hash"
    assert result[3].clause_key == prev_b.clause_key
    assert result[3].method == "hash"
    assert result[4].clause_key == prev_c.clause_key
    assert result[4].method == "hash"
    assert result[2].method == "new"  # the genuinely new sub-clause


def test_orphan_child_matched_globally_after_moving_to_another_parent():
    prev_parent_a = _c(0, "Section A parent.", title="Section A")
    prev_parent_b = _c(1, "Section B parent.", title="Section B")
    moved_text = (
        "The parties shall maintain commercially reasonable insurance "
        "coverage throughout the term of this Agreement."
    )
    moved_child = _c(2, moved_text, level=2, parent_ordinal=0, title="Insurance")
    prev = [prev_parent_a, prev_parent_b, moved_child]

    new_parent_a = _c(0, "Section A parent.", title="Section A")
    new_parent_b = _c(1, "Section B parent.", title="Section B")
    # Same clause, verbatim, but now nested under parent B instead of A --
    # the within-parent passes never see it, so only the global orphan
    # pass (any type, >=92) can recover it.
    moved_child_new = _c(2, moved_text, level=2, parent_ordinal=1, title="Insurance")
    new = [new_parent_a, new_parent_b, moved_child_new]

    result = match_clauses(prev, new)
    assert result[0].clause_key == prev_parent_a.clause_key
    assert result[1].clause_key == prev_parent_b.clause_key
    assert result[2].clause_key == moved_child.clause_key
    assert result[2].method == "orphan"


def test_length_guard_boundary_in_fuzzy_pass():
    # `token_set_ratio` saturates at 100 when one text's tokens are a full
    # subset of the other's, however much was appended -- so the length
    # guard, not the score, is what must decide here. 0.25 is the measured
    # cutoff (the plan found 0.5 too strict: it dropped true pairs where
    # the counterparty appended text). Distinct titles so the exact-title
    # pass does not mask the guard.
    base = (
        "The Supplier shall maintain the agreed service levels as described in "
        "Exhibit A throughout the term of this Agreement and any renewal term."
    )
    filler = "Additional boilerplate recital text padding this clause out further. "
    inside = base + " " + filler * 4  # length ratio ~0.33: above 0.25, must match
    outside = base + " " + filler * 8  # length ratio ~0.20: below 0.25, must not

    ratio_inside = len(base) / len(inside)
    ratio_outside = len(base) / len(outside)
    assert 0.25 <= ratio_inside < 0.5
    assert ratio_outside < 0.25

    prev = [_c(0, base, title="Service Levels")]

    result_inside = match_clauses(prev, [_c(0, inside, title="SLA")])
    assert result_inside[0].clause_key == prev[0].clause_key
    assert result_inside[0].method == "any_fuzzy"

    result_outside = match_clauses(prev, [_c(0, outside, title="SLA")])
    assert result_outside[0].method == "new"
    assert result_outside[0].clause_key != prev[0].clause_key


def test_greedy_tie_break_prefers_higher_fuzz_ratio_over_ordinal_distance():
    # Punctuation-free split at a word boundary: both fragments are a
    # clean token_set_ratio-100 subset of the combined text, so the score
    # alone cannot decide. The plan's tie-break is "higher fuzz.ratio, then
    # smaller ordinal distance" -- the long fragment is the closer raw
    # match (fuzz.ratio), so it must keep the key even though the short
    # fragment sits at ordinal 0 (zero ordinal distance from prev's single
    # ordinal 0).
    combined = (
        "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo "
        "lima mike november oscar papa quebec romeo sierra tango"
    )
    words = combined.split()
    short_fragment = " ".join(words[:6])
    long_fragment = " ".join(words[6:])

    assert fuzz.token_set_ratio(normalize_text(short_fragment), normalize_text(combined)) == 100.0
    assert fuzz.token_set_ratio(normalize_text(long_fragment), normalize_text(combined)) == 100.0
    assert fuzz.ratio(normalize_text(long_fragment), normalize_text(combined)) > fuzz.ratio(
        normalize_text(short_fragment), normalize_text(combined)
    )

    prev = [_c(0, combined, title="Combined")]
    new = [
        _c(0, short_fragment, title="Short Fragment"),
        _c(1, long_fragment, title="Long Fragment"),
    ]

    result = match_clauses(prev, new)
    assert result[1].clause_key == prev[0].clause_key
    assert result[1].method == "any_fuzzy"
    assert result[0].method == "new"
    assert result[0].split_from_key == prev[0].clause_key
