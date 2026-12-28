"""Deterministic stance-mode filter and NMS context builder for S3 redline generation.

Stance semantics (business rule — no doc source defines per-severity thresholds,
so these are baked in as authoritative constants):
  light    → redline high-severity flags only (minimal intervention)
  balanced → redline medium + high severity flags
  firm     → redline all flagged clauses (low + medium + high)
"""

from __future__ import annotations

import uuid
from collections.abc import Callable

from app.db.repositories.nms_repo import CounterpartyPattern
from app.schemas.analysis import FlagDTO

# Severity sets per stance mode.
_STANCE_SEVERITIES: dict[str, frozenset[str]] = {
    "light": frozenset({"high"}),
    "balanced": frozenset({"medium", "high"}),
    "firm": frozenset({"low", "medium", "high"}),
}

_SEVERITY_RANK: dict[str, int] = {"low": 1, "medium": 2, "high": 3}

# Injected at the end of every non-empty NMS context string.
_STANCE_GUIDANCE: dict[str, str] = {
    "light": (
        "Apply minimal revisions; accept counterparty language unless it creates clear legal risk."
    ),
    "balanced": ("Target a balanced outcome between playbook preference and risk."),
    "firm": (
        "Maintain the preferred playbook position; "
        "do not accept deviations without escalation."
    ),
}

# Returned when there is no prior history (pattern is None or both fields are None).
_NO_HISTORY_CONTEXT: dict[str, str] = {
    "light": (
        "No prior negotiation history with this counterparty for this clause type. "
        "Apply light-touch revisions."
    ),
    "balanced": (
        "No prior negotiation history with this counterparty for this clause type. "
        "Apply balanced revisions."
    ),
    "firm": (
        "No prior negotiation history with this counterparty for this clause type. "
        "Maintain firm preferred position."
    ),
}


def queue_clauses(
    flags: list[FlagDTO],
    stance_mode: str,
    rank: Callable[[FlagDTO], object] | None = None,
) -> list[FlagDTO]:
    """Return one representative flag per clause that clears the stance severity threshold.

    The representative is chosen by *rank* (highest wins); an exact tie on
    *rank* preserves the original list order (the first flag seen for that
    clause keeps it). ``rank`` defaults to ``None``, which keeps this
    function's original severity-only ranking so every existing caller and
    test is unaffected. Pass ``eligibility.primary_rank`` (plan §B2 C2) to
    rank block-red-line > non-negotiable > red-line > red > yellow >
    ungoverned (with severity as its own tiebreak) instead of by severity
    alone. Flags with ``clause_id=None`` (missing-clause flags) are
    excluded — no existing text to redline.

    Raises ``ValueError`` for unrecognised ``stance_mode`` values.
    """
    allowed = _STANCE_SEVERITIES.get(stance_mode)
    if allowed is None:
        raise ValueError(
            f"Unknown stance_mode {stance_mode!r}; expected light|balanced|firm"
        )

    eligible = [f for f in flags if f.clause_id is not None and f.severity in allowed]

    best: dict[uuid.UUID, FlagDTO] = {}
    for flag in eligible:
        cid: uuid.UUID = flag.clause_id  # type: ignore[assignment]  # clause_id is not None here
        existing = best.get(cid)
        if existing is None:
            best[cid] = flag
        elif rank is not None:
            if rank(flag) > rank(existing):  # type: ignore[operator]
                best[cid] = flag
        elif _SEVERITY_RANK.get(flag.severity, 0) > _SEVERITY_RANK.get(existing.severity, 0):
            best[cid] = flag

    seen: set[uuid.UUID] = set()
    result: list[FlagDTO] = []
    for flag in eligible:
        cid = flag.clause_id  # type: ignore[assignment]
        if cid not in seen:
            seen.add(cid)
            result.append(best[cid])

    return result


