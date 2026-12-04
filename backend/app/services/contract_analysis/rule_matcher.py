"""S2 clause↔rule-family matcher (T-041; rewritten by task 4.4).

Groups each clause with *every* resolved rule that shares its ``clause_type``
— the clause's "family" of negotiated issues (``playbook_implementation.md``
task 4.4: "the model receives the resolved rules for that clause's family").
A clause family usually carries several rule_keys (e.g.
``limitation_of_liability`` → ``cap_amount``, ``cap_carve_outs``,
``consequential_damages_exclusion``, ``data_breach_super_cap``), unlike the
one-rule-per-clause-type shape the resolution engine used before task 4.2's
rewrite. ``routing.rules_by_clause_type`` deliberately keeps that lossy
one-rule shape for callers not yet rewritten (4.3's layer1, 4.6's redlines);
this module is layer2_content's rewritten caller.

Clauses whose type has no rule are retained with rules=[] so Layer 2 can
still inspect ungoverned language on counterparty-paper contracts.

Task 5.1: a clause also picks up rules for any secondary family recorded on
its ``issue_keys`` (a compound heading, e.g. "Governing Law and Disputes"),
and for any family a level>=2 descendant carries, not just its primary
``clause_type`` -- see ``models.effective_clause_families`` for why both
are safe (the clause's own text span contains everything, including every
descendant's text).
"""

from __future__ import annotations

from collections.abc import Mapping
from uuid import UUID

from app.schemas.playbook import ResolvedRule, ResolveResponse
from app.services.contract_analysis.models import ClauseRuleMatch, effective_clause_families

# Bumped whenever this module's matching logic changes in a way that could
# change `analyze()`'s output for the same clauses/rules (task 5.1: matching
# a clause's secondary/issue_keys families, not just its primary
# clause_type). Folded into `service._compute_input_hash` so a prior
# `analysis_run` computed under the old, narrower matching logic is never
# served back from cache after this change -- the clause/rule data on disk
# is unchanged, only the code interpreting it is, which the cache's
# per-clause/per-rule fingerprinting alone can't detect.
MATCHING_VERSION = "v2"


def match_clauses_to_rules(
    clauses: list,
    resolved: ResolveResponse,
    descendant_families_by_clause: Mapping[UUID, frozenset[str]] | None = None,
) -> list[ClauseRuleMatch]:
    """Pair each clause with every resolved rule in its effective family set.

    Args:
        clauses:  All Clause objects for the contract, in ordinal order.
        resolved: The full ``ResolveResponse`` from ``playbook.routing.resolve``.
        descendant_families_by_clause: Task 5.1 -- ``{clause.id: {family,
                  ...}}`` from ``service._descendant_families_by_top_clause``,
                  every level>=2 descendant's own family folded onto its
                  level-1 ancestor. Optional; omitted (or a clause missing
                  from it) behaves exactly as before this task.

    Returns:
        One ClauseRuleMatch per clause, in the same order as `clauses`. Each
        match's ``rules`` list is in ``resolved.rules``' deterministic
        (rule_key-sorted) order -- a single pass over ``resolved.rules``,
        kept rather than dropped when its ``clause_type`` is in the clause's
        effective family set (``clause_type``, ``issue_keys``, and any
        descendant family), so a rule can never appear twice even if
        (hypothetically) two of a clause's families both claimed it.
        Clauses with no matching rule get ``rules=[]``.
    """
    descendant_families_by_clause = descendant_families_by_clause or {}
    return [
        ClauseRuleMatch(
            clause=clause,
            rules=[
                r
                for r in resolved.rules
                if r.clause_type
                in effective_clause_families(
                    clause, descendant_families_by_clause.get(clause.id, frozenset())
                )
            ],
        )
        for clause in clauses
    ]


def issue_key_for_rule(rule: ResolvedRule) -> str:
    """Return the issue-only portion of a rule's identity.

    ``rule_key`` is ``{family}.{issue}`` by convention
    (``playbook_implementation.md`` section 3.1, e.g.
    ``limitation_of_liability.cap_amount``). This strips the family prefix
    to leave the bare issue. (Naming note: this is unrelated to
    ``clause.issue_keys``, migration 012's column -- that held issue keys
    like this function's return value under task 1.3's original design, but
    Document Processing now writes clause *family* keys there instead, for
    a compound heading's secondary families; see
    ``models.effective_clause_families``.) Falls back to the rule's id when
    ``rule_key`` is unset (should not happen for seeded content, but the
    column is nullable).
    """
    key = rule.rule_key or str(rule.id)
    return key.rsplit(".", 1)[-1] if "." in key else key
