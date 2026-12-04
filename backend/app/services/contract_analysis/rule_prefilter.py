"""Deterministic candidate-rule pre-filter (task 3.1 / N11).

Task 3.0 measured every halcyon seed contract's Layer 2 prompt over the
60,000-character budget (90.6k-236.2k chars), with rule text averaging 76%
of prompt content — most of what gets sent to the model is rule
definitions, not clause text. This module decides, before any model call,
which rules in a clause's resolved family are worth offering to the model
at all for *that* clause: a cheap, deterministic relevance signal (no
embeddings, no model call), not a semantic one.

A rule is **always** offered regardless of signal when it is ``required``
(a missing required issue must still be caught) or carries a ``semantic``
red line (text the model alone can judge). Otherwise a rule is offered
only when some keyword or number/unit pattern drawn from the rule itself
actually appears in the clause text. If literally no rule in a clause's
family has a signal, every rule is still offered — an empty-signal family
usually means the signal vocabulary just missed, not that nothing in the
family is relevant; never offer none.

Note: ``ResolvedRule`` does not carry its originating ``clause_issue``'s
``detection_hints`` (that field lives on a separate ``ClauseIssueResponse``
the resolution engine does not join in) — this module's signal is built
only from fields actually present on ``ResolvedRule`` itself:
``detection_guidance``, ``title``, and each position's ``label``/``summary``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.schemas.playbook import ResolvedRule

# Words of 4+ letters only — short connector words ("the", "a", "of") carry
# no rule-specific signal and would match almost any clause.
_WORD_RE = re.compile(r"[a-zA-Z]{4,}")

_STOPWORDS = frozenset(
    {
        "this",
        "that",
        "shall",
        "will",
        "with",
        "from",
        "into",
        "such",
        "each",
        "both",
        "must",
        "under",
        "have",
        "been",
        "when",
        "where",
        "which",
        "other",
        "than",
        "upon",
        "clause",
        "section",
    }
)

_HAS_DIGIT_RE = re.compile(r"\d")


@dataclass(frozen=True)
class PrefilterResult:
    """Partition of one clause's resolved rule family."""

    offered: list[ResolvedRule]
    skipped: list[ResolvedRule]


def _keywords(text: str | None) -> set[str]:
    if not text:
        return set()
    return {w.lower() for w in _WORD_RE.findall(text) if w.lower() not in _STOPWORDS}


def _always_offer(rule: ResolvedRule) -> bool:
    """Required issues and rules with model-judged (semantic) red lines are
    never worth the risk of silently skipping — offer regardless of signal."""
    if rule.required:
        return True
    return any(getattr(rl, "condition_type", None) == "semantic" for rl in (rule.red_lines or []))


def _rule_signal_keywords(rule: ResolvedRule) -> set[str]:
    keywords = _keywords(rule.detection_guidance)
    keywords |= _keywords(rule.title)
    for position in rule.positions or []:
        keywords |= _keywords(getattr(position, "label", None))
        keywords |= _keywords(getattr(position, "summary", None))
    return keywords


def _has_parameter_signal(rule: ResolvedRule, clause_lower: str) -> bool:
    """A parameter whose unit (e.g. "days", "USD", "%") appears in the
    clause alongside any digit is a strong signal the clause states a value
    for that parameter, even when no keyword matches."""
    for param in rule.parameters or []:
        unit = getattr(param, "unit", None)
        if unit and unit.lower() in clause_lower and _HAS_DIGIT_RE.search(clause_lower):
            return True
    return False


def has_signal(rule: ResolvedRule, clause_text: str) -> bool:
    """True if *clause_text* contains any cheap relevance signal for *rule*."""
    clause_lower = clause_text.lower()
    if any(kw in clause_lower for kw in _rule_signal_keywords(rule)):
        return True
    return _has_parameter_signal(rule, clause_lower)


def filter_rules(rules: list[ResolvedRule], clause_text: str) -> PrefilterResult:
    """Partition *rules* (one clause's resolved family) into offered/skipped.

    Preserves the input order in both output lists. Never returns an empty
    ``offered`` when *rules* is non-empty: if no rule has a signal, every
    rule is offered and nothing is skipped.
    """
    if not rules:
        return PrefilterResult(offered=[], skipped=[])

    offered: list[ResolvedRule] = []
    skipped: list[ResolvedRule] = []
    for rule in rules:
        if _always_offer(rule) or has_signal(rule, clause_text):
            offered.append(rule)
        else:
            skipped.append(rule)

    if not offered:
        return PrefilterResult(offered=list(rules), skipped=[])
    return PrefilterResult(offered=offered, skipped=skipped)
