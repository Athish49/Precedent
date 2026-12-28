"""Unit tests for app/services/redline/templates.py (task 6.2 / N16 part 1)."""

from __future__ import annotations

import uuid

from app.services.redline import templates

RUNG0_SINGLE = (
    "This Agreement shall remain in effect for a period of 12 months from the "
    "Effective Date unless terminated earlier."
)
RUNG_N_SINGLE = (
    "This Agreement shall remain in effect for a period of 18 months from the "
    "Effective Date unless terminated earlier."
)

RUNG0_MULTI = (
    "This Agreement shall remain in effect for a period of 12 months from the "
    "Effective Date unless terminated earlier, and the parties acknowledge that "
    "this provision has been separately negotiated in good faith by both parties "
    "hereto. Either party may terminate this Agreement upon 30 days written "
    "notice to the other party, delivered in accordance with the notice "
    "provisions set forth elsewhere in this Agreement. This Agreement shall be "
    "governed by and construed in accordance with the laws of the State of "
    "Delaware, without regard to its conflict of laws principles."
)
RUNG_N_MULTI = (
    RUNG0_MULTI.replace("12 months", "18 months")
    .replace("30 days", "45 days")
    .replace("Delaware", "New York")
)

RUNG0_REWRITTEN = (
    "This Agreement shall remain in effect for a period of 12 months from the "
    "Effective Date unless terminated earlier. Either party may terminate this "
    "Agreement upon 30 days written notice to the other party."
)
RUNG_N_REWRITTEN = (
    "Notwithstanding the foregoing, this arrangement may be concluded by mutual "
    "written consent of both signatories at any point, subject to a wind-down "
    "period to be mutually agreed, and any outstanding obligations shall survive "
    "termination indefinitely unless otherwise discharged in writing by both "
    "parties acting reasonably and in good faith."
)


def setup_function(_fn):
    # Tests touch the module-level cache directly; keep each test isolated.
    templates.clear_template_cache()


def test_single_small_substitution_is_eligible():
    result = templates.template_substitutions(RUNG0_SINGLE, RUNG_N_SINGLE)

    assert result == [
        {
            "before": "a period of",
            "deleted": "12",
            "inserted": "18",
            "after": "months from the",
        }
    ]


def test_three_small_changes_under_threshold_is_eligible():
    result = templates.template_substitutions(RUNG0_MULTI, RUNG_N_MULTI)

    assert result is not None
    assert len(result) == 3
    assert result == [
        {
            "before": "a period of",
            "deleted": "12",
            "inserted": "18",
            "after": "months from the",
        },
        {
            "before": "this Agreement upon",
            "deleted": "30",
            "inserted": "45",
            "after": "days written notice",
        },
        {
            "before": "the State of",
            "deleted": "Delaware",
            "inserted": "New York",
            "after": ", without regard",
        },
    ]


def test_substantially_rewritten_rung_is_not_eligible():
    result = templates.template_substitutions(RUNG0_REWRITTEN, RUNG_N_REWRITTEN)

    assert result is None


def test_too_many_hunks_is_not_eligible_even_if_small():
    # Four separate single-word swaps spread across a long text: each hunk is
    # tiny (well under 15% of tokens on its own, and even summed), but there
    # are 4 of them -- over the max-hunk-count cut, which is checked
    # independently of the token-fraction cut.
    rung0 = (
        "Section one addresses alpha matters. Section two addresses bravo "
        "matters. Section three addresses charlie matters. Section four "
        "addresses delta matters. Section five addresses echo matters. "
        "Section six addresses foxtrot matters further below in this "
        "Agreement for completeness."
    )
    rung_n = (
        rung0.replace("alpha", "aaaaa")
        .replace("bravo", "bbbbb")
        .replace("charlie", "ccccc")
        .replace("delta", "ddddd")
    )

    result = templates.template_substitutions(rung0, rung_n)

    assert result is None


def test_determinism_same_inputs_give_identical_results():
    first = templates.template_substitutions(RUNG0_MULTI, RUNG_N_MULTI)
    second = templates.template_substitutions(RUNG0_MULTI, RUNG_N_MULTI)

    assert first == second


