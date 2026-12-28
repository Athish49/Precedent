from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel


class FlagDTO(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    contract_id: uuid.UUID
    clause_id: uuid.UUID | None
    flag_type: str
    severity: str
    source: str
    char_start: int | None
    char_end: int | None
    detail: dict
    matched_rule_id: uuid.UUID | None
    created_at: datetime
    # Zone-evaluator fields (migration 012 / task 1.3; populated by task 4.3's
    # evaluate_finding via task 4.4's Layer 2 wiring). Optional/nullable so
    # existing callers constructing a FlagDTO without them keep working.
    rule_key: str | None = None
    zone: str | None = None
    position_id: uuid.UUID | None = None
    red_line_id: uuid.UUID | None = None
    parameter_values: dict | None = None
    # Task 2.2/4.1 added `non_negotiable` to `AnalysisFlag` and the `flag`
    # table, but it was never added here — task 4.4's gate-level check
    # reads it off `FlagDTO`, which (with `from_attributes=True`) picks it
    # straight off the ORM `Flag` row's column once it exists on this DTO.
    non_negotiable: bool = False
    # Task 1.6 / U10: the `flag` table has carried these columns since
    # migration 020/021 (task 4.1/4.5), but FlagDTO never exposed them.
    # Optional/defaulted for the same reason as `non_negotiable` above --
    # existing callers constructing a FlagDTO without them keep working.
    needs_review: bool = False
    needs_judgment: bool = False
    clause_key: uuid.UUID | None = None
    clause_type: str | None = None
    analysis_run_id: uuid.UUID | None = None
    playbook_version_id: uuid.UUID | None = None


class RiskDTO(BaseModel):
    score: float
    max_clause_severity: str | None
    weights_version: str
    # New (task 4.5; risk_score.max_zone, migration 012): the worst zone
    # among all flags on the contract. Defaulted so existing callers that
    # construct a RiskDTO without it (tests outside this task's scope) keep
    # working.
    max_zone: str | None = None


class RuleAssessmentDTO(BaseModel):
    """One rule's outcome against one clause (task 2.7 / N8) — produced for
    every rule offered to Layer 2, including compliant rules that raised no
    flag. In-memory only: populated on a fresh ``analyze()`` response, not
    persisted, so it is absent from ``get_analysis()``'s replay of stored
    flags."""

    model_config = {"from_attributes": True}

    rule_key: str
    clause_id: uuid.UUID | None
    addressed: bool
    matched_kind: str | None
    rung: int | None = None
    params: dict | None = None
    zone: str | None = None
    needs_review: bool = False
    reasons: list[str] = []


class AnalysisResult(BaseModel):
    flags: list[FlagDTO]
    risk: RiskDTO | None
    # Task 2.7 / N8, N13: additive, optional fields — absent/None on every
    # existing caller that doesn't know about them (e.g. get_analysis()'s
    # replay of stored flags, which has no per-run assessments to return).
    assessments: list[RuleAssessmentDTO] | None = None
    needs_review: bool | None = None
    needs_review_reasons: list[str] | None = None
    assumptions: list[str] | None = None
