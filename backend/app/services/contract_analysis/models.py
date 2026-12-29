"""In-memory data structures shared across S2 analysis layers (T-040–T-044).

AnalysisFlag mirrors the `flag` DB table columns; review_run_id is omitted and
set at persist time (T-044). Task 4.3/4.4 add the zone-evaluator fields
(``rule_key``, ``zone``, ``position_id``, ``red_line_id``, ``parameter_values``)
mirroring the new ``flag`` columns from migration 012 (task 1.3) — populated by
whichever layer actually ran a finding through ``evaluate_finding``: Layer 1
for structural (phrase/regex/parameter/missing) findings, Layer 2 for
LLM-extracted (position/parameter/semantic-red-line) findings.

ClauseRuleMatch pairs each clause with its resolved playbook rules (task 4.4):
every ``ResolvedRule`` sharing the clause's ``clause_type`` (its "family" —
e.g. ``limitation_of_liability`` usually carries several rule_keys, one per
negotiated issue), not just one. This replaces the single-rule pairing T-041
used before the resolution engine (task 4.2) could return more than one rule
per clause type.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.schemas.playbook import ResolvedRule


VALID_ZONES = ("green", "yellow", "red")

_ZONE_RANK = {zone: rank for rank, zone in enumerate(VALID_ZONES)}

# 1/2/3, not 0-based: callers look this up with `.get(severity, 0)`, and a
# 0-based "low" would then tie with an unrecognised/missing severity.
SEVERITY_RANK: dict[str, int] = {"low": 1, "medium": 2, "high": 3}


def normalize_zone(value: str | None, *, default: str = "red") -> str | None:
    """Normalize a zone value to one of VALID_ZONES, or None.

    The code, not the model, owns zones: this is the single point where any
    unrecognized zone string (an LLM hallucination, a typo, a future value
    like "amber") is coerced fail-closed to ``default`` rather than silently
    ranking as the lowest-severity zone, which would let the gate auto-apply
    a contract that was never actually assessed as green.

    ``None`` means "no zone was assigned" and passes through unchanged; it is
    a distinct case from an invalid zone string.
    """
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized in _ZONE_RANK:
        return normalized
    return default


def effective_clause_families(
    clause: object, descendant_families: Iterable[str] = ()
) -> frozenset[str]:
    """A clause's primary ``clause_type``, plus any secondary families on
    its own ``issue_keys``, plus any family named by *descendant_families*
    (task 5.1).

    Document Processing's ``clause_typing.type_clause`` types a compound
    heading (e.g. "Governing Law and Disputes") with one primary family on
    ``clause_type`` and records every other family the title also names on
    ``issue_keys`` -- the same JSONB column task 1.3 originally used for
    issue-level keys, now repurposed by Document Processing for this
    (``app/db/models/clause.py``'s comment on the column has the history).

    *descendant_families* is the caller's job to compute (not this
    function's -- it has no access to other clauses or ``parent_id``):
    every level>=2 descendant's own ``clause_type``/``issue_keys``, walked
    up to this clause when it is the level-1 ancestor
    (``service._descendant_families_by_top_clause``). This is safe to fold
    in here because a level-1 section's own ``char_end`` is *not*
    truncated by its children -- confirmed against real segmenter output
    (``document_processing.sections.segment`` on the ``msa_styled_docx``
    fixture): section 2 spans ``[804, 1118)`` and both of its ``(a)``/``(b)``
    children fall entirely inside that range, so the parent's ``.text``
    already contains every descendant's text verbatim. Matching a
    descendant's family against the parent's text is therefore exactly as
    sound as matching a compound heading's secondary (``issue_keys``)
    family against the same clause's own text.

    In practice, on real ingest output this is currently a no-op: a
    level>=2 draft is always built with ``title=None``/``heading_text=None``
    (``document_processing.sections.segment``'s child-node construction),
    so ``clause_typing.type_clause`` never finds a dictionary match for one
    and it always inherits its parent's exact ``clause_type`` with no
    ``issue_keys`` of its own. The mechanism is still correct and in place
    for the day Document Processing assigns children their own titles.

    Safe for everywhere a clause's text is matched against a family's
    rules or red lines (``rule_matcher.match_clauses_to_rules``,
    ``layer1_structural._check_red_lines``), not just the missing-clause
    presence check -- that check (``layer1_structural._check_missing``)
    doesn't even need *descendant_families*: it already unions this
    function's *no-descendant* result across every clause at every level
    the caller passes it, which covers the same ground more simply.

    ``getattr`` with a default, not direct attribute access: a bare
    ``SimpleNamespace`` test fixture predating this column still works,
    treated as having no secondary families.
    """
    return (
        frozenset({clause.clause_type})
        | frozenset(getattr(clause, "issue_keys", None) or ())
        | frozenset(descendant_families)
    )


def worse_zone(a: str | None, b: str | None) -> str | None:
    """Return whichever of two zones is worse (red > yellow > green).

    A ``None`` zone is treated as "no finding" and loses to any real zone;
    ``worse_zone(None, None)`` is ``None``. Both arguments are normalized
    internally (fail-closed to red on anything unrecognised) so a caller
    that passes a raw, un-normalized zone string can never raise a
    ``KeyError`` here.
    """
    a = normalize_zone(a)
    b = normalize_zone(b)
    if a is None:
        return b
    if b is None:
        return a
    return a if _ZONE_RANK[a] >= _ZONE_RANK[b] else b


@dataclass
class AnalysisFlag:
    contract_id: uuid.UUID
    # missing | prohibited | non_standard | high_risk | vague | inconsistent | deviation
    flag_type: str
    severity: str           # low | medium | high
    source: str             # deterministic | llm
    clause_type: str
    clause_id: uuid.UUID | None = None
    char_start: int | None = None
    char_end: int | None = None
    detail: dict = field(default_factory=dict)
    matched_rule_id: uuid.UUID | None = None
    # Zone-evaluator fields (task 4.3 evaluate_finding / task 4.4 wiring).
    # None when the flag predates the evaluator (or the evaluator found no
    # position/red_line to cite, e.g. a "default_zone" deviation).
    rule_key: str | None = None
    zone: str | None = None
    position_id: uuid.UUID | None = None
    red_line_id: uuid.UUID | None = None
    parameter_values: dict | None = None
    # Rule-level overrides from the evaluator (task 2.2): why this flag is
    # what it is, independent of which ladder step decided the base zone.
    non_negotiable: bool = False
    needs_judgment: bool = False
    reason: str | None = None


@dataclass
class RuleAssessment:
    """One rule's outcome against one clause, produced for *every* rule
    offered to Layer 2 -- not just the ones that produced a flag (task 2.7 /
    N8, N13).

    Compliant rules leave no ``AnalysisFlag`` row (a "no finding" result is
    not persisted — see ``layer2_content._extraction_to_flag``), so without
    this there is no record that a rule was even checked. This additive,
    in-memory-only list is what the dependency post-pass (task 6.3, blocked)
    and rung analytics will eventually read; task 2.7 itself does not
    persist it anywhere.
    """

    rule_key: str
    clause_id: uuid.UUID | None
    addressed: bool
    # "preferred" | "acceptable_variant" | "fallback" | "red_line" | "none"
    # (a step-5 default_zone deviation or a genuine "no finding") |
    # "not_assessed" (task 1.7: the model omitted this clause/rule even
    # after a re-ask).
    matched_kind: str | None
    rung: int | None = None
    params: dict | None = None
    zone: str | None = None
    needs_review: bool = False
    reasons: list[str] = field(default_factory=list)


@dataclass
class ClauseRuleMatch:
    """Pairs a clause with every resolved rule in its clause-type family.

    Ungoverned clauses (``rules == []``) are retained so Layer 2 can flag
    language the playbook does not cover on counterparty-paper contracts.
    """

    clause: Any
    rules: list[ResolvedRule] = field(default_factory=list)