def test_cache_avoids_recomputation_for_same_key(monkeypatch):
    calls = []
    real = templates.template_substitutions

    def spy(rung0_text, rung_n_text):
        calls.append((rung0_text, rung_n_text))
        return real(rung0_text, rung_n_text)

    monkeypatch.setattr(templates, "template_substitutions", spy)

    playbook_version_id = uuid.uuid4()
    position_id = uuid.uuid4()

    first = templates.cached_template_substitutions(
        playbook_version_id, position_id, RUNG0_SINGLE, RUNG_N_SINGLE
    )
    # Second call passes different text for the same key -- if the cache is
    # actually working, this must still return the FIRST result (and must
    # not call the underlying compute function again), proving the cache
    # keys purely off (playbook_version_id, position_id).
    second = templates.cached_template_substitutions(
        playbook_version_id, position_id, RUNG0_REWRITTEN, RUNG_N_REWRITTEN
    )

    assert len(calls) == 1
    assert first == second


def test_cache_recomputes_for_a_different_key():
    playbook_version_id = uuid.uuid4()

    first = templates.cached_template_substitutions(
        playbook_version_id, uuid.uuid4(), RUNG0_SINGLE, RUNG_N_SINGLE
    )
    second = templates.cached_template_substitutions(
        playbook_version_id, uuid.uuid4(), RUNG0_MULTI, RUNG_N_MULTI
    )

    assert first != second


# ---------------------------------------------------------------------------
# apply_substitutions (task 6.4 / N16 part 2)
# ---------------------------------------------------------------------------


def test_apply_substitutions_single_hunk_transfers_onto_adapted_text():
    substitutions = templates.template_substitutions(RUNG0_SINGLE, RUNG_N_SINGLE)

    # The "final replacement" text may differ from RUNG0_SINGLE anywhere
    # outside the hunk's own context (e.g. already adapted to a specific
    # contract's own wording) -- the anchor must still resolve.
    adapted_base = RUNG0_SINGLE.replace("This Agreement", "This Vendor Agreement")

    new_text, errors = templates.apply_substitutions(adapted_base, substitutions)

    assert errors == []
    assert new_text == adapted_base.replace("12", "18")


def test_apply_substitutions_three_hunks_including_punctuation_context():
    # RUNG_N_MULTI's third hunk has `after=", without regard"` -- the
    # punctuation-leading context must not pick up a spurious space
    # before the comma when the find/replace strings are rebuilt.
    substitutions = templates.template_substitutions(RUNG0_MULTI, RUNG_N_MULTI)

    new_text, errors = templates.apply_substitutions(RUNG0_MULTI, substitutions)

    assert errors == []
    assert new_text == RUNG_N_MULTI


def test_apply_substitutions_missing_anchor_is_not_found():
    substitutions = templates.template_substitutions(RUNG0_SINGLE, RUNG_N_SINGLE)

    # The hunk's own context ("a period of ... months from the") never
    # appears in this text at all.
    base_text = "This Agreement has no term provision of any kind."

    new_text, errors = templates.apply_substitutions(base_text, substitutions)

    assert len(errors) == 1
    assert errors[0].reason == "not_found"
    assert new_text == base_text  # nothing applied


def test_apply_substitutions_duplicated_context_is_ambiguous():
    substitutions = templates.template_substitutions(RUNG0_SINGLE, RUNG_N_SINGLE)

    # The exact same sentence appears twice, so the hunk's anchor now
    # matches two spans -- rejected as ambiguous, not guessed at.
    base_text = RUNG0_SINGLE + " " + RUNG0_SINGLE

    new_text, errors = templates.apply_substitutions(base_text, substitutions)

    assert len(errors) == 1
    assert errors[0].reason == "ambiguous"
    assert new_text == base_text


# ---------------------------------------------------------------------------
# verbatim_eligible (task 6.4 / N16 part 2)
# ---------------------------------------------------------------------------


def test_verbatim_eligible_when_target_defines_no_terms():
    target_text = "The initial term of this Agreement is twelve (12) months."
    candidate_text = "The initial term is eighteen (18) months."

    assert templates.verbatim_eligible(target_text, candidate_text) is True


def test_verbatim_eligible_when_every_defined_term_survives():
    target_text = (
        '"Confidential Information" means any non-public information disclosed '
        "by either party. The receiving party shall use Confidential "
        "Information only for the purposes of this Agreement."
    )
    candidate_text = (
        "The receiving party shall protect Confidential Information with the "
        "same degree of care it uses for its own confidential information."
    )

    assert templates.verbatim_eligible(target_text, candidate_text) is True


def test_verbatim_not_eligible_when_a_defined_term_is_dropped():
    target_text = (
        '"Confidential Information" means any non-public information disclosed by either party.'
    )
    candidate_text = "The receiving party shall protect such proprietary data."

    assert templates.verbatim_eligible(target_text, candidate_text) is False
