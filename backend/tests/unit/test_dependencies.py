"""Tests for the dependency post-pass (task 6.3 / N9)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from app.services.contract_analysis.dependencies import evaluate_dependencies
from app.services.contract_analysis.models import AnalysisFlag, RuleAssessment


def _dep(
    related_rule_key: str,
    relation: str,
    trigger: dict | None = None,
    requirement: dict | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        related_rule_key=related_rule_key,
        relation=relation,
        trigger=trigger,
        requirement=requirement,
    )


def _rule(rule_key: str, dependencies: list | None = None) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), rule_key=rule_key, dependencies=dependencies or [])


def _assessment(
    rule_key: str,
    *,
    clause_id: uuid.UUID | None = None,
    addressed: bool = True,
    zone: str | None = None,
    params: dict | None = None,
) -> RuleAssessment:
    return RuleAssessment(
        rule_key=rule_key,
        clause_id=clause_id or uuid.uuid4(),
        addressed=addressed,
        matched_kind="preferred" if zone is None else "fallback",
        zone=zone,
        params=params,
    )


def test_requires_fires_when_related_rule_is_red() -> None:
    clause_id = uuid.uuid4()
    rule_a = _rule("a.cap", dependencies=[_dep("b.carveout", "requires")])
    rule_b = _rule("b.carveout")
    assessment_a = _assessment("a.cap", clause_id=clause_id, zone=None)  # conceded (compliant)
    assessment_b = _assessment("b.carveout", clause_id=clause_id, zone="red")

    new_flags = evaluate_dependencies(
        uuid.uuid4(),
        [rule_a, rule_b],
        [assessment_a, assessment_b],
        [],
        {clause_id: "limitation_of_liability"},
    )

    assert len(new_flags) == 1
    f = new_flags[0]
    assert f.flag_type == "dependency"
    assert f.zone == "yellow"
    assert f.detail["relation"] == "requires"
    assert f.detail["rule_key"] == "a.cap"
    assert f.detail["related_rule_key"] == "b.carveout"
    assert f.clause_type == "limitation_of_liability"


def test_requires_fires_when_related_rule_never_assessed() -> None:
    """ "B red or missing" -- missing means B has no assessment at all."""
    clause_id = uuid.uuid4()
    rule_a = _rule("a.cap", dependencies=[_dep("b.carveout", "requires")])
    rule_b = _rule("b.carveout")
    assessment_a = _assessment("a.cap", clause_id=clause_id, zone=None)

    new_flags = evaluate_dependencies(
        uuid.uuid4(), [rule_a, rule_b], [assessment_a], [], {clause_id: "x"}
    )

    assert len(new_flags) == 1
    assert "missing" in new_flags[0].detail["reason"]


def test_requires_does_not_fire_when_related_rule_is_compliant() -> None:
    clause_id = uuid.uuid4()
    rule_a = _rule("a.cap", dependencies=[_dep("b.carveout", "requires")])
    rule_b = _rule("b.carveout")
    assessment_a = _assessment("a.cap", clause_id=clause_id, zone=None)
    assessment_b = _assessment("b.carveout", clause_id=clause_id, zone="green")

    new_flags = evaluate_dependencies(
        uuid.uuid4(), [rule_a, rule_b], [assessment_a, assessment_b], [], {clause_id: "x"}
    )
    assert new_flags == []


def test_requires_does_not_fire_when_owning_rule_did_not_concede() -> None:
    """A itself is red -- "A conceded" is false, so no dependency check."""
    clause_id = uuid.uuid4()
    rule_a = _rule("a.cap", dependencies=[_dep("b.carveout", "requires")])
    rule_b = _rule("b.carveout")
    assessment_a = _assessment("a.cap", clause_id=clause_id, zone="red")
    assessment_b = _assessment("b.carveout", clause_id=clause_id, zone="red")

    new_flags = evaluate_dependencies(
        uuid.uuid4(), [rule_a, rule_b], [assessment_a, assessment_b], [], {clause_id: "x"}
    )
    assert new_flags == []


def test_conflicts_with_fires_when_both_concede() -> None:
    clause_id = uuid.uuid4()
    rule_a = _rule("a.exclusive", dependencies=[_dep("b.nonexclusive", "conflicts_with")])
    rule_b = _rule("b.nonexclusive")
    assessment_a = _assessment("a.exclusive", clause_id=clause_id, zone="yellow")
    assessment_b = _assessment("b.nonexclusive", clause_id=clause_id, zone="green")

    new_flags = evaluate_dependencies(
        uuid.uuid4(), [rule_a, rule_b], [assessment_a, assessment_b], [], {clause_id: "x"}
    )
    assert len(new_flags) == 1
    assert new_flags[0].detail["relation"] == "conflicts_with"


def test_conflicts_with_does_not_fire_when_only_one_concedes() -> None:
    clause_id = uuid.uuid4()
    rule_a = _rule("a.exclusive", dependencies=[_dep("b.nonexclusive", "conflicts_with")])
    rule_b = _rule("b.nonexclusive")
    assessment_a = _assessment("a.exclusive", clause_id=clause_id, zone="yellow")
    assessment_b = _assessment("b.nonexclusive", clause_id=clause_id, zone="red")

    new_flags = evaluate_dependencies(
        uuid.uuid4(), [rule_a, rule_b], [assessment_a, assessment_b], [], {clause_id: "x"}
    )
    assert new_flags == []


def test_trade_against_attaches_give_get_to_owning_flag_without_raising_one() -> None:
    clause_id = uuid.uuid4()
    rule_a = _rule(
        "a.price",
        dependencies=[_dep("b.term", "trade_against", requirement={"give_get_key": "give_get"})],
    )
    rule_b = _rule("b.term")
    assessment_a = _assessment("a.price", clause_id=clause_id, zone="yellow")
    assessment_b = _assessment(
        "b.term", clause_id=clause_id, zone="yellow", params={"give_get": "36 months"}
    )
    existing_flag = AnalysisFlag(
        contract_id=uuid.uuid4(),
        flag_type="deviation",
        severity="medium",
        source="llm",
        clause_type="pricing",
        clause_id=clause_id,
        rule_key="a.price",
        zone="yellow",
    )

    new_flags = evaluate_dependencies(
        uuid.uuid4(),
        [rule_a, rule_b],
        [assessment_a, assessment_b],
        [existing_flag],
        {clause_id: "pricing"},
    )

    assert new_flags == []  # trade_against never raises its own flag
    assert existing_flag.detail["trade_against"] == {
        "related_rule_key": "b.term",
        "give_get_key": "give_get",
        "value": "36 months",
    }


def test_dependency_pointing_outside_resolved_set_is_ignored() -> None:
    clause_id = uuid.uuid4()
    rule_a = _rule("a.cap", dependencies=[_dep("nonexistent.rule", "requires")])
    assessment_a = _assessment("a.cap", clause_id=clause_id, zone=None)

    new_flags = evaluate_dependencies(uuid.uuid4(), [rule_a], [assessment_a], [], {clause_id: "x"})
    assert new_flags == []


def test_custom_trigger_narrows_what_counts_as_conceded() -> None:
    """A trigger of zone_in=["green"] only (no yellow) means a yellow A
    does NOT concede, even though the default would have counted it."""
    clause_id = uuid.uuid4()
    rule_a = _rule(
        "a.cap", dependencies=[_dep("b.carveout", "requires", trigger={"zone_in": ["green"]})]
    )
    rule_b = _rule("b.carveout")
    assessment_a = _assessment("a.cap", clause_id=clause_id, zone="yellow")
    assessment_b = _assessment("b.carveout", clause_id=clause_id, zone="red")

    new_flags = evaluate_dependencies(
        uuid.uuid4(), [rule_a, rule_b], [assessment_a, assessment_b], [], {clause_id: "x"}
    )
    assert new_flags == []


def test_requires_met_when_requirement_only_checks_addressed() -> None:
    """A custom requirement with no zone_not_in, only addressed=True."""
    clause_id = uuid.uuid4()
    rule_a = _rule(
        "a.cap",
        dependencies=[_dep("b.carveout", "requires", requirement={"addressed": True})],
    )
    rule_b = _rule("b.carveout")
    assessment_a = _assessment("a.cap", clause_id=clause_id, zone=None)
    # B is addressed (even though red) -- this custom requirement is satisfied.
    assessment_b = _assessment("b.carveout", clause_id=clause_id, zone="red", addressed=True)

    new_flags = evaluate_dependencies(
        uuid.uuid4(), [rule_a, rule_b], [assessment_a, assessment_b], [], {clause_id: "x"}
    )
    assert new_flags == []
