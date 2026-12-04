"""Tests for the deterministic candidate-rule pre-filter (task 3.1 / N11)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from app.services.contract_analysis.rule_prefilter import filter_rules, has_signal


def _position(label: str = "Preferred", summary: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(), kind="preferred", rung=None, label=label, summary=summary
    )


def _parameter(unit: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(key="k", unit=unit)


def _red_line(condition_type: str = "semantic") -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), key="rl", condition_type=condition_type)


def _rule(
    rule_key: str,
    *,
    title: str | None = None,
    detection_guidance: str | None = None,
    positions: list | None = None,
    parameters: list | None = None,
    red_lines: list | None = None,
    required: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        rule_key=rule_key,
        title=title,
        detection_guidance=detection_guidance,
        positions=positions or [],
        parameters=parameters or [],
        red_lines=red_lines or [],
        required=required,
    )


def test_keyword_in_detection_guidance_offers_rule() -> None:
    rule = _rule("r1", detection_guidance="Look for an indemnification carve-out clause.")
    assert has_signal(rule, "Vendor shall provide an indemnification carve-out for IP claims.")


def test_no_keyword_match_has_no_signal() -> None:
    rule = _rule("r1", detection_guidance="Look for an indemnification carve-out clause.")
    assert not has_signal(rule, "The parties agree to keep this agreement confidential.")


def test_title_keyword_offers_rule() -> None:
    rule = _rule("r1", title="Governing law and venue")
    assert has_signal(rule, "Any dispute shall be resolved in the venue of Delaware.")


def test_position_label_keyword_offers_rule() -> None:
    rule = _rule("r1", positions=[_position(label="Mutual indemnification")])
    assert has_signal(rule, "Each party shall provide mutual indemnification to the other.")


def test_parameter_unit_plus_digit_offers_rule() -> None:
    rule = _rule("r1", parameters=[_parameter(unit="days")])
    assert has_signal(rule, "Notice must be given within 30 days of the event.")


def test_parameter_unit_without_digit_has_no_signal() -> None:
    rule = _rule("r1", parameters=[_parameter(unit="days")])
    assert not has_signal(rule, "Notice must be given within a reasonable number of days.")


def test_required_rule_always_offered_even_without_signal() -> None:
    rule = _rule("r1", required=True, detection_guidance="totally unrelated vocabulary here")
    result = filter_rules([rule], "The sky is blue today.")
    assert result.offered == [rule]
    assert result.skipped == []


def test_semantic_red_line_rule_always_offered_even_without_signal() -> None:
    rule = _rule("r1", red_lines=[_red_line(condition_type="semantic")])
    result = filter_rules([rule], "The sky is blue today.")
    assert result.offered == [rule]
    assert result.skipped == []


def test_structural_red_line_rule_not_exempted() -> None:
    """Only a *semantic* red line forces always-offer — phrase/regex ones
    are already fully handled deterministically by Layer 1, so a rule whose
    only red line is structural gets no special treatment here. A second,
    signaled rule is included so the "never offer none" fallback doesn't
    mask the behavior under test."""
    structural = _rule("r1", red_lines=[_red_line(condition_type="phrase")])
    signaled = _rule("r2", detection_guidance="liability cap")
    result = filter_rules([structural, signaled], "Liability cap applies here.")
    assert result.skipped == [structural]
    assert result.offered == [signaled]


def test_rule_with_signal_is_offered_rule_without_is_skipped() -> None:
    matching = _rule("matching", detection_guidance="liability cap exposure")
    unrelated = _rule("unrelated", detection_guidance="data residency requirements")
    clause_text = "Vendor's total liability cap shall not exceed fees paid."
    result = filter_rules([matching, unrelated], clause_text)
    assert result.offered == [matching]
    assert result.skipped == [unrelated]


def test_never_offers_none_when_no_rule_has_signal() -> None:
    rule_a = _rule("a", detection_guidance="totally unrelated vocabulary")
    rule_b = _rule("b", detection_guidance="also entirely unrelated wording")
    result = filter_rules([rule_a, rule_b], "The sky is blue today.")
    assert result.offered == [rule_a, rule_b]
    assert result.skipped == []


def test_empty_rules_list_returns_empty() -> None:
    result = filter_rules([], "any text")
    assert result.offered == []
    assert result.skipped == []


def test_order_preserved_within_each_list() -> None:
    a = _rule("a", detection_guidance="liability cap")
    b = _rule("b", detection_guidance="liability cap")
    c = _rule("c", detection_guidance="unrelated topic entirely")
    result = filter_rules([a, b, c], "Liability cap applies here.")
    assert result.offered == [a, b]
    assert result.skipped == [c]
