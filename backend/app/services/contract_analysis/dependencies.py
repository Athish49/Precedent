"""Dependency post-pass over per-rule assessments (S2 task 6.3 / N9).

Its blocker was fixed by migration ``024_rule_dependency_machine_readable``:
``RuleDependency.trigger``/``.requirement`` are now machine-readable JSONB
(see that migration's docstring for the full shape convention). This
module is the actual evaluation -- a pure, deterministic function over a
contract's finished ``RuleAssessment`` list (task 2.7), no LLM, no DB I/O.

For each resolved rule A that carries at least one ``RuleDependency`` and
was itself assessed on some clause:

- ``relation="requires"``: if A "conceded" (its own ``trigger`` condition
  holds against its assessment -- see ``_is_conceded``) and the related
  rule B (named by ``related_rule_key``) is red, never addressed, or never
  assessed at all ("missing" in the plan's own wording), emit one yellow
  ``dependency`` flag naming both rule keys.
- ``relation="conflicts_with"``: if A conceded AND B *also* conceded (per
  B's own ``requirement`` condition), emit one yellow ``dependency`` flag
  naming both.
- ``relation="trade_against"``: if A conceded, attach B's traded value
  (``requirement["give_get_key"]``, read from B's ``RuleAssessment.params``)
  into A's own existing flag's ``detail["trade_against"]`` -- advisory
  only, this never raises a flag on its own, matching "attach B's give_get
  to A's flag" rather than "flag A and B together".

A dependency whose ``related_rule_key`` is not among this contract's
resolved rule keys is ignored, per the plan's own instruction -- it names
a rule this contract's playbook resolution never offered, so there is
nothing to compare against.

``trigger``/``requirement`` absent on a ``RuleDependency`` row fall back
to the defaults migration 024 documents (any addressed, non-red zone
counts as "conceded"; "requires" needs the related rule addressed and
not red; "conflicts_with" needs the related rule also addressed and
green/yellow) -- so a dependency authored before this task still gets a
sensible, conservative evaluation from its ``relation`` string alone.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.services.contract_analysis.models import AnalysisFlag, RuleAssessment

_DEFAULT_REQUIRES_REQUIREMENT = {"zone_not_in": ["red"], "addressed": True}
_DEFAULT_CONFLICTS_REQUIREMENT = {"zone_in": ["green", "yellow"]}


def _rule_key_of(rule: Any) -> str:
    return rule.rule_key or str(rule.id)


def _is_conceded(assessment: RuleAssessment, trigger: dict | list | None) -> bool:
    """Whether *assessment* counts as "conceded" for dependency purposes.

    Never-addressed (missing/not-assessed/not-offered) is never conceded,
    regardless of trigger -- there is nothing to have conceded. Otherwise,
    an explicit ``{"zone_in": [...]}`` trigger decides; absent trigger
    falls back to "addressed and not red" (migration 024's documented
    default).
    """
    if not assessment.addressed:
        return False
    if isinstance(trigger, dict) and "zone_in" in trigger:
        return assessment.zone in trigger["zone_in"]
    return assessment.zone != "red"


def _requires_violated(related: RuleAssessment | None, requirement: dict | list | None) -> bool:
    """True if the related rule fails a "requires" dependency: never
    assessed, not addressed (when the requirement demands it), or in a
    zone the requirement excludes."""
    req = requirement if isinstance(requirement, dict) else _DEFAULT_REQUIRES_REQUIREMENT
    if related is None:
        return True
    if req.get("addressed") and not related.addressed:
        return True
    zone_not_in = req.get("zone_not_in")
    if zone_not_in is not None and related.zone in zone_not_in:
        return True
    return False


def _conflicts_conceded(related: RuleAssessment | None, requirement: dict | list | None) -> bool:
    """True if the related rule also "conceded" for conflicts_with
    purposes (both sides conceding is the conflict)."""
    if related is None or not related.addressed:
        return False
    req = requirement if isinstance(requirement, dict) else _DEFAULT_CONFLICTS_REQUIREMENT
    zone_in = req.get("zone_in")
    if zone_in is not None:
        return related.zone in zone_in
    return related.zone != "red"


def _best_assessment(candidates: list[RuleAssessment]) -> RuleAssessment | None:
    """When a rule was assessed on several clauses, prefer the worst
    (most severe) outcome -- a dependency check should not be fooled by
    one compliant clause when another clause on the same rule is red."""
    if not candidates:
        return None
    rank = {"red": 2, "yellow": 1, "green": 0, None: 0}
    return max(candidates, key=lambda a: (rank.get(a.zone, 0), not a.addressed))


def evaluate_dependencies(
    contract_id: uuid.UUID,
    resolved_rules: list[Any],
    assessments: list[RuleAssessment],
    flags: list[AnalysisFlag],
    clause_type_by_id: dict[uuid.UUID | None, str],
) -> list[AnalysisFlag]:
    """Run the dependency post-pass. Returns new ``dependency`` flags
    (``requires``/``conflicts_with``); also mutates matching entries of
    *flags* in place to attach ``trade_against`` advisories. Never removes
    or re-zones an existing flag.

    *clause_type_by_id* maps a ``RuleAssessment.clause_id`` to the clause's
    ``clause_type`` (every assessed clause_id is already in the caller's
    own ``clauses`` list, the same source ``service.py`` already builds
    ``clause_key_by_id`` from for task 5.5) -- a new dependency flag names
    the clause it was raised on the same way every other flag does.
    """
    resolved_keys = {_rule_key_of(r) for r in resolved_rules}
    by_rule_key: dict[str, list[RuleAssessment]] = {}
    for a in assessments:
        by_rule_key.setdefault(a.rule_key, []).append(a)

    new_flags: list[AnalysisFlag] = []
    for rule in resolved_rules:
        rule_key = _rule_key_of(rule)
        own_dependencies = getattr(rule, "dependencies", None) or []
        if not own_dependencies:
            continue
        own_assessments = by_rule_key.get(rule_key, [])
        if not own_assessments:
            continue

        for dep in own_dependencies:
            related_key = dep.related_rule_key
            if related_key not in resolved_keys:
                continue  # plan's own instruction: ignore out-of-set dependencies

            trigger = getattr(dep, "trigger", None)
            requirement = getattr(dep, "requirement", None)
            related_candidates = by_rule_key.get(related_key, [])
            related = _best_assessment(related_candidates)

            for own in own_assessments:
                if not _is_conceded(own, trigger):
                    continue

                if dep.relation == "requires" and _requires_violated(related, requirement):
                    new_flags.append(
                        _dependency_flag(
                            contract_id,
                            clause_type_by_id,
                            own,
                            rule_key,
                            related_key,
                            "requires",
                            f"{rule_key} requires {related_key}, which is "
                            + ("missing" if related is None else f"in zone {related.zone!r}"),
                        )
                    )
                elif dep.relation == "conflicts_with" and _conflicts_conceded(related, requirement):
                    new_flags.append(
                        _dependency_flag(
                            contract_id,
                            clause_type_by_id,
                            own,
                            rule_key,
                            related_key,
                            "conflicts_with",
                            f"{rule_key} and {related_key} both conceded; "
                            "these positions conflict per the playbook",
                        )
                    )
                elif dep.relation == "trade_against" and related is not None:
                    _attach_trade_against(flags, own, rule_key, related, requirement)

    return new_flags


def _dependency_flag(
    contract_id: uuid.UUID,
    clause_type_by_id: dict[uuid.UUID | None, str],
    own: RuleAssessment,
    rule_key: str,
    related_key: str,
    relation: str,
    reason: str,
) -> AnalysisFlag:
    return AnalysisFlag(
        contract_id=contract_id,
        flag_type="dependency",
        severity="medium",
        source="deterministic",
        clause_type=clause_type_by_id.get(own.clause_id, ""),
        clause_id=own.clause_id,
        detail={
            "reason": reason,
            "relation": relation,
            "rule_key": rule_key,
            "related_rule_key": related_key,
        },
        rule_key=rule_key,
        zone="yellow",
    )


def _attach_trade_against(
    flags: list[AnalysisFlag],
    own: RuleAssessment,
    rule_key: str,
    related: RuleAssessment,
    requirement: dict | list | None,
) -> None:
    give_get_key = (
        requirement.get("give_get_key", "give_get") if isinstance(requirement, dict) else "give_get"
    )
    value = (related.params or {}).get(give_get_key)
    if value is None:
        return
    for flag in flags:
        if flag.rule_key == rule_key and flag.clause_id == own.clause_id:
            flag.detail["trade_against"] = {
                "related_rule_key": related.rule_key,
                "give_get_key": give_get_key,
                "value": value,
            }
