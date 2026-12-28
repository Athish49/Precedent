"""S3 main LLM call — per-clause redline generation (T-047).

One ``call_structured`` per clause.  The system prompt (static instructions)
is sent with cache_control so repeated calls for the same contract amortise
its token cost.  Per-clause content (clause text, flag, preferred language,
NMS context, stance) goes in the user message.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from app.core.llm import gateway
from app.core.llm.schemas.redline import AlternativeProposal, RedlineLLMOut, RedlineOut
from app.schemas.analysis import FlagDTO
from app.schemas.playbook import ResolvedRule, RulePositionResponse
from app.services.contract_analysis import evaluator
from app.services.redline import anchors, ladder

# ---------------------------------------------------------------------------
# Prompt + task
# ---------------------------------------------------------------------------

_PROMPTS_DIR = Path(__file__).parent.parent.parent / "core" / "llm" / "prompts"
_SYSTEM = (_PROMPTS_DIR / "redline_generate.md").read_text()

_TASK = "redline_generate"

# Task 3.12 / P2-F + N12: a stable fingerprint of the system prompt's actual
# content, folded into generate.py's per-clause input_hash so a prompt edit
# (this file changing) invalidates every cached "unchanged, skip the LLM
# call" decision rather than silently reusing a redline generated under
# wording that no longer exists. First 12 hex chars only — this is a change
# fingerprint, not a content-addressed store key, so collision resistance
# at full sha256 width buys nothing here.
REDLINE_PROMPT_VERSION = hashlib.sha256(_SYSTEM.encode("utf-8")).hexdigest()[:12]

# Human-readable reasons shown in the "hold" instruction (plan §B2 C1); keys
# match app.services.redline.ladder.LadderSelection.hold_reason exactly.
_HOLD_REASON_TEXT: dict[str, str] = {
    "non_negotiable": "this position is non-negotiable",
    "no_offerable_rung": "no further concession is available for this clause right now",
}

# Task 5.3 / N3: the opposite playbook-side word for the counterparty's
# role-mapping line. Deliberately narrow -- "mutual" has no clean opposite
# and gets no role-mapping section at all (see _role_mapping_lines).
_OPPOSITE_ROLE_WORD: dict[str, str] = {"vendor": "customer", "customer": "vendor"}

# Task 5.10 / P2-A part 2: the warning code recorded on a redline whose
# model-proposed anchored edit(s) could not be resolved against the text it
# was shown, even after one retry. Never a hard fail on its own --
# ``resolve_edits``'s caller still has *something* to persist (the
# partially-applied text from ``anchors.apply_edits``, or -- on the
# generate path only -- a wholesale rung-0 rewrite; see
# ``generate_redline``'s own docstring).
ANCHOR_EDIT_FAILED = "anchor_edit_failed"

# ---------------------------------------------------------------------------
# Anchored-edit resolution (task 5.10 / P2-A part 2)
# ---------------------------------------------------------------------------


def resolve_edits(base_text: str, llm_out: RedlineLLMOut | RedlineOut) -> tuple[str, list[dict]]:
    """Resolve *llm_out*'s proposed change against *base_text*.

    Preferred path: *llm_out.edits* is non-empty -- each ``{find, replace}``
    is applied via ``anchors.apply_edits`` (anchor matching, not trusted
    character offsets). Any edit that can't be resolved (not found,
    ambiguous, or overlapping another edit) comes back as one
    ``{"code": ANCHOR_EDIT_FAILED, "reason": ..., "find": ...}`` warning per
    failed edit; *base_text* with every other, successfully-resolved edit
    applied is still returned (``anchors.apply_edits``'s own "fail safe per
    edit, not per call" behaviour) -- never raises.

    Legacy/fallback path: *llm_out.edits* is empty -- *llm_out.replacement_text*
    is used verbatim (task 5.10's "instead of (or alongside)" -- this is the
    "alongside" half, and the only path a pre-5.10 caller/test that never
    set ``edits`` at all ever takes), with no warnings.

    Shared by both ``generate_redline`` (below) and
    ``app.services.redline.operations.refine`` (task 5.10 step 6: "refine
    returns anchored edits" reuses this same helper rather than
    reimplementing anchor application) -- *base_text* is whatever text the
    model was actually asked to edit: the target clause's text for
    generation, the redline's *current* ``replacement_text`` for refine
    (refine edits the existing proposal, never the original clause -- see
    ``operations.refine``'s own call site).
    """
    if llm_out.edits:
        new_text, errors = anchors.apply_edits(
            base_text, [{"find": e.find, "replace": e.replace} for e in llm_out.edits]
        )
        warnings = [
            {"code": ANCHOR_EDIT_FAILED, "reason": e.reason, "find": e.find} for e in errors
        ]
        return new_text, warnings
    return llm_out.replacement_text, []


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def generate_redline(
    clause_text: str,
    flag: FlagDTO,
    preferred_language: str | None,
    nms_context: str,
    stance_mode: str,
    fallback_positions: list[RulePositionResponse] | None = None,
    *,
    hold_reason: str | None = None,
    rule: ResolvedRule | None = None,
    context: dict[str, Any] | None = None,
    clause_char_start: int | None = None,
    defined_terms: list[str] | None = None,
    party_role: str | None = None,
    own_role_label: str | None = None,
    counterparty_role_label: str | None = None,
    secondary_issues: list[FlagDTO] | None = None,
) -> RedlineOut:
    """Generate a redline for a single flagged clause.

    Args:
        clause_text: Full text of the clause to be revised.
        flag: The flag that triggered redlining for this clause.
        preferred_language: Playbook preferred (rung 0) language for this
            clause type, or None if no rule exists.
        nms_context: Deterministic NMS context string from
            ``services.redline.stance.build_nms_context``.
        stance_mode: "light" | "balanced" | "firm" — baked into the user message.
        fallback_positions: the rule's fallback rungs that apply to this
            contract's context (task 4.6 item 1; already filtered by
            ``conditions`` and sorted by rung via
            ``app.services.redline.ladder.select_offered_positions`` —
            this function does not re-filter or re-sort them). Each is
            listed in the prompt in rung order so the model adapts one
            alternative per rung rather than inventing its own. Empty or
            None for the free-form path (no rule matched) *and* for the
            hold path below.
        hold_reason: plan §B2 C1 — when set (``LadderSelection.hold_reason``:
            ``"non_negotiable"`` or ``"no_offerable_rung"``), the model is
            told to hold the preferred position and produce no
            alternatives at all, instead of either the ladder-bound or the
            free-form alternatives instruction. This is distinct from "no
            rule matched" (*fallback_positions* empty, *hold_reason* None):
            that is the only case where free-form alternatives are still
            requested.
        rule: The resolved rule this flag matched, or None (task 3.6 / N1)
            — supplies ``position_summary`` and the parameter definitions
            ``effective_limits`` needs. None for a free-standing flag with
            no matched rule.
        context: The contract's own context dict (task 3.6 / N1), passed
            through to ``evaluator.effective_limits`` so a context
            override on a parameter's limits is reflected in what the
            model is shown, not just the base playbook values.
        clause_char_start: The clause's own contract-level char offset
            (task 3.6 / N1) — *flag.char_start*/*char_end* are
            contract-level (``layer2_content._locate_quote``), so this is
            needed to rebase them back onto *clause_text* to slice out the
            verified quote.
        defined_terms: The defined terms (task 5.2's
            ``glossary.defined_terms``) that appear in *clause_text* (task
            5.3 / N2 (sending terms)) -- sent so the model reuses this
            contract's own defined terms verbatim rather than inventing or
            paraphrasing them. The model does the substitution/adaptation;
            nothing here is substituted in code.
        party_role: This contract's resolved playbook-side word
            ("vendor"/"customer"/"mutual", from
            ``party_role.derive_party_role_detail``) -- only "vendor"/
            "customer" produce a role-mapping section; "mutual" has no
            clean opposite to pair it with.
        own_role_label: The own party's free-text ``contract_party.role_label``
            on this contract (e.g. "Business Associate"), paired with
            *party_role* in the prompt as "Customer (playbook) = Business
            Associate (this contract)" (task 5.3 / N3) so the model maps
            the playbook's generic vendor/customer language onto this
            contract's actual defined terms itself.
        counterparty_role_label: The counterparty's free-text
            ``contract_party.role_label``, paired with *party_role*'s
            opposite the same way.
        secondary_issues: Task 5.6 / P2-C + C2 -- every other eligible flag
            on this same clause (lost the primary pick in
            ``stance.queue_clauses``) and every ``dependency``-classified
            flag on it (``eligibility.classify``'s ``secondary`` list),
            sent as additional anchored issues for this one replacement to
            also resolve. These are never redlined separately -- there is
            still exactly one redline per clause (plan P2-C).

    Returns:
        A validated ``RedlineOut``. Its ``alternatives`` have been
        reconciled against *fallback_positions* by
        ``ladder.reconcile_alternatives`` — the model's wording survives,
        but ``position_id``/``rung`` are always the canonical ones, so the
        count and identity of alternatives can never drift from what the
        playbook actually offers. When *hold_reason* is set, ``alternatives``
        is always ``[]``.
    """
    positions = [] if hold_reason else (fallback_positions or [])
    user_content = _build_user_message(
        clause_text,
        flag,
        preferred_language,
        nms_context,
        stance_mode,
        positions,
        hold_reason,
        rule=rule,
        context=context,
        clause_char_start=clause_char_start,
        defined_terms=defined_terms,
        party_role=party_role,
        own_role_label=own_role_label,
        counterparty_role_label=counterparty_role_label,
        secondary_issues=secondary_issues,
    )
    messages = [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": user_content},
    ]

    def _call() -> RedlineLLMOut:
        # Task 3.12 / P2-F: the LLM is asked for RedlineLLMOut, not
        # RedlineOut -- its alternatives are AlternativeOut (label/text
        # only), so there is no position_id/rung anywhere in the schema the
        # model sees.
        return gateway.call_structured(_TASK, messages, RedlineLLMOut, cache_prefix=_SYSTEM)

    # Task 5.10 / P2-A part 2: resolve the model's anchored edits against
    # clause_text (same text the model was shown -- see this function's own
    # `clause_text` docstring, which after task 5.8 may be a sub-clause's
    # text). On any unresolved edit, retry the WHOLE call once (same
    # inputs/messages -- the simplest retry shape, matching the existing
    # hard-fail retry convention in generate.py's `_attempt`/operations.
    # refine, rather than inventing a narrower "fix just this edit" nudge)
    # before giving up and persisting whatever `resolve_edits` could still
    # apply, with the failure recorded rather than silently dropped.
    llm_out = _call()
    replacement_text, anchor_warnings = resolve_edits(clause_text, llm_out)
    if anchor_warnings:
        llm_out = _call()
        replacement_text, anchor_warnings = resolve_edits(clause_text, llm_out)

    # Task 5.10 step 3: the rung-0 (preferred position) wholesale fallback.
    # When anchored edits are still unresolved after the retry AND a
    # playbook preferred/rung-0 language is available for this clause type,
    # fall back to replacing the WHOLE target span (clause_text here is
    # already target-scoped -- see this function's own docstring) with that
    # preferred language verbatim via `anchors.replace_span`, rather than
    # persisting a redline whose anchored change silently failed to apply.
    # This is a deliberate wholesale replacement, not an anomalous edit --
    # `full_rewrite=True` tells render.render (task 5.10 step 4, wired in
    # generate.py) to widen its non-interference check over the whole span
    # rather than flag it. No preferred language (free-form path, or a
    # held/no-rule clause) leaves the partially-applied text + warning as
    # the final answer -- there is nothing wholesale to fall back to.
    full_rewrite = False
    if anchor_warnings and preferred_language:
        replacement_text = anchors.replace_span(
            clause_text, 0, len(clause_text), preferred_language
        )
        full_rewrite = True

    alternatives = ladder.reconcile_alternatives(
        llm_out.alternatives, positions, hold=bool(hold_reason)
    )
    return RedlineOut(
        replacement_text=replacement_text,
        alternatives=alternatives,
        # Task 5.7 / N7: `RedlineLLMOut.explanation` is optional and, on the
        # rule-matched path, ignored outright by `persist.py`
        # (`ladder.deterministic_explanation` wins there) -- `or ""`
        # just keeps `RedlineOut.explanation: str` satisfied when the
        # model omits it, never reinterpreted as real content.
        explanation=llm_out.explanation or "",
        counterparty_comment=llm_out.counterparty_comment,
        anchor_warnings=anchor_warnings,
        full_rewrite=full_rewrite,
    )


# ---------------------------------------------------------------------------
# Per-rung LLM call (task 6.4 / N16 part 2)
# ---------------------------------------------------------------------------


def generate_alternative_for_position(
    clause_text: str,
    flag: FlagDTO,
    preferred_language: str | None,
    nms_context: str,
    stance_mode: str,
    position: RulePositionResponse,
    *,
    rule: ResolvedRule | None = None,
    context: dict[str, Any] | None = None,
    clause_char_start: int | None = None,
    defined_terms: list[str] | None = None,
    party_role: str | None = None,
    own_role_label: str | None = None,
    counterparty_role_label: str | None = None,
) -> AlternativeProposal:
    """Task 6.4 / N16 (part 2), plan §R8: a dedicated LLM call for exactly
    ONE fallback rung -- the "call the LLM for that rung only" fallback
    ``generate.py`` reaches for when that rung's own template substitution
    (``templates.apply_substitutions``) was either not eligible at all, or
    its anchors failed to resolve cleanly (not found, ambiguous, or
    overlapping another edit).

    Deliberately reuses :func:`generate_redline` scoped to a single-entry
    ``fallback_positions`` list rather than inventing a second prompt/call
    path: the model drafts, and ``ladder.reconcile_alternatives``
    canonicalises, exactly one alternative this way, with
    ``position_id``/``rung``/zone metadata stamped on deterministically
    exactly as the batched call would have done for this same rung. This
    is "per-rung fallback, not an all-or-nothing retry of the whole
    redline" (task 6.4's own wording): the clause's own primary
    ``replacement_text`` and every other already-resolved alternative are
    completely unaffected by this call.
    """
    out = generate_redline(
        clause_text,
        flag,
        preferred_language,
        nms_context,
        stance_mode,
        [position],
        hold_reason=None,
        rule=rule,
        context=context,
        clause_char_start=clause_char_start,
        defined_terms=defined_terms,
        party_role=party_role,
        own_role_label=own_role_label,
        counterparty_role_label=counterparty_role_label,
    )
    if out.alternatives:
        return out.alternatives[0]
    # Fail-safe (plan §0 item 10): reconcile_alternatives always fills a
    # missing/short model response with the position's own canonical
    # language, so this should never actually happen -- but never raise
    # over it either.
    return AlternativeProposal(
        label=getattr(position, "label", None),
        text=getattr(position, "language", "") or "",
        position_id=getattr(position, "id", None),
        rung=getattr(position, "rung", None),
        zone=getattr(position, "zone", None),
        approver_role_id=getattr(position, "approver_role_id", None),
        give_get=getattr(position, "give_get", None),
        summary=getattr(position, "summary", None),
        internal_note=getattr(position, "internal_note", None),
    )


# ---------------------------------------------------------------------------
# Message builder
# ---------------------------------------------------------------------------


def _verified_quote(clause_text: str, flag: FlagDTO, clause_char_start: int | None) -> str | None:
    """The flagged span of *clause_text*, rebased from the flag's
    contract-level offsets (task 3.6 / N1).

    ``flag.char_start``/``char_end`` are contract-level offsets
    (``layer2_content._locate_quote`` sets them as
    ``clause.char_start + match.start/end``), so they must be rebased by
    *clause_char_start* before slicing *clause_text*. Returns None if any
    offset is missing or the rebased span doesn't fit inside the clause
    text (stale/mismatched offsets) — never raises and never returns a
    garbage slice.
    """
    if flag.char_start is None or flag.char_end is None or clause_char_start is None:
        return None
    start = flag.char_start - clause_char_start
    end = flag.char_end - clause_char_start
    if not (0 <= start <= end <= len(clause_text)):
        return None
    quote = clause_text[start:end]
    return quote or None


# Public alias (task 5.3 / N4): generate.py's re-check needs this same
# verified-quote text (the "flagged value" the replacement must not still
# contain) outside this module, without reaching into a private name.
verified_quote = _verified_quote


def _role_mapping_lines(
    party_role: str | None,
    own_role_label: str | None,
    counterparty_role_label: str | None,
) -> list[str]:
    """Task 5.3 / N3: "Customer (playbook) = Business Associate (this
    contract)"-shaped lines mapping the playbook's generic vendor/customer
    language onto this contract's own ``contract_party.role_label``
    values.

    Deliberately produces nothing for ``party_role == "mutual"`` (no clean
    opposite word to pair the counterparty line with) or when a label is
    missing -- an incomplete or absent mapping must never surface a
    half-finished line the model could misread as the complete picture.
    """
    opposite = _OPPOSITE_ROLE_WORD.get(party_role or "")
    if opposite is None:
        return []
    lines = []
    playbook_word = (party_role or "").capitalize()
    if own_role_label:
        lines.append(f"{playbook_word} (playbook) = {own_role_label} (this contract)")
    if counterparty_role_label:
        opposite_word = opposite.capitalize()
        lines.append(f"{opposite_word} (playbook) = {counterparty_role_label} (this contract)")
    return lines


def _effective_limits_line(
    rule: ResolvedRule | None, flag: FlagDTO, context: dict[str, Any] | None
) -> str | None:
    """One line per extracted parameter: the counterparty's value against
    this rule's effective limits (task 3.6 / N1), e.g. "Cap term: counterparty
    36 months; preferred 12; green <= 12; yellow <= 24".

    Built from ``flag.parameter_values`` (the deciding parameter(s) —
    ``EvaluationResult`` docstring: "the one parameter that decided the
    zone") matched against *rule*'s own parameter definitions by key, with
    any ``context_overrides`` applied via ``evaluator.effective_limits``
    (U5/8.1's public alias for ``_effective_limits`` — not reimplemented
    here). None when there's no rule, no extracted parameter, or none of
    the extracted keys match a parameter this rule declares.
    """
    if rule is None or not flag.parameter_values:
        return None
    params_by_key = {p.key: p for p in (rule.parameters or [])}
    lines: list[str] = []
    for key, value in flag.parameter_values.items():
        parameter = params_by_key.get(key)
        if parameter is None:
            continue
        green, yellow, _allowed, preferred = evaluator.effective_limits(parameter, context or {})
        unit = f" {parameter.unit}" if parameter.unit else ""
        bits = [f"counterparty {value}{unit}"]
        if preferred is not None:
            bits.append(f"preferred {preferred}")
        if green is not None:
            bits.append(f"green ≤ {green}")
        if yellow is not None:
            bits.append(f"yellow ≤ {yellow}")
        label = parameter.label or key
        lines.append(f"{label}: " + "; ".join(bits))
    return "\n".join(lines) if lines else None


def _secondary_issue_lines(
    secondary_issues: list[FlagDTO] | None,
    clause_text: str,
    clause_char_start: int | None,
) -> list[str]:
    """Task 5.6 / P2-C + C2: one line per other qualifying flag on this
    clause (the other eligible flags that lost the primary pick, plus any
    `dependency` flag), each with its own quote (when anchored -- a
    `dependency` flag carries no char_start/char_end at all, so it has
    none) and its own detail reason. Never raises on a flag with no
    resolvable quote; it is simply omitted from that line.
    """
    if not secondary_issues:
        return []
    lines: list[str] = []
    for issue in secondary_issues:
        quote = _verified_quote(clause_text, issue, clause_char_start)
        reason = (issue.detail or {}).get("reason")
        bits = [f"Flag type: {issue.flag_type}", f"Severity: {issue.severity}"]
        if reason:
            bits.append(f"Reason: {reason}")
        if quote:
            bits.append(f'Quote: "{quote}"')
        lines.append("- " + "; ".join(bits))
    return lines


# Public alias (task 5.6 / P2-C): generate.py's input_hash computation needs
# these same rendered lines outside this module, without reaching into a
# private name -- mirrors ``verified_quote`` above. Hashing the rendered
# text itself (rather than each flag's raw rule_key/position_id/
# parameter_values) is deliberate: a `dependency` flag carries neither a
# position_id nor parameter_values at all (its relation/related_rule_key/
# reason all live in ``detail``), so hashing those fields would never
# notice a changed dependency reason. Hashing what the model actually sees
# can't miss that.
secondary_issue_lines = _secondary_issue_lines


def _build_user_message(
    clause_text: str,
    flag: FlagDTO,
    preferred_language: str | None,
    nms_context: str,
    stance_mode: str,
    fallback_positions: list[RulePositionResponse],
    hold_reason: str | None = None,
    *,
    rule: ResolvedRule | None = None,
    context: dict[str, Any] | None = None,
    clause_char_start: int | None = None,
    defined_terms: list[str] | None = None,
    party_role: str | None = None,
    own_role_label: str | None = None,
    counterparty_role_label: str | None = None,
    secondary_issues: list[FlagDTO] | None = None,
) -> str:
    # Task 3.6 / N1: send what S2 actually wrote to flag.detail, not keys it
    # never writes (`explanation`/`detail`) and never a raw `str(dict)` dump
    # (UUIDs, braces) — layer2_content._build_flag always sets `reason`.
    reason = flag.detail.get("reason") or "no detail recorded"
    judgment_note = flag.detail.get("judgment_note")
    quote = _verified_quote(clause_text, flag, clause_char_start)
    limits_line = _effective_limits_line(rule, flag, context)

    parts = [
        "## Clause to revise",
        clause_text,
        "",
        "## Identified issue",
        f"Flag type: {flag.flag_type}",
        f"Severity: {flag.severity}",
        f"Reason: {reason}",
    ]
    if rule is not None and rule.position_summary:
        parts.append(f"Playbook position: {rule.position_summary}")
    if quote:
        parts.append(f'Verified quote: "{quote}"')
    if limits_line:
        parts.append(f"Effective limits:\n{limits_line}")
    if judgment_note:
        parts.append(f"Judgment note: {judgment_note}")
    # Task 5.6 / P2-C + C2: other qualifying flags on this same clause --
    # anchored where they have a quote, detail-only otherwise (a
    # `dependency` flag carries no char_start/char_end). The model resolves
    # these within the same single replacement; it is never asked to
    # produce a second redline for them.
    secondary_lines = _secondary_issue_lines(secondary_issues, clause_text, clause_char_start)
    if secondary_lines:
        parts.append("")
        parts.append(
            "## Other issues on this clause\n"
            "This clause has additional issues beyond the one above. Resolve them "
            "within the same set of edits where you reasonably can, without "
            "losing focus on the primary issue above and without producing a "
            "second redline or a separate set of alternatives for them:\n"
            + "\n".join(secondary_lines)
        )
    parts += [
        "",
        "## Playbook preferred language",
        preferred_language
        if preferred_language
        else "(none — no playbook rule for this clause type)",
        "",
    ]
    # plan §B2 C1: these three sections are mutually exclusive, and the
    # model is told in redline_generate.md to read them that way — a
    # "Hold the preferred position" section here means produce no
    # alternatives at all, never the free-form "of your own" instruction
    # (which only applies when neither section below is present at all,
    # i.e. no rule matched this clause).
    if hold_reason is not None:
        parts.append(
            "## Hold the preferred position\n"
            f"No fallback rung may be offered for this clause "
            f"({_HOLD_REASON_TEXT.get(hold_reason, hold_reason)}). "
            "Produce no alternatives — return an empty `alternatives` list. "
            "Do not invent a concession of your own."
        )
        parts.append("")
    elif fallback_positions:
        parts.append(
            "## Allowed fallback positions, in the order we concede them\n"
            "Produce exactly one alternative per rung below, in this same order. "
            "Adapt wording and defined terms to this contract only — do not change "
            "which position each rung represents, and do not add, drop, reorder or "
            "invent a rung."
        )
        for position in fallback_positions:
            parts.append(
                f"- Rung {position.rung} ({position.label}, {position.zone} zone): "
                f"{position.language}"
            )
        parts.append("")
    # Task 5.3 / N2 (sending terms): the clause's own defined terms, so the
    # model reuses them verbatim rather than inventing or paraphrasing a
    # different spelling. No substitution happens in code -- the model
    # adapts/substitutes itself, per the task's explicit constraint.
    if defined_terms:
        parts.append(
            "## Defined terms in this clause\n"
            "Reuse these exact defined terms in your replacement and alternatives — "
            "do not drop, rename or paraphrase them: " + ", ".join(f'"{t}"' for t in defined_terms)
        )
        parts.append("")
    # Task 5.3 / N3: the playbook's generic vendor/customer language mapped
    # onto this contract's own defined party labels. The model performs any
    # substitution/adaptation itself -- nothing here is a code-level string
    # replace.
    role_lines = _role_mapping_lines(party_role, own_role_label, counterparty_role_label)
    if role_lines:
        parts.append(
            "## Party role mapping\n"
            "The playbook speaks generically; this contract calls each side by its "
            "own defined term. Adapt your replacement and alternatives to use this "
            "contract's own labels yourself:\n" + "\n".join(role_lines)
        )
        parts.append("")
    parts += [
        "## Negotiation context",
        f"Stance: {stance_mode}",
        nms_context,
    ]
    return "\n".join(parts)
