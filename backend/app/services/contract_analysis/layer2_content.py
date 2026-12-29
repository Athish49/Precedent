"""S2 Layer 2 — LLM content analysis (T-042; rewritten by task 4.4).

One ``call_structured`` per contract where the prompt fits the configured
size budget (``settings.layer2_max_prompt_chars``); when it does not, clauses
are split into multiple batches run concurrently via ``call_structured`` on a
small bounded ``ThreadPoolExecutor`` (see ``_run_splits_concurrently``) rather
than submitted together through the Anthropic Message Batches API
(``gateway.call_batch``), whose 24h SLA is wrong for a live request.

For each clause, the model receives every resolved playbook rule sharing its
``clause_type`` (its "family" — ``rule_matcher.match_clauses_to_rules``) with
title, summary, positions (labels), parameters (extraction hints) and
semantic red-line tests, and returns one ``RuleExtractionOut`` per rule:
which position the clause text matches, extracted parameter values with a
verbatim quote, and a yes/no judgment with a quote for each semantic red
line. The model also still returns free-standing ``high_risk``/``vague``/
``inconsistent`` flags, unchanged in spirit from before task 4.4.

The model never assigns a zone. Each ``RuleExtractionOut`` is converted into
task 4.3's ``evaluator.ExtractedClause`` (``_build_extracted_clause``) and
handed to ``evaluate_finding`` to decide green/yellow/red, exactly like
``playbook_plan.md`` section 5.2 specifies — this module never computes a
zone itself. ``evaluator.py`` did not exist yet when this task started
(task 4.3 runs in parallel); it landed mid-task, so this integration is
against its real ``ExtractedClause``/``EvaluationResult`` shapes (see
``_build_extracted_clause`` and ``_extraction_to_flag``), not a guess.

The LLM still returns verbatim quotes, not positions; char offsets are
computed deterministically in code (``_locate_quote``), as before.
"""

from __future__ import annotations

import concurrent.futures
import logging
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.config import get_settings
from app.core.llm import gateway
from app.core.llm.errors import LLMError
from app.core.llm.schemas.analysis import (
    ClauseAnalysisItem,
    ContractAnalysisOut,
    ExtractedParameterOut,
    RuleExtractionOut,
    SemanticRedLineOut,
)
from app.schemas.playbook import RedLineResponse, ResolvedRule, RuleParameterResponse
from app.services.contract_analysis import field_binding, match_text, rule_prefilter
from app.services.contract_analysis import parameter_values as param_values
from app.services.contract_analysis.evaluator import (
    EvaluationResult,
    ExtractedClause,
    evaluate_finding,
)
from app.services.contract_analysis.models import AnalysisFlag, ClauseRuleMatch, RuleAssessment
from app.services.playbook.routing import matches as context_matches

logger = logging.getLogger(__name__)

# ``{(clause_id, rule_id): {red_line_id, ...}}`` — rule-scope red lines
# Layer 1 already matched (``layer1_structural.rule_scope_red_line_hits``).
Layer1RedLineHits = dict[tuple[uuid.UUID, uuid.UUID], set[uuid.UUID]]

# ``{(clause_id, rule_key): {parameter_key: BoundValue}}`` — task 5.2's
# field-first parameter bindings (``field_binding.build_bindings``).
FieldBindings = dict[tuple[uuid.UUID, str], dict[str, field_binding.BoundValue]]


@dataclass
class _QuoteStats:
    """Task 1.5: per-run bookkeeping for the structured quote-miss-rate log.

    A "miss" is a model-echoed quote that ``match_text.find_quote`` could not
    locate anywhere in the clause text (even via its fuzzy fallback) — not an
    error, but a signal worth tracking across a run since a high miss rate
    means offsets/needs_review markers are firing often.
    """

    attempted: int = 0
    missed: int = 0

# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

_PROMPTS_DIR = Path(__file__).parent.parent.parent / "core" / "llm" / "prompts"
_SYSTEM_OWN = (_PROMPTS_DIR / "analysis_own_paper.md").read_text()
_SYSTEM_COUNTERPARTY = (_PROMPTS_DIR / "analysis_counterparty.md").read_text()

# Registry task key — maps to "smart" tier (claude-sonnet-4-6). Shared by the
# single-call and batched paths, same as bootstrap.py's single task key.
_TASK = "clause_analysis"

# Bump whenever the prompt text, the response schema, or the deterministic
# pre/post-processing around the model call changes in a way that could
# change its output (task 4.3's input_hash; task 6.2's replay harness keys
# recordings on this same concept). Exported for both.
PROMPT_VERSION = "v1"

# Zone -> severity (scoring.py's own severity_base table: low=1, medium=3,
# high=9 — a red finding must always dominate many green/yellow ones).
_ZONE_SEVERITY: dict[str, str] = {"red": "high", "yellow": "medium", "green": "low"}

# Task 1.6 / P1-C: a free-standing flag (high_risk/vague/inconsistent) has no
# rule to derive a zone from, so it was previously persisted with zone=None —
# invisible to the gate's max_zone_for_flags. Severity is the only signal the
# model gives us for these, so it doubles as the zone source.
_VALID_SEVERITIES = frozenset({"low", "medium", "high"})
_SEVERITY_ZONE: dict[str, str] = {"high": "red", "medium": "yellow", "low": "green"}

# Task 1.6 / C3: these clause types are not real contractual language to
# assess — Document Processing now types them (clause.type_source), where it
# previously never produced them, so this exclusion is a real fix, not a
# no-op. Keep them out of every LLM unit and the inconsistency-candidate scan.
_EXCLUDED_CLAUSE_TYPES = frozenset({"preamble", "signature_block"})

# Task 1.7 / P1-D: bounded concurrency for the per-split call_structured
# calls that replaced the synchronous path's use of the (up-to-24h) Message
# Batches API. Not wired to ``Settings`` — task 1.7's owned files are this
# module and its test only; ``core/config.py`` belongs to a different task's
# scope (see conflict table). A follow-up can promote this to a setting.
_DEFAULT_SPLIT_CONCURRENCY = 3


def _normalize_severity(severity: str) -> str:
    """An unknown/missing severity fails safe to ``"high"`` (task 1.6)."""
    return severity if severity in _VALID_SEVERITIES else "high"


def _zone_from_severity(severity: str) -> str:
    """Zone for a free-standing flag, derived from its (normalized) severity."""
    return _SEVERITY_ZONE[_normalize_severity(severity)]


def _not_offered_assessment(rule: ResolvedRule, clause_id: uuid.UUID | None) -> RuleAssessment:
    """Task 3.1 / N11: a rule the deterministic pre-filter decided not to
    offer to the model for this clause. Distinct from ``"not_assessed"``
    (task 1.7: the model was asked and omitted it) — this rule was never
    asked at all, by design, so it must never be reported as "compliant"."""
    return RuleAssessment(
        rule_key=rule.rule_key or str(rule.id),
        clause_id=clause_id,
        addressed=False,
        matched_kind="not_offered",
        zone=None,
        needs_review=False,
        reasons=["skipped by deterministic rule pre-filter: no relevance signal in clause text"],
    )


def _apply_rule_prefilter(
    matches: list[ClauseRuleMatch],
) -> tuple[list[ClauseRuleMatch], list[RuleAssessment], int]:
    """Task 3.1 / N11: narrow each clause's offered rule family down to the
    ones with a cheap relevance signal (always keeping required/semantic-
    red-line rules), before any prompt is built. Skipped rules get a
    ``not_offered`` ``RuleAssessment`` and never a flag."""
    filtered: list[ClauseRuleMatch] = []
    assessments: list[RuleAssessment] = []
    skipped_count = 0
    for m in matches:
        if not m.rules:
            filtered.append(m)
            continue
        result = rule_prefilter.filter_rules(m.rules, m.clause.text)
        skipped_count += len(result.skipped)
        assessments.extend(_not_offered_assessment(r, m.clause.id) for r in result.skipped)
        filtered.append(ClauseRuleMatch(clause=m.clause, rules=result.offered))
    return filtered, assessments, skipped_count

