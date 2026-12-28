"""Tests for T-046 deterministic stance filter and NMS context builder."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from app.db.repositories.nms_repo import CounterpartyPattern
from app.schemas.analysis import FlagDTO
from app.services.redline.eligibility import primary_rank
from app.services.redline.stance import build_nms_context, queue_clauses

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _flag(
    clause_id: uuid.UUID | None = None,
    severity: str = "high",
    flag_type: str = "high_risk",
    source: str = "llm",
    zone: str | None = None,
    red_line_id: uuid.UUID | None = None,
    detail: dict | None = None,
    non_negotiable: bool = False,
) -> FlagDTO:
    return FlagDTO(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=clause_id,
        flag_type=flag_type,
        severity=severity,
        source=source,
        char_start=None,
        char_end=None,
        detail=detail or {},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
        zone=zone,
        red_line_id=red_line_id,
        non_negotiable=non_negotiable,
    )


def _pattern(
    accept_rate: float | None = 0.75,
    last_closed_text: str | None = "Mutual indemnification.",
    clause_type: str = "indemnification",
    decided_count: int = 4,
) -> CounterpartyPattern:
    return CounterpartyPattern(
        counterparty_id=uuid.uuid4(),
        clause_type=clause_type,
        accept_rate=accept_rate,
        last_closed_text=last_closed_text,
        decided_count=decided_count,
    )


# ---------------------------------------------------------------------------
# queue_clauses — severity filtering by stance
# ---------------------------------------------------------------------------


def test_light_queues_high_severity_only() -> None:
    flags = [
        _flag(clause_id=uuid.uuid4(), severity="low"),
        _flag(clause_id=uuid.uuid4(), severity="medium"),
        _flag(clause_id=uuid.uuid4(), severity="high"),
    ]
    result = queue_clauses(flags, "light")
    assert len(result) == 1
    assert result[0].severity == "high"


def test_balanced_queues_medium_and_high() -> None:
    cid_med = uuid.uuid4()
    cid_high = uuid.uuid4()
    flags = [
        _flag(clause_id=uuid.uuid4(), severity="low"),
        _flag(clause_id=cid_med, severity="medium"),
        _flag(clause_id=cid_high, severity="high"),
    ]
    result = queue_clauses(flags, "balanced")
    clause_ids = {f.clause_id for f in result}
    assert cid_med in clause_ids
    assert cid_high in clause_ids
    assert len(result) == 2


def test_firm_queues_all_severities() -> None:
    flags = [
        _flag(clause_id=uuid.uuid4(), severity="low"),
        _flag(clause_id=uuid.uuid4(), severity="medium"),
        _flag(clause_id=uuid.uuid4(), severity="high"),
    ]
    result = queue_clauses(flags, "firm")
    assert len(result) == 3


def test_queue_clauses_excludes_null_clause_id() -> None:
    """Missing-clause flags (clause_id=None) are excluded — no text to redline."""
    flags = [
        _flag(clause_id=None, severity="high"),
        _flag(clause_id=uuid.uuid4(), severity="high"),
    ]
    result = queue_clauses(flags, "firm")
    assert len(result) == 1
    assert result[0].clause_id is not None


def test_queue_clauses_deduplicates_per_clause() -> None:
    cid = uuid.uuid4()
    flags = [
        _flag(clause_id=cid, severity="medium"),
        _flag(clause_id=cid, severity="high"),
        _flag(clause_id=cid, severity="low"),
    ]
    result = queue_clauses(flags, "firm")
    assert len(result) == 1


def test_queue_clauses_picks_highest_severity_representative() -> None:
    cid = uuid.uuid4()
    flags = [
        _flag(clause_id=cid, severity="medium"),
        _flag(clause_id=cid, severity="high"),
    ]
    result = queue_clauses(flags, "balanced")
    assert result[0].severity == "high"


def test_queue_clauses_preserves_first_appearance_order() -> None:
    cid1, cid2, cid3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    flags = [
        _flag(clause_id=cid1, severity="high"),
        _flag(clause_id=cid2, severity="medium"),
        _flag(clause_id=cid3, severity="high"),
        _flag(clause_id=cid1, severity="low"),
    ]
    result = queue_clauses(flags, "firm")
    assert [f.clause_id for f in result] == [cid1, cid2, cid3]


def test_queue_clauses_returns_empty_when_no_flags_qualify() -> None:
    flags = [_flag(clause_id=uuid.uuid4(), severity="low")]
    assert queue_clauses(flags, "light") == []


def test_queue_clauses_empty_input() -> None:
    assert queue_clauses([], "balanced") == []


def test_queue_clauses_raises_on_unknown_stance_mode() -> None:
    with pytest.raises(ValueError, match="Unknown stance_mode"):
        queue_clauses([], "aggressive")


# ---------------------------------------------------------------------------
# build_nms_context — deterministic NMS stance context
# ---------------------------------------------------------------------------


def test_build_nms_context_no_pattern_light_mentions_light_approach() -> None:
    ctx = build_nms_context(None, "light")
    assert "light" in ctx.lower() or "minimal" in ctx.lower()


def test_build_nms_context_no_pattern_firm_mentions_firm_approach() -> None:
    ctx = build_nms_context(None, "firm")
    assert "firm" in ctx.lower() or "preferred" in ctx.lower()


def test_build_nms_context_includes_accept_rate_as_percentage() -> None:
    ctx = build_nms_context(_pattern(accept_rate=0.8, last_closed_text=None), "balanced")
    assert "80%" in ctx


def test_build_nms_context_includes_zero_accept_rate() -> None:
    ctx = build_nms_context(_pattern(accept_rate=0.0, last_closed_text=None), "firm")
    assert "0%" in ctx


def test_build_nms_context_includes_last_closed_text() -> None:
    ctx = build_nms_context(
        _pattern(accept_rate=None, last_closed_text="Vendor indemnifies for direct damages."),
        "balanced",
    )
    assert "Vendor indemnifies for direct damages." in ctx


def test_build_nms_context_stance_guidance_differs_by_mode() -> None:
    ctx_firm = build_nms_context(_pattern(), "firm")
    ctx_light = build_nms_context(_pattern(), "light")
    assert ctx_firm != ctx_light


def test_build_nms_context_all_null_fields_returns_no_history_string() -> None:
    ctx_none = build_nms_context(None, "balanced")
    ctx_all_null = build_nms_context(_pattern(accept_rate=None, last_closed_text=None), "balanced")
    assert ctx_none == ctx_all_null


def test_build_nms_context_raises_on_unknown_stance_mode() -> None:
    with pytest.raises(ValueError, match="Unknown stance_mode"):
        build_nms_context(None, "nuclear")


def test_build_nms_context_deterministic_same_input_same_output() -> None:
    pattern = _pattern(accept_rate=0.6, last_closed_text="Standard 30-day notice required.")
    ctx1 = build_nms_context(pattern, "balanced")
    ctx2 = build_nms_context(pattern, "balanced")
    assert ctx1 == ctx2


def test_build_nms_context_limited_history_below_threshold() -> None:
    """decided_count < 3: the rate is withheld, "limited ... history" shown
    instead (task 4.1; counterparty wording as of task 9.4's actor split)."""
    ctx = build_nms_context(
        _pattern(accept_rate=1.0, last_closed_text=None, decided_count=2), "balanced"
    )
    assert "limited" in ctx.lower()
    assert "counterparty" in ctx.lower()
    assert "history" in ctx.lower()
    assert "n=2" in ctx
    assert "100%" not in ctx


def test_build_nms_context_reviewer_limited_history_below_threshold() -> None:
    """Same threshold, reviewer side (task 9.4)."""
    ctx = build_nms_context(
        None,
        "balanced",
        reviewer_pattern=_pattern(accept_rate=1.0, last_closed_text=None, decided_count=2),
    )
    assert "limited history" in ctx.lower()
    assert "n=2" in ctx
    assert "100%" not in ctx


def test_build_nms_context_states_rate_at_threshold() -> None:
    """decided_count == 3 is enough to state the rate (task 4.1: n >= 3)."""
    ctx = build_nms_context(
        _pattern(accept_rate=0.5, last_closed_text=None, decided_count=3), "balanced"
    )
    assert "50%" in ctx
    assert "limited history" not in ctx.lower()


def test_build_nms_context_does_not_claim_counterparty_flexibility() -> None:
    """Task 4.1 (reviewer side) + 9.4 (now labelled, not implicit): the
    wording must not attribute a reviewer-side rate to the counterparty's
    own flexibility — decision_event's reviewer rows record our own
    decisions, not confirmed counterparty behaviour."""
    for mode in ("light", "balanced", "firm"):
        ctx = build_nms_context(None, mode, reviewer_pattern=_pattern(decided_count=4))
        assert "counterparty has shown flexibility" not in ctx
        assert "flexibility" not in ctx.lower()


def test_build_nms_context_rate_wording_attributes_to_our_team() -> None:
    """Reviewer-side rate is explicitly labelled "our team" (task 9.4)."""
    ctx = build_nms_context(
        None,
        "balanced",
        reviewer_pattern=_pattern(accept_rate=0.75, last_closed_text=None, decided_count=4),
    )
    assert "our team" in ctx.lower()


def test_build_nms_context_counterparty_rate_wording_attributes_to_counterparty() -> None:
    """Counterparty-side rate is explicitly labelled "counterparty" (task 9.4),
    the mirror image of the reviewer-side labelling test above."""
    ctx = build_nms_context(
        _pattern(accept_rate=0.75, last_closed_text=None, decided_count=4), "balanced"
    )
    assert "counterparty" in ctx.lower()


def test_build_nms_context_both_sources_labelled_when_both_present() -> None:
    """Task 9.4's D14/P1-F step 2 requirement: when both the counterparty's
    own history and our reviewer's own history exist for the same
    (counterparty, clause_type), the context carries both, each under its
    own label — never merged into one ambiguous number."""
    ctx = build_nms_context(
        _pattern(accept_rate=0.9, last_closed_text="Counterparty's closed text.", decided_count=5),
        "balanced",
        reviewer_pattern=_pattern(
            accept_rate=0.4, last_closed_text="Our closed text.", decided_count=5
        ),
    )
    assert "counterparty" in ctx.lower()
    assert "our team" in ctx.lower()
    assert "90%" in ctx
    assert "40%" in ctx
    assert "Counterparty's closed text." in ctx
    assert "Our closed text." in ctx


def test_build_nms_context_reviewer_pattern_alone_is_no_history_when_empty() -> None:
    """Neither source present -> unchanged "no history" string (back-compat
    with every pre-9.4 caller that never passed reviewer_pattern)."""
    ctx_old_call = build_nms_context(None, "balanced")
    ctx_both_empty = build_nms_context(None, "balanced", reviewer_pattern=None)
    assert ctx_old_call == ctx_both_empty


def test_build_nms_context_full_pattern_contains_all_fields() -> None:
    ctx = build_nms_context(
        _pattern(accept_rate=0.5, last_closed_text="Limitation of liability to 2x fees."),
        "firm",
    )
    assert "50%" in ctx
    assert "Limitation of liability to 2x fees." in ctx


# ---------------------------------------------------------------------------
# queue_clauses — rank hook (C2)
# ---------------------------------------------------------------------------


def test_queue_clauses_default_rank_unchanged_when_rank_omitted() -> None:
    """No `rank` argument -> identical to today's severity-only behaviour."""
    cid = uuid.uuid4()
    flags = [
        _flag(clause_id=cid, severity="medium"),
        _flag(clause_id=cid, severity="high"),
    ]
    result = queue_clauses(flags, "balanced")
    assert result[0].severity == "high"


def test_queue_clauses_rank_hook_block_red_line_beats_red_on_same_clause() -> None:
    cid = uuid.uuid4()
    red_flag = _flag(clause_id=cid, severity="high", zone="red")
    block_flag = _flag(
        clause_id=cid,
        severity="high",
        zone="red",
        red_line_id=uuid.uuid4(),
        detail={"action": "block"},
    )
    # Put the plain red flag first so a naive "first occurrence wins a tie"
    # rule would pick it; the rank hook must still choose the block flag.
    result = queue_clauses([red_flag, block_flag], "firm", rank=primary_rank)
    assert len(result) == 1
    assert result[0] is block_flag


def test_queue_clauses_rank_hook_not_assessed_never_wins_a_severity_tie() -> None:
    cid = uuid.uuid4()
    not_assessed = _flag(clause_id=cid, severity="high", flag_type="not_assessed", zone=None)
    yellow_flag = _flag(clause_id=cid, severity="high", zone="yellow")
    # not_assessed listed first: with the old severity-only tie-break (first
    # occurrence wins) it would have become the primary.
    result = queue_clauses([not_assessed, yellow_flag], "firm", rank=primary_rank)
    assert len(result) == 1
    assert result[0] is yellow_flag


def test_queue_clauses_rank_hook_still_applies_severity_filter_and_collapse() -> None:
    """The rank hook only changes which flag wins per clause, not §6's
    severity filter or one-flag-per-clause collapse."""
    cid = uuid.uuid4()
    low_flag = _flag(clause_id=cid, severity="low", zone="red", red_line_id=uuid.uuid4())
    high_flag = _flag(clause_id=cid, severity="high", zone="yellow")
    # "light" admits high severity only, so even though low_flag would
    # out-rank high_flag by category, it never enters the eligible set.
    result = queue_clauses([low_flag, high_flag], "light", rank=primary_rank)
    assert len(result) == 1
    assert result[0] is high_flag
