"""Tests for the record-once/replay-many harness (task 6.2;
``contract_analysis_implementation.md``).

Each replay test loads a hand-authored recording, runs it through the real
``_build_extracted_clause`` + ``evaluate_finding`` path, and asserts the
resulting zone/rung/red-line key -- no live model call, ever.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest

from app.services.contract_analysis.evaluator import evaluate_finding
from app.services.contract_analysis.layer2_content import _build_extracted_clause
from tests.replay_harness import (
    FIXTURES_DIR,
    PROMPT_VERSION,
    StaleRecordingError,
    load_recording,
)


def _position(
    label: str, kind: str, rung: int | None = None, zone: str = "yellow"
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        rule_id=uuid.uuid4(),
        kind=kind,
        rung=rung,
        label=label,
        language="...",
        summary=None,
        zone=zone,
        approver_role_id=None,
        conditions=None,
        give_get=None,
        internal_note=None,
    )


def _red_line(key: str, condition_type: str = "semantic", action: str = "block") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        scope="rule",
        rule_id=uuid.uuid4(),
        playbook_id=None,
        key=key,
        description="A red line",
        condition_type=condition_type,
        condition={},
        action=action,
        approver_role_id=None,
        rationale=None,
    )


def _rule(
    rule_key: str,
    *,
    positions=None,
    red_lines=None,
    parameters=None,
    default_zone: str = "red",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        playbook_id=uuid.uuid4(),
        playbook_version_id=uuid.uuid4(),
        clause_type="limitation_of_liability",
        issue_id=None,
        rule_key=rule_key,
        title="Test rule",
        position_summary=None,
        risk_rationale=None,
        required=True,
        negotiable=True,
        risk_weight=8.0,
        default_zone=default_zone,
        needs_human_judgment=False,
        judgment_note=None,
        applies_when=None,
        detection_guidance=None,
        source_ref=None,
        authored_by=None,
        approved_by=None,
        last_reviewed_at=None,
        positions=positions or [],
        parameters=parameters or [],
        red_lines=red_lines or [],
        objections=[],
        dependencies=[],
        test_cases=[],
        source_playbook_id=uuid.uuid4(),
        source_playbook_name="Halcyon Baseline",
        source_version="1.0",
    )


def test_cap_amount_fallback_replays_to_yellow_rung_2() -> None:
    extraction = load_recording("cap_amount_fallback")
    rule = _rule(
        "limitation_of_liability.cap_amount",
        positions=[_position("12x fees fallback", "fallback", rung=2, zone="yellow")],
    )
    extracted, _verification = _build_extracted_clause(
        rule, extraction, "liability shall not exceed twelve times the fees paid"
    )
    result = evaluate_finding(rule, extracted, {})

    assert result.zone == "yellow"
    assert result.position is not None
    assert result.position.rung == 2
    assert result.red_line is None


def test_indemnity_no_cap_carveout_replays_to_red_line() -> None:
    extraction = load_recording("indemnity_no_cap_carveout")
    rule = _rule(
        "indemnification.ip_carveout",
        red_lines=[_red_line("no_cap_carveout")],
    )
    extracted, _verification = _build_extracted_clause(
        rule,
        extraction,
        "Vendor's indemnification obligations shall not be subject to any cap on liability",
    )
    result = evaluate_finding(rule, extracted, {})

    assert result.zone == "red"
    assert result.red_line is not None
    assert result.red_line.key == "no_cap_carveout"


def test_missing_recording_raises_file_not_found() -> None:
    with pytest.raises(FileNotFoundError):
        load_recording("does_not_exist")


def test_stale_prompt_version_raises(tmp_path, monkeypatch) -> None:
    """A recording captured under a different prompt_version must fail
    loudly, not replay silently against output it was never validated
    for -- this is what makes 'bump PROMPT_VERSION without re-recording'
    an error instead of a silent pass."""
    import tests.replay_harness as harness

    stale_dir = tmp_path / "s2_replay"
    stale_dir.mkdir()
    stale_path = stale_dir / "stale_case.json"
    stale_path.write_text(
        json.dumps(
            {
                "case_id": "stale_case",
                "prompt_version": "v0-older-than-current",
                "source": "test fixture for staleness check",
                "extraction": {
                    "rule_key": "x.y",
                    "position": {"match_kind": "none"},
                    "parameters": [],
                    "red_lines": [],
                },
            }
        )
    )
    monkeypatch.setattr(harness, "FIXTURES_DIR", stale_dir)

    with pytest.raises(StaleRecordingError):
        harness.load_recording("stale_case")


def test_real_fixtures_are_captured_under_current_prompt_version() -> None:
    """Guards against a fixture being hand-edited to a version that no
    longer matches PROMPT_VERSION without anyone noticing."""
    fixture_files = sorted(FIXTURES_DIR.glob("*.json"))
    assert fixture_files, "expected at least one recorded fixture"
    for path in fixture_files:
        data = json.loads(path.read_text())
        assert data["prompt_version"] == PROMPT_VERSION, path