# Regex pre-filter: extract capitalized defined-term candidates from clause text.
# Matches runs of title-cased words (2–5 words) or single all-caps words (≥ 3 chars).
_DEFINED_TERM_RE = re.compile(
    r"\b(?:[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,4}|[A-Z]{3,})\b"
)

# Common document words that match the pattern but are not defined terms.
_STOPWORDS = frozenset({
    "This", "The", "Each", "Any", "Such", "All", "No", "In", "On",
    "With", "By", "For", "And", "Or", "But", "If", "To", "Of", "At",
    "As", "An", "Be", "Is", "It", "Its", "From", "That", "These",
    "Those", "When", "Where", "Which", "Who", "Will", "Shall", "May",
    "Section", "Article", "Exhibit", "Schedule", "Appendix", "Agreement",
    "Party", "Parties", "Company", "Client", "Vendor", "Provider",
})


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def run_layer2(
    contract_id: uuid.UUID,
    paper_origin: str,
    matches: list[ClauseRuleMatch],
    context: dict[str, Any] | None = None,
    global_red_lines: list[RedLineResponse] | None = None,
    *,
    layer1_red_line_hits: Layer1RedLineHits | None = None,
    field_bindings: FieldBindings | None = None,
) -> tuple[list[AnalysisFlag], list[RuleAssessment]]:
    """Run LLM content analysis and return flags for the contract.

    Args:
        contract_id: UUID of the contract being analysed.
        paper_origin: "own" or "counterparty" — selects the prompt and flag set.
        matches: Output of ``rule_matcher.match_clauses_to_rules`` — one entry
            per clause, each carrying every resolved rule in its clause-type
            family (``[]`` for an ungoverned clause).
        context: The contract's context dimensions (``deal_value_band``,
            ``regimes``, ...), forwarded to the zone evaluator for
            ``context_overrides`` on parameters (``playbook_plan.md`` section
            3.6), and (bug 2a fix) to ``_rule_block`` so a fallback position
            whose own ``conditions`` don't match this contract's context is
            not even offered to the model. Defaults to ``{}``.
        global_red_lines: Playbook- and global-scope red lines whose
            ``condition_type`` is ``semantic`` (bug 2b fix) —
            ``app.db.repositories.playbook_repo.list_red_lines_for_playbook``/
            ``list_global_red_lines``, pre-filtered to ``condition_type ==
            "semantic"`` by the caller. The deterministic (phrase/regex) ones
            at the same scopes are already handled by
            ``layer1_structural.run_layer1``; this is the semantic slice,
            checked once per contract (not once per clause) since a
            playbook/global red line is a document-wide condition. Defaults
            to ``[]``.
        field_bindings: Task 5.2's field-first parameter values —
            ``field_binding.build_bindings(matches, fields_in_force)`` —
            keyed ``{(clause_id, rule_key): {parameter_key: BoundValue}}``.
            When a (clause, rule, parameter) triple has a binding, that
            parameter's value is taken from the contract field instead of
            whatever the model extracted, and the model's own value (if
            any) for the same key is only used to flag a mismatch for
            human review — never to override the bound value. Defaults to
            no bindings (every parameter is extracted by the model, as
            before this task).
        layer1_red_line_hits: The Layer 1 -> Layer 2 join —
            ``layer1_structural.rule_scope_red_line_hits(layer1_flags)``,
            i.e. ``{(clause_id, rule_id): {red_line_id, ...}}`` for every
            rule-scope phrase/regex red line Layer 1 already matched. For
            such a clause+rule pair those red lines are folded into the
            evaluator's ``matched_red_lines`` (so ``evaluate_finding`` step 1
            decides red on them) and no Layer 2 flag is emitted for the pair
            — Layer 1's own ``prohibited`` flag is the finding. Defaults to
            no hits.

    Returns:
        ``(flags, assessments)`` — AnalysisFlag instances (source="llm") for
        every issue found (both free-standing risk/vagueness flags and zone
        findings from matched rules), and a RuleAssessment (task 2.7 / N8)
        for *every* rule offered, including the compliant ones that produced
        no flag.
    """
    if not matches:
        return [], []

    # Task 1.6 / C3: preamble and signature-block text is not assessable
    # contractual language — never build an LLM unit for it, and never let
    # it feed the inconsistency-candidate scan (which also iterates matches).
    matches = [m for m in matches if m.clause.clause_type not in _EXCLUDED_CLAUSE_TYPES]
    if not matches:
        return [], []

    matches, prefilter_assessments, skipped_count = _apply_rule_prefilter(matches)
    if skipped_count:
        logger.info(
            "layer2 rule pre-filter skipped %d rule(s) across %d clause(s) for contract %s",
            skipped_count,
            len(matches),
            contract_id,
        )

    context = context or {}
    global_red_lines = global_red_lines or []
    hits = layer1_red_line_hits or {}
    bindings = field_bindings or {}
    stats = _QuoteStats()
    if paper_origin == "own":
        flags, assessments = _run_own(
            contract_id, matches, context, global_red_lines, hits, stats, bindings
        )
    else:
        flags, assessments = _run_counterparty(
            contract_id, matches, context, global_red_lines, hits, stats, bindings
        )
    assessments.extend(prefilter_assessments)

    if stats.attempted:
        logger.info(
            "layer2 quote-miss rate for contract %s: %d/%d (%.1f%%)",
            contract_id,
            stats.missed,
            stats.attempted,
            100 * stats.missed / stats.attempted,
        )
    return flags, assessments


# ---------------------------------------------------------------------------
# Own-paper / counterparty entry points
# ---------------------------------------------------------------------------


def _run_analysis(
    contract_id: uuid.UUID,
    matches: list[ClauseRuleMatch],
    context: dict[str, Any],
    global_red_lines: list[RedLineResponse],
    *,
    system_prompt: str,
    candidates: list[str] | None,
    paper_origin: str,
    layer1_red_line_hits: Layer1RedLineHits | None = None,
    stats: _QuoteStats | None = None,
    field_bindings: FieldBindings | None = None,
) -> tuple[list[AnalysisFlag], list[RuleAssessment]]:
    """Shared own-paper/counterparty analysis pipeline: call the LLM,
    reconcile completeness, convert to flags/assessments, and append
    not_assessed and global-red-line flags. ``_run_own`` and
    ``_run_counterparty`` are thin wrappers supplying the varying system
    prompt, inconsistency candidates and paper-origin label.
    """
    result, failed_matches = _call_llm(
        system_prompt, matches, candidates, context, global_red_lines
    )
    result, not_assessed_flags, not_assessed_assessments = _reconcile_completeness(
        contract_id,
        system_prompt,
        matches,
        result,
        failed_matches,
        candidates,
        context,
        global_red_lines,
    )
    flags, assessments = _to_flags(
        contract_id,
        matches,
        result,
        paper_origin,
        context,
        layer1_red_line_hits,
        stats,
        field_bindings,
    )
    flags.extend(not_assessed_flags)
    assessments.extend(not_assessed_assessments)
    flags.extend(_global_red_line_flags(contract_id, matches, result, global_red_lines, stats))
    return flags, assessments


