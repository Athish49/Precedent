"""Unit tests for task 4.6's pure ladder helpers (``app.services.redline.ladder``).

``playbook_plan.md`` section 5.4: the preferred redline uses rung 0;
alternatives are the rule's fallback rungs, in order, filtered by
``conditions``; the model adapts defined terms but does not invent
positions; the counterparty comment draws on the matching objection's
``response``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.core.llm.schemas.redline import AlternativeProposal
from app.schemas.playbook import RuleObjectionResponse, RulePositionResponse
from app.services.redline import ladder

_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _position(
    kind: str = "fallback",
    rung: int | None = 1,
    label: str = "Fallback 1",
    language: str = "Fallback language.",
    zone: str = "green",
    conditions: dict | None = None,
    position_id: uuid.UUID | None = None,
    approver_role_id: uuid.UUID | None = None,
) -> RulePositionResponse:
    return RulePositionResponse(
        id=position_id or uuid.uuid4(),
        rule_id=uuid.uuid4(),
        kind=kind,
        rung=rung,
        label=label,
        language=language,
        summary=None,
        zone=zone,
        approver_role_id=approver_role_id,
        conditions=conditions,
        give_get=None,
        internal_note=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _objection(
    response: str = "We agree to move to the fallback.",
    recommended_position_id: uuid.UUID | None = None,
    objection_id: uuid.UUID | None = None,
) -> RuleObjectionResponse:
    return RuleObjectionResponse(
        id=objection_id or uuid.uuid4(),
        rule_id=uuid.uuid4(),
        objection="The counterparty objects to the cap.",
        their_rationale=None,
        response=response,
        talking_points=None,
        recommended_position_id=recommended_position_id,
        frequency=None,
        counterparty_profile=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _rule(
    positions: list, objections: list | None = None, negotiable: bool | None = True
) -> SimpleNamespace:
    return SimpleNamespace(positions=positions, objections=objections or [], negotiable=negotiable)


# ---------------------------------------------------------------------------
# position_label / rung_from_position
# ---------------------------------------------------------------------------


def test_position_label_rung_zero_is_preferred() -> None:
    assert ladder.position_label(0) == "preferred"


def test_position_label_rung_none_is_preferred() -> None:
    assert ladder.position_label(None) == "preferred"


def test_position_label_fallback_rung() -> None:
    assert ladder.position_label(1) == "fallback_1"
    assert ladder.position_label(2) == "fallback_2"


def test_rung_from_position_round_trip() -> None:
    for rung in (0, 1, 2, 7):
        assert ladder.rung_from_position(ladder.position_label(rung)) == rung


def test_rung_from_position_rejects_bare_fallback_literal() -> None:
    """The exact bug task 1.3's agent flagged: the bare literal "fallback"
    is not a valid redline position any more (migration 012 widened the
    check to 'preferred' or 'fallback_[0-9]+')."""
    with pytest.raises(ValueError):
        ladder.rung_from_position("fallback")


# ---------------------------------------------------------------------------
# select_offered_positions
# ---------------------------------------------------------------------------


def test_select_offered_positions_no_rule_returns_empty() -> None:
    selection = ladder.select_offered_positions(None, {})
    assert selection.preferred is None
    assert selection.offered == []
    assert selection.hold_reason is None


def test_select_offered_positions_returns_preferred() -> None:
    pref = _position(kind="preferred", rung=0, label="Preferred")
    rule = _rule([pref])
    selection = ladder.select_offered_positions(rule, {})
    assert selection.preferred is pref
    assert selection.offered == []


def test_select_offered_positions_orders_fallbacks_by_rung() -> None:
    f2 = _position(rung=2, label="Fallback 2")
    f1 = _position(rung=1, label="Fallback 1")
    rule = _rule([f2, f1])
    selection = ladder.select_offered_positions(rule, {})
    assert [p.rung for p in selection.offered] == [1, 2]


def test_select_offered_positions_filters_by_conditions() -> None:
    """A fallback whose conditions don't match the contract's context is dropped."""
    allowed = _position(rung=1, conditions={"deal_value_band": ["enterprise", "strategic"]})
    disallowed = _position(rung=2, conditions={"deal_value_band": ["strategic"]})
    rule = _rule([allowed, disallowed])

    selection = ladder.select_offered_positions(rule, {"deal_value_band": "enterprise"})

    assert [p.id for p in selection.offered] == [allowed.id]


def test_select_offered_positions_empty_conditions_always_match() -> None:
    f = _position(rung=1, conditions=None)
    rule = _rule([f])
    selection = ladder.select_offered_positions(rule, {})
    assert selection.offered == [f]


def test_select_offered_positions_ignores_acceptable_variant() -> None:
    variant = _position(kind="acceptable_variant", rung=None)
    rule = _rule([variant])
    selection = ladder.select_offered_positions(rule, {})
    assert selection.offered == []


# ---------------------------------------------------------------------------
# select_offered_positions — C1: non_negotiable / rule.negotiable holds
# ---------------------------------------------------------------------------


def test_select_offered_positions_rule_not_negotiable_holds() -> None:
    f1 = _position(rung=1)
    rule = _rule([f1], negotiable=False)

    selection = ladder.select_offered_positions(rule, {})

    assert selection.offered == []
    assert selection.hold_reason == "non_negotiable"


def test_select_offered_positions_flag_non_negotiable_holds_even_if_rule_is_negotiable() -> None:
    f1 = _position(rung=1)
    rule = _rule([f1], negotiable=True)

    selection = ladder.select_offered_positions(rule, {}, non_negotiable=True)

    assert selection.offered == []
    assert selection.hold_reason == "non_negotiable"


def test_select_offered_positions_non_negotiable_still_returns_preferred() -> None:
    pref = _position(kind="preferred", rung=0, label="Preferred")
    f1 = _position(rung=1)
    rule = _rule([pref, f1], negotiable=False)

    selection = ladder.select_offered_positions(rule, {})

    assert selection.preferred is pref
    assert selection.offered == []


# ---------------------------------------------------------------------------
# select_offered_positions — C1: a rule matched but nothing is offerable
# holds at rung 0, distinct from "no rule matched at all"
# ---------------------------------------------------------------------------


def test_select_offered_positions_all_rungs_filtered_by_conditions_holds() -> None:
    """Every fallback's conditions fail to match — the rule matched, but
    there is nothing left to offer, so this holds (unlike rule=None)."""
    disallowed = _position(rung=1, conditions={"deal_value_band": ["strategic"]})
    rule = _rule([disallowed])

    selection = ladder.select_offered_positions(rule, {"deal_value_band": "enterprise"})

    assert selection.offered == []
    assert selection.hold_reason == "no_offerable_rung"


def test_select_offered_positions_rule_with_no_fallbacks_at_all_holds() -> None:
    pref = _position(kind="preferred", rung=0)
    rule = _rule([pref])

    selection = ladder.select_offered_positions(rule, {})

    assert selection.hold_reason == "no_offerable_rung"


# ---------------------------------------------------------------------------
# select_offered_positions — C3: only rungs strictly better than the
# clause's own matched rung are offered
# ---------------------------------------------------------------------------


def test_select_offered_positions_matched_rung_two_offers_only_rung_one() -> None:
    f1 = _position(rung=1, position_id=uuid.uuid4())
    f2 = _position(rung=2, position_id=uuid.uuid4())
    f3 = _position(rung=3, position_id=uuid.uuid4())
    rule = _rule([f1, f2, f3])

    selection = ladder.select_offered_positions(rule, {}, matched_position_id=f2.id)

    assert [p.rung for p in selection.offered] == [1]
    assert selection.hold_reason is None


def test_select_offered_positions_matched_at_preferred_rung_holds() -> None:
    """A clause already at the preferred (rung 0) position has nothing
    better to offer (the C3 green-flag case)."""
    pref = _position(kind="preferred", rung=0, position_id=uuid.uuid4())
    f1 = _position(rung=1, position_id=uuid.uuid4())
    rule = _rule([pref, f1])

    selection = ladder.select_offered_positions(rule, {}, matched_position_id=pref.id)

    assert selection.offered == []
    assert selection.hold_reason == "no_offerable_rung"


def test_select_offered_positions_unresolvable_matched_position_id_does_not_cut() -> None:
    """An id that doesn't resolve to a position on this rule is treated as
    unknown, not as "cut everything" — fail-safe means not over-cutting."""
    f1 = _position(rung=1)
    rule = _rule([f1])

    selection = ladder.select_offered_positions(rule, {}, matched_position_id=uuid.uuid4())

    assert [p.rung for p in selection.offered] == [1]
    assert selection.hold_reason is None


def test_select_offered_positions_no_matched_position_id_offers_all() -> None:
    """Regression: with no matched_position_id, behaviour is unchanged from
    before C3 — every condition-matching fallback is offered."""
    f1 = _position(rung=1)
    f2 = _position(rung=2)
    rule = _rule([f1, f2])

    selection = ladder.select_offered_positions(rule, {})

    assert [p.rung for p in selection.offered] == [1, 2]


# ---------------------------------------------------------------------------
# select_offered_positions — task 6.1 / N11, D1: stance x zone policy
# ---------------------------------------------------------------------------


def test_select_offered_positions_firm_only_offers_green() -> None:
    """D1: firm stance offers only green-zone rungs."""
    green = _position(rung=1, zone="green", position_id=uuid.uuid4())
    yellow = _position(rung=2, zone="yellow", position_id=uuid.uuid4())
    rule = _rule([green, yellow])

    selection = ladder.select_offered_positions(rule, {}, stance_mode="firm")

    assert [p.id for p in selection.offered] == [green.id]


def test_select_offered_positions_balanced_offers_green_and_yellow() -> None:
    green = _position(rung=1, zone="green", position_id=uuid.uuid4())
    yellow = _position(rung=2, zone="yellow", position_id=uuid.uuid4())
    rule = _rule([green, yellow])

    selection = ladder.select_offered_positions(rule, {}, stance_mode="balanced")

    assert [p.id for p in selection.offered] == [green.id, yellow.id]


def test_select_offered_positions_light_offers_green_and_yellow() -> None:
    green = _position(rung=1, zone="green", position_id=uuid.uuid4())
    yellow = _position(rung=2, zone="yellow", position_id=uuid.uuid4())
    rule = _rule([green, yellow])

    selection = ladder.select_offered_positions(rule, {}, stance_mode="light")

    assert [p.id for p in selection.offered] == [green.id, yellow.id]


def test_select_offered_positions_red_never_offered_any_stance() -> None:
    """Red is never offerable, under any stance -- not even firm's own
    broadest-in-theory sibling."""
    red = _position(rung=1, zone="red", position_id=uuid.uuid4())
    for stance_mode in ("firm", "balanced", "light"):
        rule = _rule([red])
        selection = ladder.select_offered_positions(rule, {}, stance_mode=stance_mode)
        assert selection.offered == []
        assert selection.stance_hidden == []


def test_select_offered_positions_no_stance_mode_defaults_to_balanced_zones() -> None:
    """A caller that passes no stance_mode at all still never offers red
    (fail-safe default), but is otherwise unrestricted (green+yellow),
    matching every pre-task-6.1 test in this file."""
    green = _position(rung=1, zone="green", position_id=uuid.uuid4())
    yellow = _position(rung=2, zone="yellow", position_id=uuid.uuid4())
    red = _position(rung=3, zone="red", position_id=uuid.uuid4())
    rule = _rule([green, yellow, red])

    selection = ladder.select_offered_positions(rule, {})

    assert [p.id for p in selection.offered] == [green.id, yellow.id]


def test_select_offered_positions_firm_stance_hidden_yellow() -> None:
    """D1 + step 3: a yellow rung hidden under firm is recorded in
    stance_hidden, not silently dropped."""
    green = _position(rung=1, zone="green", position_id=uuid.uuid4())
    yellow = _position(rung=2, zone="yellow", position_id=uuid.uuid4())
    rule = _rule([green, yellow])

    selection = ladder.select_offered_positions(rule, {}, stance_mode="firm")

    assert [p.id for p in selection.stance_hidden] == [yellow.id]


def test_select_offered_positions_balanced_light_never_stance_hide() -> None:
    yellow = _position(rung=1, zone="yellow", position_id=uuid.uuid4())
    for stance_mode in ("balanced", "light"):
        rule = _rule([yellow])
        selection = ladder.select_offered_positions(rule, {}, stance_mode=stance_mode)
        assert selection.stance_hidden == []


def test_select_offered_positions_firm_yellow_only_rule_is_soft_empty() -> None:
    """Firm stance, a rule whose only fallback rung is yellow: offered is
    empty (hold_reason='no_offerable_rung', same value as every other
    emptiness), but the rung still exists -- stance_hidden records it."""
    pref = _position(kind="preferred", rung=0, zone="green", position_id=uuid.uuid4())
    yellow = _position(rung=1, zone="yellow", position_id=uuid.uuid4())
    rule = _rule([pref, yellow])

    selection = ladder.select_offered_positions(rule, {}, stance_mode="firm")

    assert selection.offered == []
    assert selection.hold_reason == "no_offerable_rung"
    assert [p.id for p in selection.stance_hidden] == [yellow.id]


def test_select_offered_positions_matched_rung_two_offers_only_rung_one_with_stance() -> None:
    """C3 (strictly better than the clause's own matched rung) still
    applies before/alongside the new zone cut."""
    f1 = _position(rung=1, zone="green", position_id=uuid.uuid4())
    f2 = _position(rung=2, zone="green", position_id=uuid.uuid4())
    f3 = _position(rung=3, zone="green", position_id=uuid.uuid4())
    rule = _rule([f1, f2, f3])

    selection = ladder.select_offered_positions(
        rule, {}, matched_position_id=f2.id, stance_mode="balanced"
    )

    assert [p.rung for p in selection.offered] == [1]


def test_select_offered_positions_firm_green_flag_rule_with_green_and_yellow() -> None:
    """The exact §R6 scenario: firm stance, flag at green zone, a rule with
    rungs at green/yellow -- only the green one is offered."""
    pref = _position(kind="preferred", rung=0, zone="green", position_id=uuid.uuid4())
    green_fallback = _position(rung=1, zone="green", position_id=uuid.uuid4())
    yellow_fallback = _position(rung=2, zone="yellow", position_id=uuid.uuid4())
    rule = _rule([pref, green_fallback, yellow_fallback])

    selection = ladder.select_offered_positions(rule, {}, stance_mode="firm")

    assert [p.id for p in selection.offered] == [green_fallback.id]
    assert yellow_fallback.id not in {p.id for p in selection.offered}


def test_select_offered_positions_non_negotiable_has_no_stance_hidden() -> None:
    """A non-negotiable rule's yellow rungs are not "stance_hidden" -- they
    were never candidates to begin with, same as withheld_rungs' own rule."""
    yellow = _position(rung=1, zone="yellow", position_id=uuid.uuid4())
    rule = _rule([yellow], negotiable=False)

    selection = ladder.select_offered_positions(rule, {}, stance_mode="firm")

    assert selection.stance_hidden == []
    assert selection.hold_reason == "non_negotiable"


# ---------------------------------------------------------------------------
# select_offered_positions — task 6.1 / N11, D4: light opens at the
# most-conceding offerable green rung
# ---------------------------------------------------------------------------


def test_select_offered_positions_light_opens_at_most_conceding_green_rung() -> None:
    pref = _position(kind="preferred", rung=0, zone="green", position_id=uuid.uuid4())
    rung1 = _position(rung=1, zone="green", position_id=uuid.uuid4())
    rung2 = _position(rung=2, zone="green", position_id=uuid.uuid4())
    rule = _rule([pref, rung1, rung2])

    selection = ladder.select_offered_positions(rule, {}, stance_mode="light")

    assert selection.opening is rung2
    # Not trimmed out of .offered -- see LadderSelection.opening's docstring.
    assert rung2.id in {p.id for p in selection.offered}


def test_select_offered_positions_light_falls_back_to_rung_zero_with_no_green() -> None:
    pref = _position(kind="preferred", rung=0, zone="green", position_id=uuid.uuid4())
    yellow = _position(rung=1, zone="yellow", position_id=uuid.uuid4())
    rule = _rule([pref, yellow])

    selection = ladder.select_offered_positions(rule, {}, stance_mode="light")

    assert selection.opening is pref


def test_select_offered_positions_balanced_and_firm_open_at_rung_zero() -> None:
    pref = _position(kind="preferred", rung=0, zone="green", position_id=uuid.uuid4())
    rung1 = _position(rung=1, zone="green", position_id=uuid.uuid4())
    for stance_mode in ("balanced", "firm"):
        rule = _rule([pref, rung1])
        selection = ladder.select_offered_positions(rule, {}, stance_mode=stance_mode)
        assert selection.opening is pref


# ---------------------------------------------------------------------------
# rung0_language (task 5.5): the redline / drafting fallback for a rule's
# preferred language, from positions only (the legacy flat column is gone).
# ---------------------------------------------------------------------------


def test_rung0_language_no_rule_returns_none() -> None:
    assert ladder.rung0_language(None) is None


def test_rung0_language_prefers_preferred_kind() -> None:
    rule = _rule(
        [
            _position(kind="fallback", rung=1, language="Fallback."),
            _position(kind="preferred", rung=0, language="Preferred."),
        ]
    )
    assert ladder.rung0_language(rule) == "Preferred."


def test_rung0_language_falls_back_to_any_rung_zero_position() -> None:
    """A rung-0 position that is not kind 'preferred' still supplies the
    language. This is the case where select_offered_positions returns no
    preferred position and the redline callers fall back to this helper."""
    rule = _rule(
        [
            _position(kind="fallback", rung=1, language="Fallback."),
            _position(kind="acceptable_variant", rung=0, language="Rung zero."),
        ]
    )
    selection = ladder.select_offered_positions(rule, None)
    assert selection.preferred is None
    assert ladder.rung0_language(rule) == "Rung zero."


def test_rung0_language_none_without_rung_zero_position() -> None:
    rule = _rule(
        [
            _position(kind="fallback", rung=1),
            _position(kind="acceptable_variant", rung=None),
        ]
    )
    assert ladder.rung0_language(rule) is None


# ---------------------------------------------------------------------------
# select_best_objection
# ---------------------------------------------------------------------------


def test_select_best_objection_no_rule_returns_none() -> None:
    assert ladder.select_best_objection(None, uuid.uuid4()) is None


def test_select_best_objection_no_current_position_returns_none() -> None:
    rule = _rule([_position(rung=1)], [_objection()])
    assert ladder.select_best_objection(rule, None) is None


def test_select_best_objection_matches_current_rung() -> None:
    """Task 5.5 / C4: matches the rung the redline is actually sitting on
    (``current_position_id``), not the lowest offered fallback."""
    fallback = _position(rung=1)
    objection = _objection(
        response="We'll move to the 18-month cap.", recommended_position_id=fallback.id
    )
    rule = _rule([fallback], [objection])

    best = ladder.select_best_objection(rule, fallback.id)

    assert best is objection


def test_select_best_objection_matches_preferred_rung_zero() -> None:
    """C4: "also makes the rung-0 objections usable" -- the old code only
    ever compared against offered *fallback* positions, so an objection
    recommending staying at the preferred rung could never match."""
    preferred = _position(kind="preferred", rung=0)
    objection = _objection(recommended_position_id=preferred.id)
    rule = _rule([preferred], [objection])

    best = ladder.select_best_objection(rule, preferred.id)

    assert best is objection


def test_select_best_objection_does_not_match_a_different_rung() -> None:
    """A redline sitting at rung 0 must not pick up an objection that
    recommends a different (fallback) rung -- the exact C4 bug: the
    comment would offer a concession the redline text doesn't make."""
    preferred = _position(kind="preferred", rung=0)
    fallback = _position(rung=1)
    objection_for_fallback = _objection(recommended_position_id=fallback.id)
    rule = _rule([preferred, fallback], [objection_for_fallback])

    assert ladder.select_best_objection(rule, preferred.id) is None


def test_select_best_objection_ties_broken_by_id() -> None:
    fallback = _position(rung=1)
    lower_id = _objection(recommended_position_id=fallback.id, objection_id=uuid.UUID(int=1))
    higher_id = _objection(recommended_position_id=fallback.id, objection_id=uuid.UUID(int=2))
    rule = _rule([fallback], [higher_id, lower_id])

    best = ladder.select_best_objection(rule, fallback.id)

    assert best is lower_id


def test_select_best_objection_returns_none_when_no_objection_matches_current_rung() -> None:
    fallback = _position(rung=1)
    unrelated_objection = _objection(recommended_position_id=uuid.uuid4())
    rule = _rule([fallback], [unrelated_objection])

    assert ladder.select_best_objection(rule, fallback.id) is None


# ---------------------------------------------------------------------------
# reconcile_alternatives
# ---------------------------------------------------------------------------


def test_reconcile_alternatives_freeform_stamps_sequential_rungs() -> None:
    raw = [
        AlternativeProposal(label="A", text="Text A"),
        AlternativeProposal(label="B", text="Text B"),
    ]
    reconciled = ladder.reconcile_alternatives(raw, [])
    assert [a.rung for a in reconciled] == [1, 2]
    assert all(a.position_id is None for a in reconciled)


def test_reconcile_alternatives_stamps_position_id_and_rung_in_order() -> None:
    f1 = _position(rung=1, label="Fallback 1")
    f2 = _position(rung=2, label="Fallback 2")
    raw = [
        AlternativeProposal(label="Model label 1", text="Model text 1"),
        AlternativeProposal(label="Model label 2", text="Model text 2"),
    ]

    reconciled = ladder.reconcile_alternatives(raw, [f1, f2])

    assert [a.position_id for a in reconciled] == [f1.id, f2.id]
    assert [a.rung for a in reconciled] == [1, 2]
    # Wording from the model survives.
    assert reconciled[0].text == "Model text 1"
    assert reconciled[1].text == "Model text 2"


def test_reconcile_alternatives_pads_missing_with_canonical_language() -> None:
    """The model under-produced (only one alternative for two fallback rungs):
    the missing rung falls back to the playbook's own language, never dropped."""
    f1 = _position(rung=1, label="Fallback 1", language="Canonical fallback 1 text.")
    f2 = _position(rung=2, label="Fallback 2", language="Canonical fallback 2 text.")
    raw = [AlternativeProposal(label="Model label 1", text="Model text 1")]

    reconciled = ladder.reconcile_alternatives(raw, [f1, f2])

    assert len(reconciled) == 2
    assert reconciled[1].text == "Canonical fallback 2 text."
    assert reconciled[1].position_id == f2.id


def test_reconcile_alternatives_drops_extras_beyond_offered_rungs() -> None:
    """The model over-produced: with real positions on offer, anything past
    the ladder would be an invented position, so it is dropped."""
    f1 = _position(rung=1)
    raw = [
        AlternativeProposal(label="A", text="Text A"),
        AlternativeProposal(label="B", text="Text B"),
        AlternativeProposal(label="C", text="Text C"),
    ]

    reconciled = ladder.reconcile_alternatives(raw, [f1])

    assert len(reconciled) == 1
    assert reconciled[0].position_id == f1.id


# ---------------------------------------------------------------------------
# reconcile_alternatives — C1: hold short-circuits to [] no matter what the
# model returned, and never falls into the free-form branch
# ---------------------------------------------------------------------------


def test_reconcile_alternatives_hold_returns_empty_even_with_raw_alternatives() -> None:
    raw = [AlternativeProposal(label="A", text="Text A")]
    reconciled = ladder.reconcile_alternatives(raw, [], hold=True)
    assert reconciled == []


def test_reconcile_alternatives_hold_returns_empty_even_with_fallback_positions() -> None:
    """Defensive: hold wins even if fallback_positions were (incorrectly)
    passed non-empty — the hold case should never reach here with any, but
    reconcile never reinterprets it as the ladder-bound branch either."""
    f1 = _position(rung=1)
    raw = [AlternativeProposal(label="A", text="Text A")]
    reconciled = ladder.reconcile_alternatives(raw, [f1], hold=True)
    assert reconciled == []


# ---------------------------------------------------------------------------
# reconcile_alternatives — task 5.7 / N8: rung metadata stamped onto each
# alternative, read off the canonical position row.
# ---------------------------------------------------------------------------


def test_reconcile_alternatives_stamps_rung_metadata() -> None:
    role_id = uuid.uuid4()
    f1 = _position(
        rung=1,
        label="Fallback 1",
        zone="yellow",
        approver_role_id=role_id,
    )
    f1.give_get = "We concede term length for an audit right."
    f1.summary = "18-month cap."
    f1.internal_note = "Escalate if counterparty pushes past this."
    raw = [AlternativeProposal(label="Model label", text="Model text")]

    reconciled = ladder.reconcile_alternatives(raw, [f1])

    assert reconciled[0].zone == "yellow"
    assert reconciled[0].approver_role_id == role_id
    assert reconciled[0].give_get == "We concede term length for an audit right."
    assert reconciled[0].summary == "18-month cap."
    assert reconciled[0].internal_note == "Escalate if counterparty pushes past this."


def test_reconcile_alternatives_freeform_has_no_rung_metadata() -> None:
    raw = [AlternativeProposal(label="A", text="Text A")]
    reconciled = ladder.reconcile_alternatives(raw, [])
    assert reconciled[0].zone is None
    assert reconciled[0].approver_role_id is None
    assert reconciled[0].give_get is None
    assert reconciled[0].summary is None
    assert reconciled[0].internal_note is None


# ---------------------------------------------------------------------------
# preferred_position
# ---------------------------------------------------------------------------


def test_preferred_position_no_rule_returns_none() -> None:
    assert ladder.preferred_position(None) is None


def test_preferred_position_prefers_preferred_kind() -> None:
    pref = _position(kind="preferred", rung=0)
    rule = _rule([_position(kind="fallback", rung=1), pref])
    assert ladder.preferred_position(rule) is pref


# ---------------------------------------------------------------------------
# deterministic_explanation (task 5.7 / N7)
# ---------------------------------------------------------------------------


def test_deterministic_explanation_combines_summary_and_first_sentence_of_rationale() -> None:
    pref = _position(kind="preferred", rung=0)
    pref.summary = "Mutual 12-month liability cap."
    rule = SimpleNamespace(
        positions=[pref], risk_rationale="Uncapped liability creates open-ended exposure. More."
    )

    explanation = ladder.deterministic_explanation(rule, pref)

    assert explanation == (
        "Mutual 12-month liability cap. Uncapped liability creates open-ended exposure."
    )


def test_deterministic_explanation_falls_back_to_rule_position_summary() -> None:
    rule = SimpleNamespace(positions=[], position_summary="Firm's standard position.")
    explanation = ladder.deterministic_explanation(rule, None)
    assert explanation == "Firm's standard position."


def test_deterministic_explanation_generic_fallback_when_nothing_available() -> None:
    rule = SimpleNamespace(positions=[])
    explanation = ladder.deterministic_explanation(rule, None)
    assert explanation == "This redline applies the firm's playbook position for this clause."


def test_deterministic_explanation_no_rule_no_position_still_returns_string() -> None:
    assert isinstance(ladder.deterministic_explanation(None, None), str)


def test_deterministic_explanation_two_calls_same_inputs_are_identical() -> None:
    """The exact determinism property this function exists for."""
    pref = _position(kind="preferred", rung=0)
    pref.summary = "Standard cap."
    rule = SimpleNamespace(positions=[pref], risk_rationale="Why it matters.")

    first = ladder.deterministic_explanation(rule, pref)
    second = ladder.deterministic_explanation(rule, pref)

    assert first == second


# ---------------------------------------------------------------------------
# withheld_rungs (task 5.7 / N9)
# ---------------------------------------------------------------------------


def test_withheld_rungs_no_rule_returns_empty() -> None:
    assert ladder.withheld_rungs(None, [], []) == []


def test_withheld_rungs_reports_fallback_with_missing_context_key() -> None:
    withheld_position = _position(
        rung=2, conditions={"deal_value_band": ["enterprise"]}, position_id=uuid.uuid4()
    )
    rule = _rule([withheld_position])

    result = ladder.withheld_rungs(rule, [(withheld_position, ["deal_value_band"])], offered=[])

    assert result == [{"rung": 2, "reason": "missing_context", "missing_keys": ["deal_value_band"]}]


def test_withheld_rungs_excludes_positions_already_offered() -> None:
    """A position offerable_positions flags with missing keys that *did*
    make it into the actually-offered ladder is not also reported as
    withheld -- it was offered, not withheld."""
    position = _position(rung=1, position_id=uuid.uuid4())
    rule = _rule([position])

    result = ladder.withheld_rungs(rule, [(position, ["deal_value_band"])], offered=[position])

    assert result == []


def test_withheld_rungs_excludes_positions_with_no_missing_keys() -> None:
    position = _position(rung=1, position_id=uuid.uuid4())
    rule = _rule([position])

    result = ladder.withheld_rungs(rule, [(position, [])], offered=[])

    assert result == []


def test_withheld_rungs_ignores_non_fallback_positions() -> None:
    preferred = _position(kind="preferred", rung=0, position_id=uuid.uuid4())
    variant = _position(kind="acceptable_variant", rung=None, position_id=uuid.uuid4())
    rule = _rule([preferred, variant])

    result = ladder.withheld_rungs(
        rule,
        [(preferred, ["x"]), (variant, ["x"])],
        offered=[],
    )

    assert result == []


def test_withheld_rungs_empty_when_non_negotiable() -> None:
    position = _position(rung=1, position_id=uuid.uuid4())
    rule = _rule([position])

    result = ladder.withheld_rungs(
        rule, [(position, ["deal_value_band"])], offered=[], non_negotiable=True
    )

    assert result == []


def test_withheld_rungs_empty_when_rule_not_negotiable() -> None:
    position = _position(rung=1, position_id=uuid.uuid4())
    rule = _rule([position], negotiable=False)

    result = ladder.withheld_rungs(rule, [(position, ["deal_value_band"])], offered=[])

    assert result == []


def test_withheld_rungs_excludes_rungs_at_or_beyond_matched_position() -> None:
    """The C3 cut: a rung the counterparty has already surpassed is never
    "withheld" -- it was never a candidate, missing context or not."""
    matched = _position(rung=2, position_id=uuid.uuid4())
    beyond = _position(rung=3, position_id=uuid.uuid4())
    better = _position(rung=1, position_id=uuid.uuid4())
    rule = _rule([matched, beyond, better])

    result = ladder.withheld_rungs(
        rule,
        [(beyond, ["x"]), (better, ["x"])],
        offered=[],
        matched_position_id=matched.id,
    )

    assert result == [{"rung": 1, "reason": "missing_context", "missing_keys": ["x"]}]


def test_withheld_rungs_sorted_by_rung() -> None:
    p2 = _position(rung=2, position_id=uuid.uuid4())
    p1 = _position(rung=1, position_id=uuid.uuid4())
    rule = _rule([p2, p1])

    result = ladder.withheld_rungs(rule, [(p2, ["x"]), (p1, ["x"])], offered=[])

    assert [r["rung"] for r in result] == [1, 2]


# ---------------------------------------------------------------------------
# withheld_rungs — task 6.1 / N11, step 3: reason="stance"
# ---------------------------------------------------------------------------


def test_withheld_rungs_reports_stance_hidden_rung() -> None:
    hidden = _position(rung=2, zone="yellow", position_id=uuid.uuid4())
    rule = _rule([hidden])

    result = ladder.withheld_rungs(rule, [], offered=[], stance_hidden=[hidden])

    assert result == [{"rung": 2, "reason": "stance", "missing_keys": []}]


def test_withheld_rungs_combines_missing_context_and_stance_reasons_sorted() -> None:
    missing_context_position = _position(
        rung=3, conditions={"deal_value_band": ["enterprise"]}, position_id=uuid.uuid4()
    )
    stance_hidden_position = _position(rung=1, zone="yellow", position_id=uuid.uuid4())
    rule = _rule([missing_context_position, stance_hidden_position])

    result = ladder.withheld_rungs(
        rule,
        [(missing_context_position, ["deal_value_band"])],
        offered=[],
        stance_hidden=[stance_hidden_position],
    )

    assert result == [
        {"rung": 1, "reason": "stance", "missing_keys": []},
        {"rung": 3, "reason": "missing_context", "missing_keys": ["deal_value_band"]},
    ]


def test_withheld_rungs_stance_hidden_defaults_to_none() -> None:
    position = _position(rung=1, position_id=uuid.uuid4())
    rule = _rule([position])

    assert ladder.withheld_rungs(rule, [(position, [])], offered=[]) == []
