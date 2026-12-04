"""Field-first parameter evaluation (S2 task 5.2 / N7).

Binds a playbook ``RuleParameter`` to the contract's Document-Processing
"value in force" for the same ``field_key`` (``field_repo.values_in_force``:
``user`` over ``extract`` over ``derived``), so a high-confidence extracted
field can decide a parameter's value deterministically instead of asking
the model to re-extract something already on file.

Pure, side-effect-free, no DB/LLM I/O: the caller (``service.py``) loads the
contract's fields once via ``field_repo.values_in_force`` and passes the
resulting ``dict[field_key, ContractField]`` in here.

Design decisions (no formal cross-stream spec exists for this binding; this
module makes them explicit rather than hiding them):

- "Usable without asking the model" means: ``source == "user"`` (a human
  correction always wins, unconditionally), OR ``confidence == "high"``
  *and* the field's own evidence (``clause_id``, falling back to
  ``char_start``/``char_end``) genuinely falls inside the clause the rule
  is being evaluated against. A ``low``-confidence or missing field is
  never trusted to decide a parameter on its own -- the model is still
  asked in that case.
- Document Processing's field registry (``app/services/document_processing/
  fields.py``) already stores several duration fields pre-converted to an
  implicit unit (e.g. ``initial_term_months`` is already in months,
  ``renewal_notice_days`` already in days) -- ``_FIELD_IMPLICIT_UNIT`` names
  that unit per field_key so a bound value can be converted into whatever
  unit the ``RuleParameter`` actually declares, reusing
  ``parameter_values``'s own day-conversion table rather than inventing a
  second one.
- A parameter whose unit cannot be reconciled with the field's implicit
  unit is reported as unusable (``None``), which the evaluator already
  treats as a fail-safe-to-red absence -- never as a silent green.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.db.models.field import ContractField
from app.services.contract_analysis.parameter_values import _DAYS_PER_UNIT

# Fields whose stored numeric value is already expressed in a specific
# unit by Document Processing's own extraction prompt (fields.py's field
# descriptions), rather than being a raw number with an unstated unit.
_FIELD_IMPLICIT_UNIT: dict[str, str] = {
    "initial_term_months": "months",
    "renewal_term_months": "months",
    "renewal_notice_days": "days",
}

_MIN_CONFIDENCE_TO_TRUST = "high"


@dataclass(frozen=True)
class BoundValue:
    """A parameter value supplied by a contract field instead of the model.

    ``value`` is already converted to the unit the owning ``RuleParameter``
    declares (or the field's own value, unit-less, if no conversion was
    needed/possible). ``source``/``confidence`` are carried through from the
    ``ContractField`` row for provenance in a flag's ``detail``.
    """

    value: Any
    quote: str | None
    char_start: int | None
    char_end: int | None
    source: str
    confidence: str | None
    field_key: str


def _convert_days(value: float, from_unit: str, to_unit: str) -> float | None:
    from_days = _DAYS_PER_UNIT.get(from_unit)
    to_days = _DAYS_PER_UNIT.get(to_unit)
    if from_days is None or to_days is None:
        return None
    return value * from_days / to_days


def _evidence_within_clause(field: ContractField, clause: Any) -> bool:
    """True if *field*'s evidence genuinely belongs to *clause* -- the same
    ``clause_id``, or (fallback, when the field has no clause_id) its char
    offsets falling inside the clause's own ``[char_start, char_end)``."""
    clause_id = getattr(clause, "id", None)
    if field.clause_id is not None and clause_id is not None:
        return field.clause_id == clause_id
    if field.char_start is None or field.char_end is None:
        return False
    c_start = getattr(clause, "char_start", None)
    c_end = getattr(clause, "char_end", None)
    if c_start is None or c_end is None:
        return False
    return c_start <= field.char_start and field.char_end <= c_end


def usable_for_parameter(field: ContractField | None, clause: Any) -> bool:
    """True if *field* should be trusted to decide a parameter without
    asking the model (see module docstring for the exact rule)."""
    if field is None:
        return False
    if field.source == "user":
        return True
    if field.confidence != _MIN_CONFIDENCE_TO_TRUST:
        return False
    return _evidence_within_clause(field, clause)


def resolve_bound_value(field: ContractField, *, parameter_unit: str | None) -> BoundValue | None:
    """Convert *field*'s stored value into the unit a ``RuleParameter``
    declares. Returns ``None`` if the units can't be reconciled (fail-safe:
    the caller treats this exactly like "no field available")."""
    value = field.value
    implicit_unit = _FIELD_IMPLICIT_UNIT.get(field.field_key)
    if implicit_unit and parameter_unit and implicit_unit != parameter_unit:
        if not isinstance(value, (int, float)):
            return None
        converted = _convert_days(float(value), implicit_unit, parameter_unit)
        if converted is None:
            return None
        value = converted
    return BoundValue(
        value=value,
        quote=field.quote,
        char_start=field.char_start,
        char_end=field.char_end,
        source=field.source,
        confidence=field.confidence,
        field_key=field.field_key,
    )


def build_bindings(
    matches: list[Any], fields_in_force: dict[str, ContractField]
) -> dict[tuple[Any, str], dict[str, BoundValue]]:
    """Build ``{(clause_id, rule_key): {parameter_key: BoundValue}}`` for
    every (clause, rule, parameter) in *matches* whose rule parameter names
    a ``field_key`` with a usable, unit-reconcilable value in force.

    *matches* is ``rule_matcher``'s ``list[ClauseRuleMatch]`` (duck-typed
    here as ``clause``/``rules`` attributes, so this module has no import
    dependency on that one).
    """
    bindings: dict[tuple[Any, str], dict[str, BoundValue]] = {}
    for match in matches:
        clause = match.clause
        for rule in match.rules:
            rule_key = rule.rule_key or str(rule.id)
            per_rule: dict[str, BoundValue] = {}
            for parameter in rule.parameters:
                field_key = getattr(parameter, "field_key", None)
                if not field_key:
                    continue
                field = fields_in_force.get(field_key)
                if not usable_for_parameter(field, clause):
                    continue
                bound = resolve_bound_value(field, parameter_unit=parameter.unit)
                if bound is not None:
                    per_rule[parameter.key] = bound
            if per_rule:
                bindings[(clause.id, rule_key)] = per_rule
    return bindings