def _run_own(
    contract_id: uuid.UUID,
    matches: list[ClauseRuleMatch],
    context: dict[str, Any],
    global_red_lines: list[RedLineResponse],
    layer1_red_line_hits: Layer1RedLineHits | None = None,
    stats: _QuoteStats | None = None,
    field_bindings: FieldBindings | None = None,
) -> tuple[list[AnalysisFlag], list[RuleAssessment]]:
    candidates = _find_inconsistency_candidates(matches)
    return _run_analysis(
        contract_id,
        matches,
        context,
        global_red_lines,
        system_prompt=_SYSTEM_OWN,
        candidates=candidates,
        paper_origin="own",
        layer1_red_line_hits=layer1_red_line_hits,
        stats=stats,
        field_bindings=field_bindings,
    )


def _run_counterparty(
    contract_id: uuid.UUID,
    matches: list[ClauseRuleMatch],
    context: dict[str, Any],
    global_red_lines: list[RedLineResponse],
    layer1_red_line_hits: Layer1RedLineHits | None = None,
    stats: _QuoteStats | None = None,
    field_bindings: FieldBindings | None = None,
) -> tuple[list[AnalysisFlag], list[RuleAssessment]]:
    return _run_analysis(
        contract_id,
        matches,
        context,
        global_red_lines,
        system_prompt=_SYSTEM_COUNTERPARTY,
        candidates=None,
        paper_origin="counterparty",
        layer1_red_line_hits=layer1_red_line_hits,
        stats=stats,
        field_bindings=field_bindings,
    )


# ---------------------------------------------------------------------------
# Prompt building
# ---------------------------------------------------------------------------


def _rule_block(rule: ResolvedRule, context: dict[str, Any] | None = None) -> str:
    """Render one resolved rule's title, summary, positions, parameters,
    semantic red-line tests and detection guidance for the prompt.

    Args:
        rule: The resolved rule to render.
        context: The contract's context dimensions (bug 2a fix). When given
            (non-empty), a ``fallback`` position whose own ``conditions`` is
            set and does not match *context* (``routing.matches``) is
            omitted entirely — that rung is not actually offered on this
            deal, so showing it to the model is an invitation to mismatch.
            When *context* is ``None``/empty, or a position has no
            ``conditions`` at all, rendering is unchanged from before this
            fix.
    """
    rule_key = rule.rule_key or str(rule.id)
    lines = [
        f"  Rule key: {rule_key}",
        f"  Issue: {rule.title or rule.clause_type}",
    ]
    if rule.position_summary:
        lines.append(f"  Summary: {rule.position_summary}")
    if rule.detection_guidance:
        lines.append(f"  Detection guidance: {rule.detection_guidance}")

    if rule.positions:
        lines.append("  Positions:")
        for p in rule.positions:
            conditions = getattr(p, "conditions", None)
            if (
                p.kind == "fallback"
                and conditions
                and context
                and not context_matches(conditions, context)
            ):
                # Context is known and this rung's own conditions don't match
                # it — not actually offered on this deal (bug 2a fix).
                continue
            rung_note = f" rung {p.rung}" if p.kind == "fallback" and p.rung is not None else ""
            desc = p.summary or (p.language[:160] if p.language else "")
            lines.append(f'    - [{p.kind}{rung_note}] "{p.label}": {desc}')

    if rule.parameters:
        lines.append("  Parameters:")
        for param in rule.parameters:
            unit = f" ({param.unit})" if param.unit else ""
            hint = param.extraction_hint or param.label
            allowed = getattr(param, "allowed_values", None)
            # Bug 1 fix: an enum/set_membership parameter's exact backend
            # token strings are unguessable from extraction_hint alone — spell
            # them out so the model echoes one of the real values instead of
            # a plausible-looking guess that zone_for_parameter can't resolve.
            allowed_note = (
                f" (use exactly one of: {', '.join(str(v) for v in allowed)})"
                if allowed
                else ""
            )
            lines.append(f"    - {param.key}{unit}: {hint}{allowed_note}")

    semantic_red_lines = [rl for rl in rule.red_lines if rl.condition_type == "semantic"]
    if semantic_red_lines:
        lines.append("  Semantic red lines:")
        for rl in semantic_red_lines:
            test = (rl.condition or {}).get("test") or rl.description
            lines.append(f"    - {rl.key}: {test}")

    return "\n".join(lines)


def _global_red_lines_block(global_red_lines: list[RedLineResponse]) -> str:
    """Render the contract-wide (playbook/global scope, ``semantic``) red-line
    checks for the prompt (bug 2b fix).

    Unlike a rule's own semantic red lines in ``_rule_block`` (checked per
    clause, against that rule's family only), these are not tied to any one
    clause — they're a document-wide condition (e.g. "governing law/venue
    falls outside the approved jurisdiction list") — so they are asked once
    per call, against every clause text that call's prompt included, using
    the same "key: test" rendering style ``_rule_block`` uses for a rule's
    own semantic red lines.
    """
    lines = [
        "---\nContract-wide red lines (playbook/global scope — read every "
        "clause above and decide, for the clauses as a whole, whether each "
        "is triggered anywhere in them; echo the exact key):"
    ]
    for rl in global_red_lines:
        test = (rl.condition or {}).get("test") or rl.description
        lines.append(f"    - {rl.key}: {test}")
    return "\n".join(lines)


def _distinct_rules(matches: list[ClauseRuleMatch]) -> list[ResolvedRule]:
    """Every rule referenced by at least one of *matches*, deduplicated by
    ``rule_key`` (first-seen order) — task 3.2's "define each rule once".

    *matches* already reflects task 3.1's pre-filter (``match.rules`` only
    ever holds rules the pre-filter actually offered for that clause), so
    collecting distinct rules from here automatically gates a rule's full
    text — including its semantic red-line tests — on having been offered
    to at least one clause in this batch; a rule the pre-filter skipped for
    every clause in the batch never appears in the Rules section at all.
    """
    seen: dict[str, ResolvedRule] = {}
    for match in matches:
        for rule in match.rules:
            key = rule.rule_key or str(rule.id)
            seen.setdefault(key, rule)
    return list(seen.values())


def _rules_block(rules: list[ResolvedRule], context: dict[str, Any] | None = None) -> str:
    """Render every distinct rule once, before any clause (task 3.2)."""
    parts = ["---\nRules (each defined once; clauses below reference these by rule key):"]
    parts.extend(_rule_block(rule, context) for rule in rules)
    return "\n".join(parts)


def _clause_block(match: ClauseRuleMatch, context: dict[str, Any] | None = None) -> str:
    c = match.clause
    parts = [f"---\nClause ID: {c.id}\nType: {c.clause_type}"]
    if match.rules:
        keys = ", ".join(rule.rule_key or str(rule.id) for rule in match.rules)
        parts.append(f"Governed by rule keys ({len(match.rules)}): {keys}")
    else:
        parts.append(
            "Playbook rules: (none — this clause is ungoverned. Still assess it "
            "for high_risk and vague; do not produce rule_extractions for it.)"
        )
    parts.append(f"Clause text:\n{c.text}\n")
    return "\n".join(parts)


def _build_user_message(
    matches: list[ClauseRuleMatch],
    candidates: list[str] | None,
    context: dict[str, Any] | None = None,
    global_red_lines: list[RedLineResponse] | None = None,
) -> str:
    parts: list[str] = ["Analyze the following contract clauses.\n"]

    rules = _distinct_rules(matches)
    if rules:
        parts.append(_rules_block(rules, context))

    parts.extend(_clause_block(m, context) for m in matches)

    if candidates:
        parts.append(
            "---\nInconsistency candidates (terms that may be used differently "
            "across clauses — confirm or dismiss each):\n"
            + "\n".join(f"- {t}" for t in candidates)
        )

    if global_red_lines:
        parts.append(_global_red_lines_block(global_red_lines))

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Batching (task 4.4 item 2): one call per contract where the prompt fits the
# configured size limit; otherwise split by clause into multiple batches and
# run them concurrently via ``call_structured`` on a bounded ThreadPoolExecutor
# (see ``_run_splits_concurrently``), not via the Anthropic Message Batches
# API (``gateway.call_batch``).
# ---------------------------------------------------------------------------


