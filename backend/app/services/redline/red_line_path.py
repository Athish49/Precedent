"""Deterministic redline path for ungoverned red-line flags (C10 / task 3.4).

A red-line flag with no `rule_key` (`layer1_structural._red_line_flag`'s
global/playbook scope, or `layer2_content._global_red_line_flags`'
contract-wide semantic red lines) is not a playbook-ladder deviation — it
is prohibited language. Its "redline" is mechanical: strike the sentence
containing `flag.detail["matched_text"]`, or replace it with the flag's own
rule's rung-0 language when that rule is actually known (never when it
isn't — inventing acceptable wording for an unidentified rule would be a
guess, and plan §0 item 10's fail-safe direction says hold, not guess).
This never calls the LLM gateway.

A rule-scoped red-line flag (`flag.rule_key` set) does not come through
here at all — `generate.generate_for_flags` keeps it on the normal
ladder/LLM path, since `routing.rule_for_flag` already resolves its rule
correctly and it has a real fallback ladder to offer.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.core.llm.schemas.redline import RedlineOut
from app.schemas.analysis import FlagDTO
from app.schemas.playbook import ResolvedRule
from app.services.contract_analysis import match_text
from app.services.redline import ladder

# red_line.action values (app/db/models/playbook.py's RedLine.action, free
# text): "block" can never be repaired by alternate wording — the matched
# language is struck outright. Anything else (e.g. "escalate") may be
# replaced with the rule's own rung-0 language when a rule is known. An
# unrecognized/missing action fails safe to "block" (strike only).
_BLOCK_ACTION = "block"

# Sentence boundaries a struck/replaced span is expanded to.
_SENTENCE_END_RE = re.compile(r"[.;\n]")


@dataclass(frozen=True)
class Skip:
    """This flag cannot be deterministically redlined; record *reason* in
    ``GenerateResult.skipped`` instead."""

    reason: str


def _sentence_span(clause_text: str, match_start: int, match_end: int) -> tuple[int, int]:
    """Expand ``[match_start, match_end)`` to the full sentence it falls in.

    ``start`` lands right after the previous sentence terminator (so it
    includes the separating whitespace, which a strike then removes
    cleanly); ``end`` lands right after this sentence's own terminator, or
    at the end of the text if there is none.
    """
    start = 0
    for m in _SENTENCE_END_RE.finditer(clause_text, 0, match_start):
        start = m.end()
    end_match = _SENTENCE_END_RE.search(clause_text, match_end)
    end = end_match.end() if end_match else len(clause_text)
    return start, end


def match_span(clause_text: str | None, flag: FlagDTO) -> tuple[int, int] | None:
    """Clause-relative ``[start, end)`` of the sentence containing
    ``flag.detail["matched_text"]``, or ``None`` if it can't be located.

    The caller uses this to anchor ``render.render``'s interference check
    to the actual struck/replaced span (the whole sentence), which is wider
    than the narrow matched-phrase span Layer 1/2 recorded as the flag's
    own ``char_start``/``char_end``.
    """
    if not clause_text:
        return None
    matched_text = (flag.detail or {}).get("matched_text")
    if not matched_text:
        return None
    match = match_text.find_quote(clause_text, matched_text)
    if match is None:
        return None
    return _sentence_span(clause_text, match.start, match.end)


def build(clause_text: str | None, flag: FlagDTO, rule: ResolvedRule | None) -> RedlineOut | Skip:
    """Deterministic redline for an ungoverned red-line flag.

    Returns ``Skip("semantic_red_line_no_clause")`` when ``clause_text`` is
    missing or ``flag.detail["matched_text"]`` can't be located in it — a
    contract-wide semantic red line (``layer2_content._global_red_line_flags``)
    whose quote was never anchored to any one clause.
    """
    span = match_span(clause_text, flag)
    if span is None:
        return Skip("semantic_red_line_no_clause")

    start, end = span
    detail = flag.detail or {}
    action = detail.get("action") or _BLOCK_ACTION
    red_line_key = detail.get("red_line_key")

    rung0 = ladder.rung0_language(rule)
    prefix = clause_text[:start]

    if action != _BLOCK_ACTION and rung0:
        lead_space = " " if prefix else ""
        replacement_text = prefix + lead_space + rung0.strip() + clause_text[end:]
        redline_action = "replace"
    else:
        replacement_text = prefix + clause_text[end:]
        redline_action = "strike"

    explanation = (
        f"Matched red line '{red_line_key}': {redline_action} the offending sentence."
        if red_line_key
        else f"Matched red line: {redline_action} the offending sentence."
    )

    return RedlineOut(
        replacement_text=replacement_text,
        alternatives=[],
        explanation=explanation,
        counterparty_comment="",
    )
