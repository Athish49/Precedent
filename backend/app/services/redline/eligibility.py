"""C2: deterministic eligibility filter and primary-flag ranking for S3 redlining.

``stance.queue_clauses`` used to admit every flag whose severity cleared the
stance threshold, including flag types that were never meant to reach
redline generation: ``not_assessed`` (no assessment ran), ``unverified_missing``
(an LLM-guessed missing clause nobody confirmed), ``needs_judgment`` (routed to
a human instead of auto-redlined), a flag the exception-approval flow already
annotated ``detail["pre_approved"]`` (plan §0 item 10 would otherwise redline
something a human already accepted), and ``dependency`` flags (a secondary
issue of another flag, never redlined on its own). It also picked the
per-clause primary by severity alone, so on a severity tie a
``not_assessed`` flag could out-rank a real red-line hit. ``classify``
removes the former from the generation path and ``primary_rank`` fixes the
latter (plan §B2 collision C2).

Task 5.6 / P2-C + C2: ``classify``'s ``secondary`` list (every ``dependency``
flag, screened for ``pre_approved``/``needs_judgment`` first) is no longer
unconsumed -- ``generate_for_flags`` groups it (and every other eligible
flag that lost the primary pick) by clause and sends it to
``llm_call.generate_redline`` as an additional anchored issue for the one
redline on that clause to resolve, recording it in that redline's
``rationale.addressed_flag_ids`` and (when its own rule resolves) one more
``pending`` decision_event (``persist.py``).
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories import nms_repo
from app.schemas.analysis import FlagDTO
from app.schemas.playbook import ResolvedRule

# flag_type values that are never eligible for redline generation, with the
# skip reason recorded verbatim (plan §0 item 10: record a reason rather
# than silently dropping the flag).
_SKIP_FLAG_TYPE_REASONS: dict[str, str] = {
    "not_assessed": "not_assessed",
    "unverified_missing": "unverified_missing",
}

# primary_rank's category order, low to high; queue_clauses's rank hook picks
# the highest-ranked flag per clause as the primary.
_CATEGORY_RANK: dict[str, int] = {
    "ungoverned": 0,
    "yellow": 1,
    "red": 2,
    "red_line": 3,
    "non_negotiable": 4,
    "block_red_line": 5,
}

# Severity only breaks a tie within the same category — two flags on one
# clause in the same category (e.g. both "yellow") still prefer the more
# severe one, matching stance.py's pre-C2 severity-only behaviour for that
# case.
_SEVERITY_RANK: dict[str, int] = {"low": 1, "medium": 2, "high": 3}


def classify(
    flags: list[FlagDTO],
) -> tuple[list[FlagDTO], list[FlagDTO], list[dict]]:
    """Split *flags* into ``(eligible, secondary, skipped)``.

    - ``detail["pre_approved"]`` or ``needs_judgment`` -> ``skipped`` with
      a matching reason, checked *before* the ``dependency`` routing below
      -- a `dependency` flag always carries ``zone == "yellow"`` and a
      ``rule_key`` (``dependencies.py``'s own ``_dependency_flag``), which
      is exactly the shape ``exceptions.py``'s exception-reuse pass
      annotates ``pre_approved`` on, regardless of ``flag_type``. A human
      already accepted that exact deviation; it must never reach the model
      as a secondary issue or get recorded as "addressed" either (plan §0
      item 10's fail-safe direction).
    - ``flag_type == "dependency"`` -> ``secondary`` (task 5.6 / P2-C + C2:
      these reach the model as additional anchored issues on the primary
      flag's one redline, and are recorded in its
      ``rationale.addressed_flag_ids`` -- see
      ``generate_for_flags``/``llm_call.generate_redline``).
    - ``flag_type == "missing"`` -> ``skipped`` with reason
      ``"insertion_disabled"`` (N6: clause insertion is deliberately off).
    - ``flag_type`` in ``{"not_assessed", "unverified_missing"}`` ->
      ``skipped`` with a matching reason.
    - Everything else (including red-line flags, which 3.4 routes
      specially further downstream) -> ``eligible``.

    Each ``skipped`` entry is ``{"flag_id": str, "reason": str}``, matching
    the shape ``generate_for_flags`` already uses for ``"clause_missing"``.
    """
    eligible: list[FlagDTO] = []
    secondary: list[FlagDTO] = []
    skipped: list[dict] = []

    for flag in flags:
        # Checked before the `dependency` routing below (see docstring):
        # pre_approved/needs_judgment apply regardless of flag_type, and a
        # dependency flag is exactly the shape the exception-reuse pass
        # can mark pre_approved.
        if (flag.detail or {}).get("pre_approved"):
            skipped.append({"flag_id": str(flag.id), "reason": "pre_approved"})
            continue
        if flag.needs_judgment:
            skipped.append({"flag_id": str(flag.id), "reason": "needs_judgment"})
            continue
        if flag.flag_type == "dependency":
            secondary.append(flag)
            continue
        if flag.flag_type == "missing":
            skipped.append({"flag_id": str(flag.id), "reason": "insertion_disabled"})
            continue
        skip_reason = _SKIP_FLAG_TYPE_REASONS.get(flag.flag_type)
        if skip_reason is not None:
            skipped.append({"flag_id": str(flag.id), "reason": skip_reason})
            continue
        eligible.append(flag)

    return eligible, secondary, skipped


def firm_stance_green_skip(
    flag: FlagDTO,
    stance_mode: str,
    rule: ResolvedRule | None,
    offered: list,
) -> bool:
    """Plan §B2 C3: under firm stance, a green flag with nothing better to
    offer than its own matched rung is skipped rather than redlined.

    Firm is the only stance that queues green flags at all (``stance.py``'s
    severity thresholds admit low severity — typically green zone — only
    under ``firm``). Holding the preferred position via an LLM call makes
    sense when there is a real negotiating position to defend; a green flag
    whose ladder (``ladder.select_offered_positions(...).offered``) is
    already empty has nothing to defend, so redlining it at all would be
    wasted work for no negotiation value. ``generate_for_flags`` records the
    skip as ``{"reason": "no_better_rung"}`` and never calls the LLM for it.

    Task 6.1 / plan D3 adds the one exception to this rule: see
    ``counterparty_accepted_rung0`` below, awaited by the caller only when
    this function says to skip.
    """
    return stance_mode == "firm" and flag.zone == "green" and rule is not None and not offered


async def counterparty_accepted_rung0(
    session: AsyncSession, counterparty_id: uuid.UUID | None, rule_key: str | None
) -> bool:
    """D3 hook (plan §B2 D3): has this counterparty already accepted the
    preferred (rung 0) position for *rule_key* before? When true, a firm
    green flag with nothing better to offer than its own matched rung is
    NOT skipped (``generate_for_flags`` awaits this only when
    ``firm_stance_green_skip`` says to skip) — there is still negotiating
    value in re-asserting a position the counterparty has already agreed
    to elsewhere.

    Wired (task 9.4) to ``nms_repo.counterparty_accepted_rung0``, which
    queries ``decision_event`` for an ``actor='counterparty'`` row with
    ``outcome='accepted'`` and ``position_offered='preferred'`` for this
    exact ``rule_key``/``counterparty_id`` pair. Until task 9.3's trigger
    (``response_runner.py``) has written at least one such row for a given
    counterparty/rule, this correctly keeps returning ``False`` -- the
    fail-safe direction task 6.1 originally hard-coded here is now the
    query's natural behaviour on an empty result instead of a stub.
    """
    return await nms_repo.counterparty_accepted_rung0(session, counterparty_id, rule_key)


def _category(flag: FlagDTO) -> str:
    """The primary_rank category *flag* falls into (see module docstring order)."""
    detail = flag.detail or {}
    if flag.red_line_id is not None and detail.get("action") == "block":
        return "block_red_line"
    if flag.non_negotiable:
        return "non_negotiable"
    if flag.red_line_id is not None:
        return "red_line"
    if flag.zone == "red":
        return "red"
    if flag.zone == "yellow":
        return "yellow"
    return "ungoverned"


def primary_rank(flag: FlagDTO) -> tuple[int, int, str]:
    """Rank key for choosing a clause's primary flag.

    Order (lowest to highest): ungoverned < yellow < red < red line <
    non-negotiable < block red line. Within the same category, higher
    severity wins. Any remaining tie breaks on ``flag.id`` so the result is
    deterministic rather than depending on input order.
    """
    return (
        _CATEGORY_RANK[_category(flag)],
        _SEVERITY_RANK.get(flag.severity, 0),
        str(flag.id),
    )