def _split_into_batches(
    matches: list[ClauseRuleMatch], max_chars: int
) -> list[list[ClauseRuleMatch]]:
    """Greedily group clauses so each batch's rendered blocks stay under
    *max_chars*. A single clause whose own block exceeds the budget still
    gets its own batch rather than being dropped.

    Task 3.2: since a batch's distinct rules are rendered once in a shared
    Rules section rather than once per clause, the size estimate must track
    that section too — a clause whose own block is tiny (now just a
    rule-key reference) can still be the one that tips a batch over budget
    by introducing new rules nothing else in the batch had yet.
    """
    batches: list[list[ClauseRuleMatch]] = []
    current: list[ClauseRuleMatch] = []
    current_rule_keys: dict[str, ResolvedRule] = {}
    current_len = 0
    current_rules_len = 0

    for m in matches:
        block_len = len(_clause_block(m))
        new_rules = {
            (rule.rule_key or str(rule.id)): rule
            for rule in m.rules
            if (rule.rule_key or str(rule.id)) not in current_rule_keys
        }
        added_rules_len = sum(len(_rule_block(rule)) + 1 for rule in new_rules.values())
        if current and current_len + block_len + current_rules_len + added_rules_len > max_chars:
            batches.append(current)
            current = []
            current_rule_keys = {}
            current_len = 0
            current_rules_len = 0
            new_rules = {rule.rule_key or str(rule.id): rule for rule in m.rules}
            added_rules_len = sum(len(_rule_block(rule)) + 1 for rule in new_rules.values())
        current.append(m)
        current_len += block_len
        current_rule_keys.update(new_rules)
        current_rules_len += added_rules_len

    if current:
        batches.append(current)
    return batches


def _merge_global_red_lines(
    results: list[ContractAnalysisOut],
) -> list[SemanticRedLineOut]:
    """OR the per-batch document-level judgments together by ``red_line_key``
    (bug 2b fix).

    Each batch only sees a subset of the contract's clauses, so a red line
    whose triggering text lands in batch 2 is correctly reported "not
    triggered" by batch 1 — that is not a contradiction, just a batch that
    saw no evidence. A ``triggered=True`` from any batch must therefore win
    outright over a ``triggered=False`` from another; it is never acceptable
    for a later, evidence-free batch to silently clear an earlier true
    positive.
    """
    by_key: dict[str, SemanticRedLineOut] = {}
    for result in results:
        for rl in result.global_red_lines:
            existing = by_key.get(rl.red_line_key)
            if existing is None or (rl.triggered and not existing.triggered):
                by_key[rl.red_line_key] = rl
    return list(by_key.values())


def _call_llm(
    system_prompt: str,
    matches: list[ClauseRuleMatch],
    candidates: list[str] | None,
    context: dict[str, Any] | None = None,
    global_red_lines: list[RedLineResponse] | None = None,
) -> tuple[ContractAnalysisOut, list[ClauseRuleMatch]]:
    """Run the content-analysis call for *matches*, splitting into multiple
    calls only when one call's prompt would exceed the configured size
    limit.

    Returns ``(result, failed_matches)``: *failed_matches* lists every clause
    whose split never produced a result after a retry (task 1.7 / P1-D) —
    the caller (``_reconcile_completeness``) turns these into ``not_assessed``
    flags rather than silently treating an unanalyzed clause as compliant.
    Raises ``LLMError`` only if every split fails.
    """
    max_chars = get_settings().layer2_max_prompt_chars
    batches = _split_into_batches(matches, max_chars)

    if len(batches) <= 1:
        user_content = _build_user_message(matches, candidates, context, global_red_lines)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
        result = gateway.call_structured(
            _TASK, messages, ContractAnalysisOut, cache_prefix=system_prompt
        )
        return result, []

    logger.debug(
        "layer2 content analysis split into %d batches (max_chars=%d)",
        len(batches),
        max_chars,
    )
    batch_outputs, failed_batches = _run_splits_concurrently(
        system_prompt, batches, candidates, context, global_red_lines
    )
    merged_items = [item for out in batch_outputs for item in out.items]
    failed_matches = [m for batch in failed_batches for m in batch]
    merged_result = ContractAnalysisOut(
        items=merged_items, global_red_lines=_merge_global_red_lines(batch_outputs)
    )
    return merged_result, failed_matches


def _run_one_split(
    system_prompt: str,
    batch: list[ClauseRuleMatch],
    candidates: list[str] | None,
    context: dict[str, Any] | None,
    global_red_lines: list[RedLineResponse] | None,
) -> ContractAnalysisOut:
    user_content = _build_user_message(batch, candidates, context, global_red_lines)
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]
    return gateway.call_structured(_TASK, messages, ContractAnalysisOut, cache_prefix=system_prompt)