def _has_history(pattern: CounterpartyPattern | None) -> bool:
    return pattern is not None and (
        pattern.accept_rate is not None or pattern.last_closed_text is not None
    )


def build_nms_context(
    pattern: CounterpartyPattern | None,
    stance_mode: str,
    reviewer_pattern: CounterpartyPattern | None = None,
) -> str:
    """Return a deterministic NMS context string for injection into the T-047 LLM prompt.

    Describes historical negotiation outcomes with this counterparty for this
    clause type, framed relative to the current stance, labelling each
    source it draws on (task 9.4; plan P1-F step 2) so the model is never
    told whose history a number comes from unless it is told correctly:

    * *pattern* — the counterparty's OWN response history for this clause
      type (``nms_repo.get_counterparty_pattern``, ``counterparty_pattern``
      view, ``actor='counterparty'`` since migration 037). Labelled
      "Counterparty" below.
    * *reviewer_pattern* — OUR team's own accept/reject log for this clause
      type (``nms_repo.get_reviewer_pattern``, ``reviewer_pattern`` view,
      ``actor='reviewer'``). Labelled "Our team" below. Optional and
      defaults to ``None`` so every pre-9.4 caller that only ever fetched
      one pattern keeps working unchanged — it simply gets a context
      string with only the counterparty label populated.

    Either, both or neither may carry history; when neither does, the
    stance-specific "no prior negotiation history" string is returned
    unchanged from before this task. Each source states a rate only when
    its own sample is large enough to be informative (``decided_count >=
    3``), independently of the other source's sample size.

    Raises ``ValueError`` for unrecognised ``stance_mode`` values.
    """
    if stance_mode not in _STANCE_SEVERITIES:
        raise ValueError(
            f"Unknown stance_mode {stance_mode!r}; expected light|balanced|firm"
        )

    counterparty_has_history = _has_history(pattern)
    reviewer_has_history = _has_history(reviewer_pattern)

    if not counterparty_has_history and not reviewer_has_history:
        return _NO_HISTORY_CONTEXT[stance_mode]

    parts: list[str] = []

    if counterparty_has_history:
        assert pattern is not None  # for type-checkers; guarded by _has_history above
        if pattern.accept_rate is not None and pattern.decided_count >= 3:
            pct = round(pattern.accept_rate * 100)
            accepted = round(pattern.accept_rate * pattern.decided_count)
            parts.append(
                f"Counterparty history: accepted {accepted} of {pattern.decided_count} "
                f"proposed redlines for this clause type ({pct}%)."
            )
        elif pattern.accept_rate is not None:
            parts.append(
                f"Limited counterparty history (n={pattern.decided_count}) for this clause type."
            )
        if pattern.last_closed_text:
            parts.append(f'Counterparty last agreed to: "{pattern.last_closed_text}".')

    if reviewer_has_history:
        assert reviewer_pattern is not None  # for type-checkers; guarded above
        # This rate is OUR team's historical accept/reject behaviour on this
        # clause type (decision_event rows with actor='reviewer') — never
        # frame it as the counterparty's flexibility (task 4.1's original
        # caution, preserved here now that the two sources are explicit).
        if reviewer_pattern.accept_rate is not None and reviewer_pattern.decided_count >= 3:
            pct = round(reviewer_pattern.accept_rate * 100)
            accepted = round(reviewer_pattern.accept_rate * reviewer_pattern.decided_count)
            parts.append(
                f"Our team accepted {accepted} of {reviewer_pattern.decided_count} proposed "
                f"redlines for this clause type ({pct}%)."
            )
        elif reviewer_pattern.accept_rate is not None:
            parts.append(
                f"Limited history (n={reviewer_pattern.decided_count}) for this clause type."
            )
        if reviewer_pattern.last_closed_text:
            parts.append(
                f'Our team\'s last closed language: "{reviewer_pattern.last_closed_text}".'
            )

    parts.append(_STANCE_GUIDANCE[stance_mode])

    return " ".join(parts)
