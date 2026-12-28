"""Tests for ``eligibility.firm_stance_green_skip`` (plan §B2 C3, task 3.3).

A new file rather than an addition to ``test_eligibility.py``: that file is
owned by task 3.2 (C2's ``classify``/``primary_rank``), and this task owns
only the firm-stance green skip addition to ``eligibility.py`` itself.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

from app.schemas.analysis import FlagDTO
from app.services.redline.eligibility import firm_stance_green_skip


def _flag(
    flag_type: str = "high_risk",
    severity: str = "low",
    zone: str | None = None,
) -> FlagDTO:
    return FlagDTO(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=uuid.uuid4(),
        flag_type=flag_type,
        severity=severity,
        source="llm",
        char_start=None,
        char_end=None,
        detail={},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
        zone=zone,
    )


def _rule() -> SimpleNamespace:
    """A stand-in ResolvedRule — firm_stance_green_skip only checks `rule is
    not None`, never any of its fields."""
    return SimpleNamespace()


def test_skips_green_flag_under_firm_stance_with_nothing_offered() -> None:
    flag = _flag(zone="green")
    assert firm_stance_green_skip(flag, "firm", _rule(), []) is True


def test_does_not_skip_when_something_is_offered() -> None:
    flag = _flag(zone="green")
    assert firm_stance_green_skip(flag, "firm", _rule(), [object()]) is False


def test_does_not_skip_non_green_zone() -> None:
    flag = _flag(zone="yellow")
    assert firm_stance_green_skip(flag, "firm", _rule(), []) is False


def test_does_not_skip_under_balanced_or_light_stance() -> None:
    flag = _flag(zone="green")
    assert firm_stance_green_skip(flag, "balanced", _rule(), []) is False
    assert firm_stance_green_skip(flag, "light", _rule(), []) is False


def test_does_not_skip_when_no_rule_matched() -> None:
    """A green zone implies a rule matched in practice, but the function is
    defensive: with rule=None there's nothing to "hold the preferred
    position" on, so it never claims a skip here."""
    flag = _flag(zone="green")
    assert firm_stance_green_skip(flag, "firm", None, []) is False


def test_does_not_skip_when_zone_is_none() -> None:
    flag = _flag(zone=None)
    assert firm_stance_green_skip(flag, "firm", _rule(), []) is False