def _run_splits_concurrently(
    system_prompt: str,
    batches: list[list[ClauseRuleMatch]],
    candidates: list[str] | None,
    context: dict[str, Any] | None,
    global_red_lines: list[RedLineResponse] | None,
    *,
    max_workers: int = _DEFAULT_SPLIT_CONCURRENCY,
) -> tuple[list[ContractAnalysisOut], list[list[ClauseRuleMatch]]]:
    """Run every split via ``call_structured`` on a small bounded thread pool
    (task 1.7 / P1-D), replacing the synchronous path's use of the Message
    Batches API (a 24h-SLA endpoint, wrong for a live request). Each split is
    retried once on failure; a split that still fails is reported in the
    second return value rather than discarding every other split's results —
    only when *every* split fails does this raise.
    """

    def _attempt(batch: list[ClauseRuleMatch]) -> ContractAnalysisOut | Exception:
        try:
            return _run_one_split(system_prompt, batch, candidates, context, global_red_lines)
        except Exception as first_exc:  # noqa: BLE001 - deliberately broad, see retry below
            logger.warning(
                "layer2 split of %d clause(s) failed, retrying once: %s",
                len(batch),
                first_exc,
            )
            try:
                return _run_one_split(system_prompt, batch, candidates, context, global_red_lines)
            except Exception as second_exc:  # noqa: BLE001
                logger.error(
                    "layer2 split of %d clause(s) failed after retry: %s",
                    len(batch),
                    second_exc,
                )
                return second_exc

    outputs: list[ContractAnalysisOut] = []
    failed: list[list[ClauseRuleMatch]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_to_batch = {pool.submit(_attempt, batch): batch for batch in batches}
        for future in concurrent.futures.as_completed(future_to_batch):
            batch = future_to_batch[future]
            outcome = future.result()
            if isinstance(outcome, Exception):
                failed.append(batch)
            else:
                outputs.append(outcome)

    if not outputs and failed:
        raise LLMError(
            f"All {len(batches)} layer2 content-analysis splits failed after retry"
        )
    return outputs, failed


# ---------------------------------------------------------------------------
# Completeness (task 1.7 / P1-D): an omitted clause or rule must never read
# as "compliant" — a silent drop is a defect. After the main call (and any
# per-split failures above), find what's missing, re-ask for exactly that
# once, and fall back to an explicit not_assessed flag for anything still
# missing afterward.
# ---------------------------------------------------------------------------


def _missing_items(
    matches: list[ClauseRuleMatch], result: ContractAnalysisOut
) -> tuple[list[ClauseRuleMatch], list[tuple[ClauseRuleMatch, Any]]]:
    """Clauses the model never returned an item for, and (match, rule) pairs
    for a clause that *was* returned but didn't cover one of its offered
    rules via ``rule_extractions``."""
    items_by_clause_id = {item.clause_id: item for item in result.items}
    missing_clauses: list[ClauseRuleMatch] = []
    missing_rule_pairs: list[tuple[ClauseRuleMatch, Any]] = []
    for m in matches:
        item = items_by_clause_id.get(str(m.clause.id))
        if item is None:
            missing_clauses.append(m)
            continue
        covered_keys = {e.rule_key for e in item.rule_extractions}
        for rule in m.rules:
            rule_key = rule.rule_key or str(rule.id)
            if rule_key not in covered_keys:
                missing_rule_pairs.append((m, rule))
    return missing_clauses, missing_rule_pairs


def _reask_missing(
    system_prompt: str,
    missing_clauses: list[ClauseRuleMatch],
    missing_rule_pairs: list[tuple[ClauseRuleMatch, Any]],
    candidates: list[str] | None,
    context: dict[str, Any],
    global_red_lines: list[RedLineResponse],
) -> ContractAnalysisOut | None:
    """One re-ask covering exactly the missing clauses/rules. Returns
    ``None`` if there's nothing to re-ask, or if the re-ask itself fails
    (the caller then falls back to a ``not_assessed`` flag)."""
    fully_missing_ids = {m.clause.id for m in missing_clauses}
    partial_by_clause_id: dict[uuid.UUID, tuple[Any, list[Any]]] = {}
    for m, rule in missing_rule_pairs:
        if m.clause.id in fully_missing_ids:
            continue
        clause, rules = partial_by_clause_id.setdefault(m.clause.id, (m.clause, []))
        rules.append(rule)

    reask_matches = list(missing_clauses)
    reask_matches.extend(
        ClauseRuleMatch(clause=clause, rules=rules)
        for clause, rules in partial_by_clause_id.values()
    )
    if not reask_matches:
        return None

    try:
        return _run_one_split(system_prompt, reask_matches, candidates, context, global_red_lines)
    except Exception as exc:  # noqa: BLE001 - re-ask failure falls back to not_assessed
        logger.warning("layer2 completeness re-ask failed: %s", exc)
        return None


def _merge_reask(
    result: ContractAnalysisOut, reask_result: ContractAnalysisOut
) -> ContractAnalysisOut:
    """Fold the re-ask's items into *result*: a clause already present gets
    its ``rule_extractions``/``flags`` extended (never replaced — the clause
    may have had some rules covered already and only its gaps were
    re-asked); a clause absent from *result* is added whole."""
    items_by_clause_id = {item.clause_id: item for item in result.items}
    merged_items = list(result.items)
    for reask_item in reask_result.items:
        existing = items_by_clause_id.get(reask_item.clause_id)
        if existing is None:
            merged_items.append(reask_item)
            items_by_clause_id[reask_item.clause_id] = reask_item
            continue
        merged = ClauseAnalysisItem(
            clause_id=existing.clause_id,
            rule_extractions=[*existing.rule_extractions, *reask_item.rule_extractions],
            flags=[*existing.flags, *reask_item.flags],
        )
        merged_items[merged_items.index(existing)] = merged
        items_by_clause_id[existing.clause_id] = merged
    return ContractAnalysisOut(
        items=merged_items, global_red_lines=_merge_global_red_lines([result, reask_result])
    )


def _not_assessed_flag(
    contract_id: uuid.UUID, clause: Any, rule: Any | None, *, reason: str
) -> AnalysisFlag:
    rule_key = (rule.rule_key or str(rule.id)) if rule is not None else None
    detail: dict[str, Any] = {"reason": reason, "needs_review": True, "clause_id": str(clause.id)}
    if rule_key:
        detail["rule_key"] = rule_key
    return AnalysisFlag(
        contract_id=contract_id,
        flag_type="not_assessed",
        severity="medium",
        source="llm",
        clause_type=clause.clause_type,
        clause_id=clause.id,
        detail=detail,
        matched_rule_id=rule.id if rule is not None else None,
        rule_key=rule_key,
        zone="yellow",
    )


def _not_assessed_assessment(clause: Any, rule: Any, *, reason: str) -> RuleAssessment:
    """Task 2.7: a rule the model never covered (even after a re-ask) still
    gets an assessment — ``matched_kind="not_assessed"`` distinguishes it from
    a genuinely compliant ("none") or missing ("none", ``addressed=False``)
    outcome."""
    return RuleAssessment(
        rule_key=rule.rule_key or str(rule.id),
        clause_id=clause.id,
        addressed=False,
        matched_kind="not_assessed",
        zone="yellow",
        needs_review=True,
        reasons=[reason],
    )


def _not_assessed_flags_for_matches(
    contract_id: uuid.UUID, matches: list[ClauseRuleMatch], *, reason: str
) -> tuple[list[AnalysisFlag], list[RuleAssessment]]:
    flags: list[AnalysisFlag] = []
    assessments: list[RuleAssessment] = []
    for m in matches:
        if m.rules:
            for rule in m.rules:
                flags.append(_not_assessed_flag(contract_id, m.clause, rule, reason=reason))
                assessments.append(_not_assessed_assessment(m.clause, rule, reason=reason))
        else:
            flags.append(_not_assessed_flag(contract_id, m.clause, None, reason=reason))
    return flags, assessments


def _reconcile_completeness(
    contract_id: uuid.UUID,
    system_prompt: str,
    matches: list[ClauseRuleMatch],
    result: ContractAnalysisOut,
    failed_matches: list[ClauseRuleMatch],
    candidates: list[str] | None,
    context: dict[str, Any],
    global_red_lines: list[RedLineResponse],
) -> tuple[ContractAnalysisOut, list[AnalysisFlag], list[RuleAssessment]]:
    """Task 1.7 / P1-D: never let an omission read as compliant.

    *failed_matches* (clauses whose entire split failed after a retry) get a
    ``not_assessed`` flag directly — they were never meaningfully asked.
    Everything else is checked for a per-clause/per-rule omission in
    *result*, re-asked once, and anything still missing after that also gets
    a ``not_assessed`` flag (and a matching ``RuleAssessment``, task 2.7).
    """
    failed_clause_ids = {m.clause.id for m in failed_matches}
    checkable_matches = [m for m in matches if m.clause.id not in failed_clause_ids]

    missing_clauses, missing_rule_pairs = _missing_items(checkable_matches, result)
    if missing_clauses or missing_rule_pairs:
        reask_result = _reask_missing(
            system_prompt,
            missing_clauses,
            missing_rule_pairs,
            candidates,
            context,
            global_red_lines,
        )
        if reask_result is not None:
            result = _merge_reask(result, reask_result)
            missing_clauses, missing_rule_pairs = _missing_items(checkable_matches, result)

    not_assessed, not_assessed_assessments = _not_assessed_flags_for_matches(
        contract_id, failed_matches, reason="batch split failed after retry"
    )
    flags2, assessments2 = _not_assessed_flags_for_matches(
        contract_id, missing_clauses, reason="model omitted this clause"
    )
    not_assessed.extend(flags2)
    not_assessed_assessments.extend(assessments2)
    for m, rule in missing_rule_pairs:
        not_assessed.append(
            _not_assessed_flag(contract_id, m.clause, rule, reason="model omitted this rule")
        )
        not_assessed_assessments.append(
            _not_assessed_assessment(m.clause, rule, reason="model omitted this rule")
        )
    return result, not_assessed, not_assessed_assessments


# ---------------------------------------------------------------------------
# Inconsistency candidate extraction (own-paper only; unchanged by task 4.4)
# ---------------------------------------------------------------------------


def _find_inconsistency_candidates(matches: list[ClauseRuleMatch]) -> list[str]:
    """Return terms that appear in some but not all clauses — potential inconsistencies.

    Extracts capitalized multi-word phrases and all-caps abbreviations from
    clause texts, then surfaces those present in fewer than half the clauses.
    The LLM receives these as candidates to confirm.
    """
    from collections import Counter

    term_counts: Counter[str] = Counter()
    for m in matches:
        # Deduplicate within a clause — count clause presence, not occurrences.
        seen = set()
        for hit in _DEFINED_TERM_RE.finditer(m.clause.text):
            term = hit.group(0)
            if term not in _STOPWORDS and len(term) > 3 and term not in seen:
                seen.add(term)
                term_counts[term] += 1

    total = len(matches)
    threshold = max(2, total // 2)

    # Surface terms that appear in some (1+) but fewer than half the clauses.
    candidates = [
        term for term, count in term_counts.items() if 1 <= count < threshold
    ]
    # Prioritise terms that appear most (more likely to be real defined terms).
    candidates.sort(key=lambda t: -term_counts[t])
    return candidates[:20]


# ---------------------------------------------------------------------------
# Zone evaluator integration (task 4.3). ``evaluator.py`` did not exist when
# this task started (4.3 runs in parallel) but landed before this task
# finished, so this is wired against its real ``ExtractedClause`` /
# ``EvaluationResult`` shapes rather than an assumed one.
# ---------------------------------------------------------------------------

# Parameter value types that ``parameter_values.parse_parameter_value``
# converts to a numeric/unit-aware ``ParsedValue`` rather than a plain
# string — these are the ones a model-invented number must be verified
# against the quote/clause text before being trusted (task 1.5 / P1-B,
# replacing the old unit-blind ``_NUMERIC_RE``-first-number parse that read
# "18 months" as 18 and "Net-30" as -30).
_NUMERIC_VALUE_TYPES = frozenset({"number", "duration_days", "percent", "currency_usd"})


def _parse_parameter_value(
    parameter: RuleParameterResponse, extracted: ExtractedParameterOut, clause_text: str
) -> tuple[Any, bool]:
    """Parse one extracted parameter value with ``parameter_values`` (task
    1.3's unit-aware parser), verifying a numeric value actually occurs in
    the model's quote or the clause text before trusting it.

    Returns ``(value, verified)``: ``value`` is ``None`` when the raw text
    cannot be parsed safely *or* when a numeric value fails verification —
    both fail safe to red via ``zone_for_parameter``'s existing ``None``
    handling. ``verified`` is ``False`` only in the latter case (a value was
    parsed but not found in any supporting text), so callers can record why.
    """
    parsed = param_values.parse_parameter_value(
        extracted.value, parameter.value_type, parameter.unit
    )
    if parsed is None:
        return None, True
    if parameter.value_type in _NUMERIC_VALUE_TYPES:
        # Verify against the bare number as written, not the fully
        # unit-converted value: "18 months" -> 540 days or "$2M" -> 2,000,000
        # legitimately look nothing like the source text after conversion,
        # so checking the converted figure against the quote would reject
        # almost every real duration/currency extraction. Re-parsing the raw
        # text as a plain "number" recovers just the written numeral(s) to
        # ground against the quote/clause text instead.
        raw_numeric = param_values.parse_parameter_value(extracted.value, "number")
        verified = raw_numeric is not None and (
            param_values.value_appears_in(extracted.quote or "", raw_numeric)
            or param_values.value_appears_in(clause_text, raw_numeric)
        )
        if not verified:
            return None, False
        return param_values.worst_case(parsed, parameter.direction), True
    return parsed.value, True


def _build_extracted_clause(
    rule: ResolvedRule,
    extraction: RuleExtractionOut,
    clause_text: str,
    stats: _QuoteStats | None = None,
    field_bindings: dict[str, field_binding.BoundValue] | None = None,
) -> tuple[ExtractedClause, dict[str, Any]]:
    """Convert one ``RuleExtractionOut`` (the model's output) into the
    ``ExtractedClause`` ``evaluate_finding`` expects, resolving the model's
    text-based identifiers (``position_label``, ``red_line_key``,
    ``parameter_key``) back to the actual rows offered for *rule* — a
    label/key the model echoes that was not actually offered resolves to
    "not matched" rather than being trusted blindly.

    Also returns a ``verification`` dict (task 1.5 / P1-B, P2-I):
    ``unverified_parameters`` lists parameter keys whose extracted numeric
    value could not be confirmed in the model's quote or the clause text
    (so were dropped to ``None``, which ``zone_for_parameter`` already fails
    safe to red on); ``needs_review`` is ``True`` when a triggered semantic
    red line had no locatable quote — it still triggers (fail-safe), but is
    marked for human review rather than trusted silently.

    Task 5.2: *field_bindings* (``{parameter_key: BoundValue}``, from
    ``field_binding.build_bindings``) overrides the model's own extraction
    for any parameter it names — the contract field decides, "field-first".
    If the model independently extracted a verified value for the same key
    that disagrees with the bound one, the bound value still wins (it is
    the higher-trust source) but the disagreement is recorded in
    ``verification["field_mismatches"]`` so a human can review it, per the
    task's "take the worse zone and mark needs_review" intent -- applied
    here as "never silently prefer the model over a trusted field."
    """
    matched_position = None
    if extraction.position.match_kind != "none" and extraction.position.position_label:
        matched_position = next(
            (p for p in rule.positions if p.label == extraction.position.position_label),
            None,
        )

    triggered_keys = {rl.red_line_key for rl in extraction.red_lines if rl.triggered}
    matched_red_lines = [
        rl
        for rl in rule.red_lines
        if rl.condition_type == "semantic" and rl.key in triggered_keys
    ]

    quotes_by_red_line_key = {rl.red_line_key: rl.quote for rl in extraction.red_lines}
    needs_review = False
    for rl in matched_red_lines:
        quote = quotes_by_red_line_key.get(rl.key)
        if stats is not None:
            stats.attempted += 1
        if not quote or match_text.find_quote(clause_text, quote) is None:
            needs_review = True
            if stats is not None:
                stats.missed += 1

    parameter_values: dict[str, Any] = {}
    unverified_parameters: list[str] = []
    field_mismatches: list[str] = []
    params_by_key = {p.key: p for p in rule.parameters}
    for extracted_param in extraction.parameters:
        parameter = params_by_key.get(extracted_param.parameter_key)
        if parameter is None:
            continue
        value, verified = _parse_parameter_value(parameter, extracted_param, clause_text)
        if not verified:
            unverified_parameters.append(extracted_param.parameter_key)
        if value is not None:
            parameter_values[extracted_param.parameter_key] = value

    for param_key, bound in (field_bindings or {}).items():
        model_value = parameter_values.get(param_key)
        if model_value is not None and model_value != bound.value:
            field_mismatches.append(param_key)
        parameter_values[param_key] = bound.value
        unverified_parameters = [k for k in unverified_parameters if k != param_key]

    extracted_clause = ExtractedClause(
        matched_red_lines=matched_red_lines,
        parameter_values=parameter_values,
        matched_position=matched_position,
    )
    verification = {
        "unverified_parameters": unverified_parameters,
        "needs_review": needs_review or bool(field_mismatches),
        "field_bound_parameters": list((field_bindings or {}).keys()),
        "field_mismatches": field_mismatches,
    }
    return extracted_clause, verification


def _primary_quote(extraction: RuleExtractionOut, result: EvaluationResult) -> str | None:
    """Pick the quote backing whichever step of section 5.2's ladder decided
    *result* — the matched red line's quote, the breaching parameter's
    quote, or the position's quote (for a fallback match, or a step-5
    default_zone deviation with no red line/parameter/position at all)."""
    if result.red_line is not None:
        hit = next(
            (
                rl
                for rl in extraction.red_lines
                if rl.red_line_key == result.red_line.key and rl.triggered
            ),
            None,
        )
        if hit is not None and hit.quote:
            return hit.quote
    if result.parameter_key is not None:
        hit = next(
            (p for p in extraction.parameters if p.parameter_key == result.parameter_key),
            None,
        )
        if hit is not None and hit.quote:
            return hit.quote
    return extraction.position.quote


def _matched_kind_for(result: EvaluationResult) -> str | None:
    """The ``RuleAssessment.matched_kind`` for one evaluator outcome (task 2.7)."""
    if result.red_line is not None:
        return "red_line"
    if result.position is not None:
        return getattr(result.position, "kind", None)
    return "none"


def _assessment(
    rule: ResolvedRule,
    clause_id: uuid.UUID | None,
    result: EvaluationResult,
    *,
    addressed: bool,
    params: dict | None = None,
    extra_needs_review: bool = False,
) -> RuleAssessment:
    """Build a ``RuleAssessment`` for *every* rule offered (task 2.7 / N8),
    whether or not it produced a flag — the only record that a compliant
    rule was checked at all."""
    zone = result.zone if result.zone in ("green", "yellow", "red") else None
    rung = (
        getattr(result.position, "rung", None)
        if result.position is not None and getattr(result.position, "kind", None) == "fallback"
        else None
    )
    reasons = [result.reason] if result.reason else []
    return RuleAssessment(
        rule_key=rule.rule_key or str(rule.id),
        clause_id=clause_id,
        addressed=addressed,
        matched_kind=_matched_kind_for(result) if addressed else "none",
        rung=rung,
        params=params,
        zone=zone,
        needs_review=extra_needs_review or result.needs_judgment,
        reasons=reasons,
    )


def _extraction_to_flag(
    contract_id: uuid.UUID,
    clause: Any,
    rule: ResolvedRule,
    extraction: RuleExtractionOut,
    paper_origin: str,
    context: dict[str, Any],
    layer1_red_line_ids: set[uuid.UUID] | None = None,
    stats: _QuoteStats | None = None,
    field_bindings: dict[str, field_binding.BoundValue] | None = None,
) -> tuple[AnalysisFlag | None, RuleAssessment]:
    # Task 2.4 / N5: "not addressed" was previously indistinguishable from
    # "addressed but matches nothing" (match_kind="none"), so a required
    # issue absent from a present clause fell through to a default_zone
    # deviation (or nothing) instead of the "missing" finding the plan
    # specifies. The model never assigns a zone here either -- "missing" and
    # its severity are decided entirely from the rule's own `required` flag
    # and `default_zone`/`negotiable`, run through the same evaluator ladder
    # a truly-absent clause gets (see playbook/testing.py's `_missing_result`
    # for the equivalent path when the clause itself is absent).
    if not extraction.addressed:
        if not getattr(rule, "required", False):
            result = evaluate_finding(rule, ExtractedClause(), context)
            return None, _assessment(rule, clause.id, result, addressed=False)
        result = evaluate_finding(rule, ExtractedClause(), context)
        flag = AnalysisFlag(
            contract_id=contract_id,
            flag_type="missing",
            severity=_ZONE_SEVERITY.get(result.zone, "low"),
            source="llm",
            clause_type=clause.clause_type,
            clause_id=clause.id,
            char_start=None,
            char_end=None,
            detail={
                "reason": "Clause does not address this rule's issue",
                "rule_key": rule.rule_key,
            },
            matched_rule_id=rule.id,
            rule_key=rule.rule_key,
            zone=result.zone,
            position_id=None,
            red_line_id=None,
            parameter_values=None,
            non_negotiable=result.non_negotiable,
            needs_judgment=result.needs_judgment,
            reason=result.reason,
        )
        return flag, _assessment(rule, clause.id, result, addressed=False)

    extracted_clause, verification = _build_extracted_clause(
        rule, extraction, clause.text, stats, field_bindings
    )

    # Layer 1 -> Layer 2 join: a rule-scope phrase/regex red line Layer 1
    # already matched on this clause is a definitive red-line finding for
    # this clause+rule. Put it first in matched_red_lines so the evaluator's
    # step 1 decides on it (not on whatever the model said about positions),
    # then emit nothing — Layer 1's own "prohibited" flag is the record, and
    # a second Layer 2 flag would duplicate or contradict it.
    layer1_red_lines = (
        [rl for rl in rule.red_lines if rl.id in layer1_red_line_ids]
        if layer1_red_line_ids
        else []
    )
    if layer1_red_lines:
        extracted_clause = ExtractedClause(
            matched_red_lines=[*layer1_red_lines, *extracted_clause.matched_red_lines],
            parameter_values=extracted_clause.parameter_values,
            matched_position=extracted_clause.matched_position,
        )
    result = evaluate_finding(rule, extracted_clause, context)
    if result.red_line is not None and any(result.red_line is rl for rl in layer1_red_lines):
        # Layer 1's own "prohibited" flag is the record for this red line;
        # still worth an assessment so the rule isn't invisible to task 6.3's
        # future dependency pass.
        return None, _assessment(rule, clause.id, result, addressed=True)

    # playbook_plan.md section 5.2 step 3 ("matches preferred or acceptable
    # variant -> no finding") and the P2-D "all extracted parameters are
    # green, no position, no red line" case both return the sentinel
    # ``zone="none"`` from the evaluator (not one of VALID_ZONES) to mean
    # "nothing to persist" -- not a deviation worth a flag row. The narrower
    # ``position.kind in (preferred, acceptable_variant)`` check this used to
    # be only caught the first of those two; the P2-D branch (no position at
    # all) fell through and would have persisted a flag with the literal
    # string zone="none" (task 2.7 found this while wiring per-rule
    # assessments through this same function).
    if result.zone == "none":
        return None, _assessment(rule, clause.id, result, addressed=True)

    # A red-line match is "prohibited" (consistent with Layer 1's structural
    # phrase/regex red-line flags); a parameter breach, fallback match, or
    # step-5 default_zone deviation is a playbook deviation — "non_standard"
    # on our own paper, "deviation" on the counterparty's.
    flag_type = (
        "prohibited"
        if result.red_line is not None
        else ("non_standard" if paper_origin == "own" else "deviation")
    )
    quote = _primary_quote(extraction, result)
    char_start, char_end = _locate_quote(clause, quote or "", stats)
    # EvaluationResult's own docstring: "parameter_values <- {parameter_key:
    # parameter_value}" — the one parameter that decided the zone, not every
    # extracted value (those that did not breach are not findings).
    parameter_values = (
        {result.parameter_key: result.parameter_value} if result.parameter_key else None
    )

    detail: dict[str, Any] = {"reason": result.reason, "rule_key": extraction.rule_key}
    if quote:
        detail["quote_verified"] = char_start is not None
    if verification["unverified_parameters"]:
        detail["unverified_parameters"] = verification["unverified_parameters"]
    if verification["needs_review"]:
        detail["needs_review"] = True
    if verification.get("field_bound_parameters"):
        detail["field_bound_parameters"] = verification["field_bound_parameters"]
    if verification.get("field_mismatches"):
        detail["field_mismatches"] = verification["field_mismatches"]
    if result.needs_judgment and result.reason:
        detail.setdefault("judgment_note", result.reason)
    if result.all_parameter_values:
        detail["all_parameter_values"] = result.all_parameter_values

    flag = AnalysisFlag(
        contract_id=contract_id,
        flag_type=flag_type,
        severity=_ZONE_SEVERITY.get(result.zone, "low"),
        source="llm",
        clause_type=clause.clause_type,
        clause_id=clause.id,
        char_start=char_start,
        char_end=char_end,
        detail=detail,
        matched_rule_id=rule.id,
        rule_key=extraction.rule_key,
        zone=result.zone,
        position_id=result.position.id if result.position is not None else None,
        red_line_id=result.red_line.id if result.red_line is not None else None,
        parameter_values=parameter_values,
        non_negotiable=result.non_negotiable,
        needs_judgment=result.needs_judgment,
        reason=result.reason,
    )
    assessment = _assessment(
        rule,
        clause.id,
        result,
        addressed=True,
        params=parameter_values,
        extra_needs_review=bool(verification["needs_review"]),
    )
    return flag, assessment


# ---------------------------------------------------------------------------
# Output conversion
# ---------------------------------------------------------------------------


def _locate_quote(
    clause: Any, quote: str, stats: _QuoteStats | None = None
) -> tuple[int | None, int | None]:
    """Return contract-level char offsets for *quote* within clause text.

    Uses ``match_text.find_quote`` (task 1.4): exact match, then a
    length-invariant matching view (curly quotes, markdown table pipes,
    unicode spaces folded), then whitespace-insensitive, then a bounded
    fuzzy fallback — so a model-echoed quote that differs from the source
    only by those cosmetic details still locates (task 1.5 / P2-I). Offsets
    are always into the original clause text. Returns ``(None, None)`` if
    the quote cannot be located by any method.
    """
    if not quote:
        return None, None
    if stats is not None:
        stats.attempted += 1
    match = match_text.find_quote(clause.text, quote)
    if match is None:
        if stats is not None:
            stats.missed += 1
        return None, None
    return clause.char_start + match.start, clause.char_start + match.end


def _locate_quote_across_matches(
    matches: list[ClauseRuleMatch], quote: str, stats: _QuoteStats | None = None
) -> tuple[uuid.UUID | None, str | None, int | None, int | None]:
    """Same lookup as ``_locate_quote``, but across every clause in the
    contract (bug 2b fix): a contract-wide red line's quote is not known in
    advance to belong to any one clause, unlike a rule-scoped extraction's
    quote. Returns ``(clause_id, clause_type, char_start, char_end)`` for the
    first clause the quote is found in, or all-``None`` if it is not found in
    any of them.
    """
    if not quote:
        return None, None, None, None
    if stats is not None:
        stats.attempted += 1
    for m in matches:
        char_start, char_end = _locate_quote(m.clause, quote)
        if char_start is not None:
            return m.clause.id, m.clause.clause_type, char_start, char_end
    if stats is not None:
        stats.missed += 1
    return None, None, None, None


def _global_red_line_flags(
    contract_id: uuid.UUID,
    matches: list[ClauseRuleMatch],
    result: ContractAnalysisOut,
    global_red_lines: list[RedLineResponse],
    stats: _QuoteStats | None = None,
) -> list[AnalysisFlag]:
    """Convert triggered contract-wide (playbook/global scope, ``semantic``)
    red-line judgments into ``AnalysisFlag`` rows (bug 2b fix).

    This is a document-level check (one judgment per red line per contract),
    unlike the rule-scoped semantic red lines ``_extraction_to_flag`` already
    handles per clause. Flags use the exact same shape
    ``layer1_structural._check_red_lines`` produces for its deterministic
    playbook/global red lines: ``flag_type="prohibited"``, ``zone="red"``
    (any matched red line is red — ``evaluate_finding``'s step 1 convention),
    and the same ``detail`` keys (``red_line_key``, ``red_line_scope``,
    ``action``), so these flow through ``scoring.py``/the gate exactly like
    a deterministic playbook/global red-line flag would.
    """
    if not global_red_lines:
        return []

    red_lines_by_key = {rl.key: rl for rl in global_red_lines}
    flags: list[AnalysisFlag] = []
    for item in result.global_red_lines:
        if not item.triggered:
            continue
        red_line = red_lines_by_key.get(item.red_line_key)
        if red_line is None:
            # The model echoed a key that was not offered for this contract
            # (hallucination) — ignore rather than mis-attribute, same guard
            # _to_flags uses for an unrecognized rule_key.
            continue

        quote = item.quote or ""
        clause_id, clause_type, char_start, char_end = _locate_quote_across_matches(
            matches, quote, stats
        )
        detail: dict[str, Any] = {
            "red_line_key": red_line.key,
            "red_line_scope": red_line.scope,
            "action": red_line.action,
        }
        if quote:
            detail["matched_text"] = quote

        flags.append(
            AnalysisFlag(
                contract_id=contract_id,
                flag_type="prohibited",
                severity="high",
                source="llm",
                clause_type=clause_type or "",
                clause_id=clause_id,
                char_start=char_start,
                char_end=char_end,
                detail=detail,
                matched_rule_id=None,
                rule_key=None,
                zone="red",
                red_line_id=red_line.id,
            )
        )
    return flags


def _to_flags(
    contract_id: uuid.UUID,
    matches: list[ClauseRuleMatch],
    result: ContractAnalysisOut,
    paper_origin: str,
    context: dict[str, Any],
    layer1_red_line_hits: Layer1RedLineHits | None = None,
    stats: _QuoteStats | None = None,
    field_bindings: FieldBindings | None = None,
) -> tuple[list[AnalysisFlag], list[RuleAssessment]]:
    """Convert LLM output items into AnalysisFlag instances, plus a
    RuleAssessment for every rule offered (task 2.7 / N8) — including
    compliant rules that produced no flag.

    Each clause's ``rule_extractions`` are looked up against that *same*
    clause's own rule family (not any rule anywhere in the contract), so a
    model-echoed ``rule_key`` can only resolve to a rule actually offered for
    that clause.
    """
    match_by_clause_id = {str(m.clause.id): m for m in matches}
    bindings = field_bindings or {}
    flags: list[AnalysisFlag] = []
    assessments: list[RuleAssessment] = []

    for item in result.items:
        match = match_by_clause_id.get(item.clause_id)
        if match is None:
            continue
        clause = match.clause
        rules_by_key = {(r.rule_key or str(r.id)): r for r in match.rules}

        for llm_flag in item.flags:
            severity = _normalize_severity(llm_flag.severity)
            char_start, char_end = _locate_quote(clause, llm_flag.offending_quote or "", stats)
            flags.append(
                AnalysisFlag(
                    contract_id=contract_id,
                    flag_type=llm_flag.flag_type,
                    severity=severity,
                    source="llm",
                    clause_type=clause.clause_type,
                    clause_id=clause.id,
                    char_start=char_start,
                    char_end=char_end,
                    detail={"explanation": llm_flag.detail},
                    matched_rule_id=None,
                    zone=_zone_from_severity(severity),
                )
            )

        for extraction in item.rule_extractions:
            rule = rules_by_key.get(extraction.rule_key)
            if rule is None:
                # Model echoed a rule_key that was not offered for this
                # clause (hallucination) — ignore rather than mis-attribute.
                continue
            flag, assessment = _extraction_to_flag(
                contract_id,
                clause,
                rule,
                extraction,
                paper_origin,
                context,
                (layer1_red_line_hits or {}).get((clause.id, rule.id)),
                stats,
                bindings.get((clause.id, rule.rule_key or str(rule.id))),
            )
            if flag is not None:
                flags.append(flag)
            assessments.append(assessment)

    return flags, assessments
