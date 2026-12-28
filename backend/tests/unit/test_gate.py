"""Tests for the three-zone gate (task 4.5; app/workflows/gate.py).

Rewritten per playbook_implementation.md task 4.5 item 7: the old suite fed
``evaluate_gate`` risk scores between 0.1 and 0.7 against raw-score
thresholds (0.4 / 0.7) that ``app/services/contract_analysis/scoring.py``
never actually produces (``playbook_status.md`` defect #2: "tests pass on a
scale the scorer never produces"). The gate now decides from the worst zone
among the contract's flags (``playbook_plan.md`` section 5.3), so these
tests drive it with ``FlagDTO.zone`` values ("green"/"yellow"/"red"/None)
instead.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from app.db.models.analysis import Flag as FlagModel
from app.db.models.exception import PlaybookException
from app.db.models.redline import Redline
from app.schemas.analysis import AnalysisResult, FlagDTO, RiskDTO
from app.schemas.redline import RedlineDTO
from app.services.redline import operations
from app.workflows.gate import GateResult, evaluate_gate
from app.workflows.review_pipeline import PipelineResult

_MODULE = "app.workflows.gate"
# Task 3.13 moved the approver-resolution chain (and its own
# authority_repo/playbook_repo references) into
# app.services.approvals.resolver, so these two repos are patched at their
# new home rather than on the gate module, which no longer imports them.
_RESOLVER_MODULE = "app.services.approvals.resolver"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_flag(
    severity: str = "medium",
    zone: str | None = None,
    position_id: uuid.UUID | None = None,
    red_line_id: uuid.UUID | None = None,
    matched_rule_id: uuid.UUID | None = None,
    clause_type: str = "indemnification",
    rule_key: str | None = None,
    clause_key: uuid.UUID | None = None,
    parameter_values: dict | None = None,
    detail: dict | None = None,
    flag_id: uuid.UUID | None = None,
) -> FlagDTO:
    return FlagDTO(
        id=flag_id or uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=uuid.uuid4(),
        flag_type="deviation",
        severity=severity,
        source="llm",
        # Non-zero, clause-relative-looking offsets (task 2.1): these are
        # whole-contract offsets in the real schema, and the gate itself
        # never rebases them -- it only reads rationale["interference_detected"]
        # -- so an offset-0 fixture would hide a rebase bug elsewhere.
        char_start=5000,
        char_end=5010,
        detail=detail if detail is not None else {"clause_type": clause_type},
        matched_rule_id=matched_rule_id,
        created_at=datetime.now(UTC),
        rule_key=rule_key,
        zone=zone,
        position_id=position_id,
        red_line_id=red_line_id,
        clause_key=clause_key,
        parameter_values=parameter_values,
    )


def _make_redline_dto(
    rationale: dict | None = None, flag_id: uuid.UUID | None = None
) -> RedlineDTO:
    return RedlineDTO(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=uuid.uuid4(),
        flag_id=flag_id if flag_id is not None else uuid.uuid4(),
        stance_mode="balanced",
        position="preferred",
        replacement_text="text",
        tracked_changes=[],
        alternatives=[],
        explanation="expl",
        counterparty_comment="comment",
        rationale=rationale or {},
        status="proposed",
        created_at=datetime.now(UTC),
    )


def _make_pipeline(
    flags: list[FlagDTO] | None = None,
    redlines: list[RedlineDTO] | None = None,
    pinned_version_ids: list[uuid.UUID] | None = None,
    review_run_id: uuid.UUID | None = None,
) -> PipelineResult:
    contract_id = uuid.uuid4()
    risk = RiskDTO(score=0.0, max_clause_severity=None, weights_version="v2", max_zone=None)
    return PipelineResult(
        contract_id=contract_id,
        analysis=AnalysisResult(flags=flags or [], risk=risk),
        redlines=redlines or [],
        stance_mode="balanced",
        review_run_id=review_run_id or uuid.uuid4(),
        pinned_version_ids=pinned_version_ids or [],
    )


def _make_run() -> MagicMock:
    run = MagicMock()
    run.id = uuid.uuid4()
    run.playbook_version_ids = None
    return run


def _none(*_args, **_kwargs):
    return None


async def _run_gate(
    pipeline: PipelineResult,
    *,
    run: MagicMock | None = None,
    contract: MagicMock | None = None,
    escalation_policies: list | None = None,
    get_rule=None,
    get_rule_position=None,
    get_red_line=None,
    get_approver_role=None,
    get_approver_role_by_key=None,
    exception_repo_double=None,
) -> tuple[GateResult, MagicMock]:
    """Run evaluate_gate with every repo it touches mocked.

    Returns ``(result, mock_review_run_repo)`` — the latter so tests can
    inspect the run object ``evaluate_gate`` fetched and mutated (e.g. the
    ``ReviewRun.playbook_version_ids`` it set before persisting). Task 4.4:
    ``evaluate_gate`` no longer creates the row — it fetches the one
    ``run_pipeline`` already created (by ``pipeline.review_run_id``), so the
    mock run's id is pinned to that to keep the fixture internally consistent.
    """
    session = AsyncMock()
    run = run or _make_run()
    run.id = pipeline.review_run_id

    mock_review_run_repo = MagicMock()
    mock_review_run_repo.get_review_run = AsyncMock(return_value=run)
    mock_review_run_repo.complete_review_run = AsyncMock(return_value=run)

    mock_contract_repo = MagicMock()
    mock_contract_repo.get_contract = AsyncMock(return_value=contract)

    mock_authority_repo = MagicMock()
    mock_authority_repo.list_escalation_policies = AsyncMock(
        return_value=escalation_policies or []
    )
    mock_authority_repo.get_approver_role = AsyncMock(side_effect=get_approver_role or _none)
    mock_authority_repo.get_approver_role_by_key = AsyncMock(
        side_effect=get_approver_role_by_key or _none
    )

    mock_playbook_repo = MagicMock()
    mock_playbook_repo.get_rule = AsyncMock(side_effect=get_rule or _none)
    mock_playbook_repo.get_rule_position = AsyncMock(side_effect=get_rule_position or _none)
    mock_playbook_repo.get_red_line = AsyncMock(side_effect=get_red_line or _none)

    if exception_repo_double is not None:
        mock_exception_repo = exception_repo_double
    else:
        mock_exception_repo = MagicMock()

        async def _create_exception(_session, exception):
            return exception

        mock_exception_repo.create_exception = AsyncMock(side_effect=_create_exception)
        # Task 8.5: _create_approval_requests now looks up/materialises an
        # open row ahead of every insert. The default fixture has no
        # pre-existing rows at all, so "nothing open yet" is the right
        # default for both.
        mock_exception_repo.get_open_exception_by_dedup_key = AsyncMock(return_value=None)
        mock_exception_repo.materialize_expired_exceptions = AsyncMock(return_value=0)

    with (
        patch(f"{_MODULE}.review_run_repo", mock_review_run_repo),
        patch(f"{_MODULE}.contract_repo", mock_contract_repo),
        patch(f"{_MODULE}.playbook_repo", mock_playbook_repo),
        patch(f"{_RESOLVER_MODULE}.authority_repo", mock_authority_repo),
        patch(f"{_RESOLVER_MODULE}.playbook_repo", mock_playbook_repo),
        patch(f"{_MODULE}.exception_repo", mock_exception_repo),
    ):
        result = await evaluate_gate(session, pipeline)

    return result, mock_review_run_repo, mock_exception_repo


# ---------------------------------------------------------------------------
# None / green zone -> auto_applied
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auto_applied_when_no_flags():
    pipeline = _make_pipeline(flags=[])
    result, mock_repo, _ = await _run_gate(pipeline)

    assert isinstance(result, GateResult)
    assert result.gate_decision == "auto_applied"
    assert result.gate_reason["worst_zone"] is None
    assert result.gate_reason["quality_failure"] is False
    mock_repo.complete_review_run.assert_called_once()


@pytest.mark.asyncio
async def test_auto_applied_when_flags_have_no_zone():
    """Flags that never went through the evaluator (e.g. a vagueness flag
    with no rule binding) must not force routing."""
    pipeline = _make_pipeline(flags=[_make_flag(zone=None), _make_flag(zone=None)])
    result, _, _exc_repo = await _run_gate(pipeline)
    assert result.gate_decision == "auto_applied"


@pytest.mark.asyncio
async def test_green_only_contract_auto_applies():
    """A contract whose worst finding is a green-zone fallback still
    auto-applies — green never needs an approver (playbook_plan.md section
    5.3's gate table: 'None or green -> auto_applied')."""
    pipeline = _make_pipeline(
        flags=[_make_flag(severity="low", zone="green"), _make_flag(severity="low", zone="green")]
    )
    result, mock_repo, _ = await _run_gate(pipeline)

    assert result.gate_decision == "auto_applied"
    assert result.gate_reason["worst_zone"] == "green"
    # Green never needs an approver, so the gate must not have reached any
    # approver-resolution repo call.
    mock_repo.get_review_run.assert_called_once()


# ---------------------------------------------------------------------------
# Yellow zone -> needs_approval, routed to the right approver role
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_yellow_zone_routes_to_position_approver():
    """A yellow finding tied to a position with its own approver_role_id
    routes there directly, without consulting the escalation matrix."""
    position_id = uuid.uuid4()
    role_id = uuid.uuid4()
    pipeline = _make_pipeline(
        flags=[_make_flag(severity="medium", zone="yellow", position_id=position_id)]
    )

    position = MagicMock(approver_role_id=role_id)
    role = MagicMock(key="commercial_counsel", default_sla_hours=24)

    result, _, _exc_repo = await _run_gate(
        pipeline,
        contract=MagicMock(context={}),
        get_rule_position=lambda _s, pid: position if pid == position_id else None,
        get_approver_role=lambda _s, rid: role if rid == role_id else None,
    )

    assert result.gate_decision == "needs_approval"
    assert result.gate_reason["worst_zone"] == "yellow"
    assert result.gate_reason["approver_role"] == "commercial_counsel"
    assert result.gate_reason["sla_hours"] == 24
    assert result.gate_reason["approver_source"] == "position"


@pytest.mark.asyncio
async def test_yellow_zone_falls_back_to_escalation_matrix():
    """No position approver, but a matching escalation policy exists."""
    rule_id = uuid.uuid4()
    playbook_id = uuid.uuid4()
    policy_role_id = uuid.uuid4()
    pipeline = _make_pipeline(
        flags=[
            _make_flag(
                severity="medium",
                zone="yellow",
                matched_rule_id=rule_id,
                clause_type="payment",
            )
        ]
    )

    rule = MagicMock(playbook_id=playbook_id, clause_type="payment")
    policy = MagicMock(
        playbook_id=playbook_id,
        clause_type="payment",
        conditions=None,
        approver_role_id=policy_role_id,
        sla_hours=8,
        required_info={"deal_value": "required"},
        priority=5,
    )
    role = MagicMock(key="deal_desk", default_sla_hours=8)

    result, _, _exc_repo = await _run_gate(
        pipeline,
        contract=MagicMock(context={}),
        get_rule=lambda _s, rid: rule if rid == rule_id else None,
        escalation_policies=[policy],
        get_approver_role=lambda _s, rid: role if rid == policy_role_id else None,
    )

    assert result.gate_decision == "needs_approval"
    assert result.gate_reason["approver_role"] == "deal_desk"
    assert result.gate_reason["sla_hours"] == 8
    assert result.gate_reason["required_info"] == {"deal_value": "required"}
    assert result.gate_reason["approver_source"] == "escalation_matrix"


# ---------------------------------------------------------------------------
# Red zone -> escalated
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_red_zone_escalates():
    pipeline = _make_pipeline(flags=[_make_flag(severity="high", zone="red")])
    result, _, _exc_repo = await _run_gate(pipeline, contract=MagicMock(context={}))

    assert result.gate_decision == "escalated"
    assert result.gate_reason["worst_zone"] == "red"


@pytest.mark.asyncio
async def test_red_zone_with_no_approver_configured_still_returns_a_decision():
    """The common case today: no seed data loaded, so no position approver
    and no escalation policy matches. The gate must not crash or block —
    it still returns a decision and records that nothing is configured."""
    pipeline = _make_pipeline(
        flags=[_make_flag(severity="high", zone="red", clause_type="limitation_of_liability")]
    )

    result, _, _exc_repo = await _run_gate(
        pipeline, contract=MagicMock(context={}), escalation_policies=[]
    )

    assert result.gate_decision == "escalated"
    assert result.gate_reason["approver_role"] is None
    assert result.gate_reason["approver_source"] == "none_configured"
    assert "note" in result.gate_reason


# ---------------------------------------------------------------------------
# A `block` red line can never route below general_counsel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_block_red_line_forces_general_counsel():
    """A block-action red line must win over both a matched position's own
    (lower) approver and whatever the escalation matrix would otherwise
    pick (playbook_plan.md section 5.3: 'block red lines cannot be
    approved below the top legal role')."""
    red_line_id = uuid.uuid4()
    position_id = uuid.uuid4()
    low_role_id = uuid.uuid4()

    pipeline = _make_pipeline(
        flags=[
            _make_flag(
                severity="high",
                zone="red",
                red_line_id=red_line_id,
                position_id=position_id,
            )
        ]
    )

    red_line = MagicMock(action="block", key="no_unlimited_liability", approver_role_id=low_role_id)
    # A position with its own (lower) approver — must be ignored once a
    # block red line is present.
    low_position = MagicMock(approver_role_id=low_role_id)
    low_role = MagicMock(key="contracts_manager", default_sla_hours=8)
    gc_role = MagicMock(key="general_counsel", default_sla_hours=48)
    # An escalation policy that would otherwise route somewhere lower —
    # must also be ignored.
    low_policy = MagicMock(
        playbook_id=None,
        clause_type=None,
        conditions=None,
        approver_role_id=low_role_id,
        sla_hours=8,
        required_info={},
        priority=1,
    )

    result, _, _exc_repo = await _run_gate(
        pipeline,
        contract=MagicMock(context={}),
        get_red_line=lambda _s, rid: red_line if rid == red_line_id else None,
        get_rule_position=lambda _s, pid: low_position if pid == position_id else None,
        escalation_policies=[low_policy],
        get_approver_role=lambda _s, rid: {low_role_id: low_role}.get(rid),
        get_approver_role_by_key=lambda _s, key: gc_role if key == "general_counsel" else None,
    )

    assert result.gate_decision == "escalated"
    assert result.gate_reason["approver_role"] == "general_counsel"
    assert result.gate_reason["approver_source"] == "block_red_line"
    assert result.gate_reason["sla_hours"] == 48


@pytest.mark.asyncio
async def test_block_red_line_forces_general_counsel_even_without_a_role_row():
    """Even if `general_counsel` has no approver_role row loaded (no seed
    data), the gate still names it rather than falling through to a lower
    role or to 'none configured'."""
    red_line_id = uuid.uuid4()
    pipeline = _make_pipeline(
        flags=[_make_flag(severity="high", zone="red", red_line_id=red_line_id)]
    )
    red_line = MagicMock(action="block", key="no_unlimited_liability", approver_role_id=None)

    result, _, _exc_repo = await _run_gate(
        pipeline,
        contract=MagicMock(context={}),
        get_red_line=lambda _s, rid: red_line if rid == red_line_id else None,
    )

    assert result.gate_reason["approver_role"] == "general_counsel"
    assert result.gate_reason["sla_hours"] is None


# ---------------------------------------------------------------------------
# Escalation matrix: most specific match first, then priority
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_escalation_matrix_prefers_most_specific_over_priority():
    """playbook_plan.md section 3.12: 'Most specific match wins; ties broken
    by priority.' A playbook+clause_type-specific policy must win over a
    global one even when the global policy has a higher priority number."""
    rule_id = uuid.uuid4()
    playbook_id = uuid.uuid4()
    specific_role_id = uuid.uuid4()
    global_role_id = uuid.uuid4()

    pipeline = _make_pipeline(
        flags=[
            _make_flag(
                severity="high", zone="red", matched_rule_id=rule_id, clause_type="data_protection"
            )
        ]
    )
    rule = MagicMock(playbook_id=playbook_id, clause_type="data_protection")
    specific_policy = MagicMock(
        playbook_id=playbook_id,
        clause_type="data_protection",
        conditions=None,
        approver_role_id=specific_role_id,
        sla_hours=24,
        required_info={},
        priority=1,
    )
    global_policy = MagicMock(
        playbook_id=None,
        clause_type=None,
        conditions=None,
        approver_role_id=global_role_id,
        sla_hours=48,
        required_info={},
        priority=99,
    )
    roles = {
        specific_role_id: MagicMock(key="privacy_counsel", default_sla_hours=24),
        global_role_id: MagicMock(key="general_counsel", default_sla_hours=48),
    }

    result, _, _exc_repo = await _run_gate(
        pipeline,
        contract=MagicMock(context={}),
        get_rule=lambda _s, rid: rule if rid == rule_id else None,
        escalation_policies=[global_policy, specific_policy],
        get_approver_role=lambda _s, rid: roles.get(rid),
    )

    assert result.gate_reason["approver_role"] == "privacy_counsel"


# ---------------------------------------------------------------------------
# Quality failure in redline generation still forces escalated
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_quality_failure_forces_escalated_even_on_green_zone():
    pipeline = _make_pipeline(
        flags=[_make_flag(severity="low", zone="green")],
        redlines=[_make_redline_dto(rationale={"interference_detected": True})],
    )
    result, _, _exc_repo = await _run_gate(pipeline)

    assert result.gate_decision == "escalated"
    assert result.gate_reason["quality_failure"] is True
    assert result.gate_reason["approver_source"] == "none_configured"


@pytest.mark.asyncio
async def test_quality_failure_forces_escalated_with_no_flags_at_all():
    pipeline = _make_pipeline(
        flags=[], redlines=[_make_redline_dto(rationale={"interference_detected": True})]
    )
    result, _, _exc_repo = await _run_gate(pipeline)

    assert result.gate_decision == "escalated"
    assert result.gate_reason["worst_zone"] is None
    assert result.gate_reason["quality_failure"] is True


@pytest.mark.asyncio
async def test_no_quality_failure_does_not_escalate_green_zone():
    pipeline = _make_pipeline(
        flags=[_make_flag(severity="low", zone="green")],
        redlines=[_make_redline_dto(rationale={"interference_detected": False})],
    )
    result, _, _exc_repo = await _run_gate(pipeline)
    assert result.gate_decision == "auto_applied"


@pytest.mark.asyncio
async def test_quality_failure_only_requests_the_interfering_flag_not_the_whole_zone():
    """task 2.3: ``worst_zone`` is 'green' here (nothing yellow/red), but the
    old code made an approval-request row for *every* green flag in that
    zone. Only the flag whose own redline actually interfered should get a
    row; the other two unrelated green flags must not."""
    interfering_flag = _make_flag(severity="low", zone="green", rule_key="rk.interfering")
    other_flag_1 = _make_flag(severity="low", zone="green", rule_key="rk.other1")
    other_flag_2 = _make_flag(severity="low", zone="green", rule_key="rk.other2")
    pipeline = _make_pipeline(
        flags=[interfering_flag, other_flag_1, other_flag_2],
        redlines=[
            _make_redline_dto(
                rationale={"interference_detected": True}, flag_id=interfering_flag.id
            ),
            _make_redline_dto(rationale={"interference_detected": False}, flag_id=other_flag_1.id),
            _make_redline_dto(rationale={"interference_detected": False}, flag_id=other_flag_2.id),
        ],
    )

    result, _, exc_repo = await _run_gate(pipeline, contract=MagicMock(context={}))

    assert result.gate_decision == "escalated"
    exc_repo.create_exception.assert_awaited_once()
    created = exc_repo.create_exception.await_args.args[1]
    assert created.flag_id == interfering_flag.id
    # The row still records the flag's real (green) zone -- only the
    # approver lookup treats it as yellow, not the persisted row.
    assert created.zone == "green"


@pytest.mark.asyncio
async def test_quality_failure_only_resolves_a_real_approver_via_yellow_matrix():
    """A quality failure on an otherwise-green flag must still reach a
    human: the approver is resolved through the escalation matrix's yellow
    policies (the flag's green zone is treated as yellow for this lookup
    only), not hardcoded to 'none_configured'."""
    role_id = uuid.uuid4()
    flag = _make_flag(severity="low", zone="green", rule_key="rk.quality")
    pipeline = _make_pipeline(
        flags=[flag],
        redlines=[_make_redline_dto(rationale={"interference_detected": True}, flag_id=flag.id)],
    )
    policy = MagicMock(
        zone="yellow",
        playbook_id=None,
        clause_type=None,
        conditions=None,
        priority=0,
        approver_role_id=role_id,
        sla_hours=12,
        required_info={},
    )
    role = MagicMock(id=role_id, key="commercial_counsel", default_sla_hours=12)

    result, _, exc_repo = await _run_gate(
        pipeline,
        contract=MagicMock(context={}),
        escalation_policies=[policy],
        get_approver_role=lambda _s, rid: role if rid == role_id else None,
    )

    assert result.gate_decision == "escalated"
    assert result.gate_reason["approver_source"] == "escalation_matrix"
    assert result.gate_reason["approver_role_id"] == role_id
    exc_repo.create_exception.assert_awaited_once()
    created = exc_repo.create_exception.await_args.args[1]
    assert created.status == "requested"
    assert created.approver_role_id == role_id


# ---------------------------------------------------------------------------
# playbook_version_ids recorded on the review run (task 4.5 item 6)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_playbook_version_ids_recorded_on_review_run():
    v1, v2 = uuid.uuid4(), uuid.uuid4()
    pipeline = _make_pipeline(flags=[], pinned_version_ids=[v1, v2])

    _, mock_repo, _ = await _run_gate(pipeline)

    created_run = mock_repo.get_review_run.return_value
    assert created_run.playbook_version_ids == [str(v1), str(v2)]


@pytest.mark.asyncio
async def test_no_pinned_versions_records_none():
    pipeline = _make_pipeline(flags=[], pinned_version_ids=[])

    _, mock_repo, _ = await _run_gate(pipeline)

    created_run = mock_repo.get_review_run.return_value
    assert created_run.playbook_version_ids is None


# ---------------------------------------------------------------------------
# Approval requests (task 4.6)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_yellow_zone_creates_approval_request():
    """A yellow decision persists one ``playbook_exception`` request row,
    status 'requested', for the worst-zone flag."""
    position_id = uuid.uuid4()
    role_id = uuid.uuid4()
    flag = _make_flag(severity="medium", zone="yellow", position_id=position_id, rule_key="rk.1")
    pipeline = _make_pipeline(flags=[flag])

    position = MagicMock(approver_role_id=role_id)
    role = MagicMock(id=role_id, key="commercial_counsel", default_sla_hours=24)
    result, _, exc_repo = await _run_gate(
        pipeline,
        contract=MagicMock(context={}),
        get_rule_position=lambda _s, pid: position if pid == position_id else None,
        get_approver_role=lambda _s, rid: role if rid == role_id else None,
    )

    assert result.gate_decision == "needs_approval"
    exc_repo.create_exception.assert_awaited_once()
    created = exc_repo.create_exception.await_args.args[1]
    assert created.status == "requested"
    assert created.flag_id == flag.id
    assert created.rule_key == "rk.1"
    assert created.approver_role_id == role_id


@pytest.mark.asyncio
async def test_no_approver_configured_creates_unassigned_request():
    """When nothing resolves an approver, the request row is still created,
    with a null role and status 'unassigned' instead of a fabricated role."""
    flag = _make_flag(severity="medium", zone="yellow", rule_key="rk.2")
    pipeline = _make_pipeline(flags=[flag])

    result, _, exc_repo = await _run_gate(pipeline, contract=MagicMock(context={}))

    assert result.gate_decision == "needs_approval"
    exc_repo.create_exception.assert_awaited_once()
    created = exc_repo.create_exception.await_args.args[1]
    assert created.status == "unassigned"
    assert created.approver_role_id is None


@pytest.mark.asyncio
async def test_block_red_line_request_routes_to_general_counsel():
    """A ``block`` red line escalates to general_counsel and the approval
    request created for it carries that resolved role, not a null one."""
    red_line_id = uuid.uuid4()
    gc_role_id = uuid.uuid4()
    flag = _make_flag(severity="high", zone="red", red_line_id=red_line_id, rule_key="rk.3")
    pipeline = _make_pipeline(flags=[flag])
    red_line = MagicMock(action="block")
    gc_role = MagicMock(id=gc_role_id, key="general_counsel", default_sla_hours=4)

    result, _, exc_repo = await _run_gate(
        pipeline,
        contract=MagicMock(context={}),
        get_red_line=lambda _s, rid: red_line if rid == red_line_id else None,
        get_approver_role_by_key=lambda _s, key: gc_role if key == "general_counsel" else None,
    )

    assert result.gate_decision == "escalated"
    exc_repo.create_exception.assert_awaited_once()
    created = exc_repo.create_exception.await_args.args[1]
    assert created.status == "requested"
    assert created.approver_role_id == gc_role_id


@pytest.mark.asyncio
async def test_distinct_rule_clause_pairs_each_get_their_own_request():
    """Two worst-zone flags on different clauses/rules get two request
    rows, not one collapsed row."""
    flag_a = _make_flag(severity="medium", zone="yellow", rule_key="rk.a")
    flag_b = _make_flag(severity="medium", zone="yellow", rule_key="rk.b")
    pipeline = _make_pipeline(flags=[flag_a, flag_b])

    _, _, exc_repo = await _run_gate(pipeline, contract=MagicMock(context={}))

    assert exc_repo.create_exception.await_count == 2


# ---------------------------------------------------------------------------
# Task 8.5 (R3 + C7): one request per non-green flag, deduped, own approver
# ---------------------------------------------------------------------------


class _FakeExceptionRepo:
    """Minimal stateful double for ``exception_repo``, shared across both
    ``app.workflows.gate`` and ``app.services.redline.operations`` in the
    cross-module dedupe test below -- a real double, not two independent
    ``MagicMock``s, so the test can actually fail if the two producers ever
    disagree on a dedup_key. Enforces the same open-row uniqueness
    ``uq_playbook_exception_contract_dedup_open`` does, so a parity bug
    surfaces as a (simulated) ``IntegrityError`` rather than a silent extra
    row.
    """

    def __init__(self) -> None:
        self.rows: list[PlaybookException] = []

    def _open(self, contract_id, dedup_key):
        return [
            r
            for r in self.rows
            if r.contract_id == contract_id
            and r.dedup_key == dedup_key
            and r.status in ("requested", "unassigned", "approved")
        ]

    async def create_exception(self, _session, exception):
        if self._open(exception.contract_id, exception.dedup_key):
            raise IntegrityError(
                "uq_playbook_exception_contract_dedup_open", params=None, orig=None
            )
        self.rows.append(exception)
        return exception

    async def get_open_exception_by_dedup_key(self, _session, contract_id, dedup_key):
        found = self._open(contract_id, dedup_key)
        return found[0] if found else None

    async def materialize_expired_exceptions(self, _session, *, now=None):
        now = now or datetime.now(UTC)
        flipped = 0
        for row in self.rows:
            if (
                row.status == "approved"
                and row.expires_at is not None
                and row.expires_at <= now.date()
            ):
                row.status = "expired"
                flipped += 1
        return flipped


@pytest.mark.asyncio
async def test_block_and_yellow_flag_each_get_their_own_row_and_approver():
    """R3: with red as the worst zone, a yellow flag on the same contract
    must still get its own request row, approvable by its own role -- not
    silently dropped, and not forced to general_counsel just because a
    block flag is also present."""
    red_line_id = uuid.uuid4()
    yellow_position_id = uuid.uuid4()
    yellow_role_id = uuid.uuid4()
    gc_role_id = uuid.uuid4()

    block_flag = _make_flag(
        severity="high", zone="red", red_line_id=red_line_id, rule_key="rk.block"
    )
    yellow_flag = _make_flag(
        severity="medium", zone="yellow", position_id=yellow_position_id, rule_key="rk.yellow"
    )
    pipeline = _make_pipeline(flags=[block_flag, yellow_flag])

    red_line = MagicMock(action="block", key="no_unlimited_liability", approver_role_id=None)
    yellow_position = MagicMock(approver_role_id=yellow_role_id)
    yellow_role = MagicMock(id=yellow_role_id, key="commercial_counsel", default_sla_hours=24)
    gc_role = MagicMock(id=gc_role_id, key="general_counsel", default_sla_hours=4)

    result, _, exc_repo = await _run_gate(
        pipeline,
        contract=MagicMock(context={}),
        get_red_line=lambda _s, rid: red_line if rid == red_line_id else None,
        get_rule_position=lambda _s, pid: yellow_position if pid == yellow_position_id else None,
        get_approver_role=lambda _s, rid: yellow_role if rid == yellow_role_id else None,
        get_approver_role_by_key=lambda _s, key: gc_role if key == "general_counsel" else None,
    )

    assert result.gate_decision == "escalated"
    assert exc_repo.create_exception.await_count == 2
    rows = [c.args[1] for c in exc_repo.create_exception.await_args_list]
    by_flag = {row.flag_id: row for row in rows}

    assert by_flag[block_flag.id].approver_role_id == gc_role_id
    assert by_flag[yellow_flag.id].approver_role_id == yellow_role_id
    assert by_flag[yellow_flag.id].zone == "yellow"
    assert by_flag[block_flag.id].zone == "red"


@pytest.mark.asyncio
async def test_pre_approved_flag_creates_no_row():
    """C7: a flag already annotated ``pre_approved`` by S2
    (``contract_analysis/exceptions.py``) gets no approval request at
    all."""
    flag = _make_flag(
        severity="medium", zone="yellow", rule_key="rk.pre", detail={"pre_approved": True}
    )
    pipeline = _make_pipeline(flags=[flag])

    result, _, exc_repo = await _run_gate(pipeline, contract=MagicMock(context={}))

    assert result.gate_decision == "needs_approval"
    exc_repo.create_exception.assert_not_awaited()


@pytest.mark.asyncio
async def test_gate_rerun_after_approval_creates_no_new_row():
    """A gate re-run against the same cached analysis / same flag, after
    the request has already been approved, must not create a second row
    (and, against the real schema, must not raise IntegrityError)."""
    role_id = uuid.uuid4()
    flag = _make_flag(severity="medium", zone="yellow", rule_key="rk.idempotent")
    pipeline = _make_pipeline(flags=[flag])
    role = MagicMock(id=role_id, key="commercial_counsel", default_sla_hours=24)

    fake_repo = _FakeExceptionRepo()

    # First run creates the row...
    result_1, _, _ = await _run_gate(
        pipeline,
        contract=MagicMock(context={}),
        get_approver_role_by_key=lambda _s, key: role if key == "commercial_counsel" else None,
        exception_repo_double=fake_repo,
    )
    assert result_1.gate_decision == "needs_approval"
    assert len(fake_repo.rows) == 1

    # ...which is then approved out-of-band (simulating
    # app.services.approvals.workflow.approve_exception).
    fake_repo.rows[0].status = "approved"
    fake_repo.rows[0].expires_at = (datetime.now(UTC) + timedelta(days=365)).date()

    # Second run, same cached analysis/flag: no new row, and the one row
    # that exists is left untouched (not duplicated, not reset).
    result_2, _, _ = await _run_gate(
        pipeline,
        contract=MagicMock(context={}),
        get_approver_role_by_key=lambda _s, key: role if key == "commercial_counsel" else None,
        exception_repo_double=fake_repo,
    )
    assert result_2.gate_decision == "needs_approval"
    assert len(fake_repo.rows) == 1
    assert fake_repo.rows[0].status == "approved"


@pytest.mark.asyncio
async def test_gate_and_accept_dedupe_to_one_row():
    """The single most important test for this task: the gate's own
    request row for a flag, and a later acceptance of that SAME flag
    (``app.services.redline.operations._create_exception_for_acceptance``,
    task 3.14), must dedupe to ONE row -- proving the two producers compute
    byte-identical ``dedup_key``s rather than each inserting its own."""
    flag_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    position_id = uuid.uuid4()
    role_id = uuid.uuid4()

    flag = _make_flag(
        zone="yellow",
        rule_key="rk.cross",
        clause_key=clause_key,
        position_id=position_id,
        flag_id=flag_id,
    )
    pipeline = _make_pipeline(flags=[flag])
    contract_id = pipeline.contract_id

    fake_repo = _FakeExceptionRepo()
    position = MagicMock(
        approver_role_id=role_id,
        zone="yellow",
        label="Reasonable efforts",
        id=position_id,
        rule_id=None,
    )
    role = MagicMock(id=role_id, key="commercial_counsel", default_sla_hours=24)

    def _get_rule_position(_s, pid):
        return position if pid == position_id else None

    def _get_approver_role(_s, rid):
        return role if rid == role_id else None

    mock_playbook_repo = MagicMock()
    mock_playbook_repo.get_rule_position = AsyncMock(side_effect=_get_rule_position)
    mock_playbook_repo.get_rule = AsyncMock(return_value=None)
    mock_playbook_repo.get_red_line = AsyncMock(return_value=None)

    mock_authority_repo = MagicMock()
    mock_authority_repo.get_approver_role = AsyncMock(side_effect=_get_approver_role)
    mock_authority_repo.get_approver_role_by_key = AsyncMock(return_value=None)
    mock_authority_repo.list_escalation_policies = AsyncMock(return_value=[])

    run = _make_run()
    run.id = pipeline.review_run_id
    mock_review_run_repo = MagicMock()
    mock_review_run_repo.get_review_run = AsyncMock(return_value=run)
    mock_review_run_repo.complete_review_run = AsyncMock(return_value=run)

    mock_contract_repo = MagicMock()
    mock_contract_repo.get_contract = AsyncMock(return_value=MagicMock(context={}))

    session = AsyncMock()
    with (
        patch(f"{_MODULE}.review_run_repo", mock_review_run_repo),
        patch(f"{_MODULE}.contract_repo", mock_contract_repo),
        patch(f"{_MODULE}.playbook_repo", mock_playbook_repo),
        patch(f"{_MODULE}.exception_repo", fake_repo),
        patch(f"{_RESOLVER_MODULE}.authority_repo", mock_authority_repo),
        patch(f"{_RESOLVER_MODULE}.playbook_repo", mock_playbook_repo),
    ):
        gate_result = await evaluate_gate(session, pipeline)

    assert gate_result.gate_decision == "needs_approval"
    assert len(fake_repo.rows) == 1
    gate_row = fake_repo.rows[0]

    # Now simulate operations.record_decision's accept path for the SAME
    # flag: a Flag ORM row and an accepted Redline carrying the identical
    # rule_key/clause_key/flag_id.
    flag_row = FlagModel(
        id=flag_id,
        contract_id=contract_id,
        clause_id=uuid.uuid4(),
        flag_type="deviation",
        severity="medium",
        source="llm",
        char_start=5000,
        char_end=5010,
        detail={},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
        rule_key="rk.cross",
        zone="yellow",
        position_id=position_id,
        red_line_id=None,
        parameter_values=None,
        clause_key=clause_key,
        clause_type=None,
        approver_role_id=None,
        non_negotiable=False,
        needs_review=False,
        needs_judgment=False,
        analysis_run_id=uuid.uuid4(),
        playbook_version_id=None,
    )
    redline = Redline(
        id=uuid.uuid4(),
        contract_id=contract_id,
        review_run_id=pipeline.review_run_id,
        clause_id=uuid.uuid4(),
        flag_id=flag_id,
        clause_key=clause_key,
        stance_mode="balanced",
        position="preferred",
        replacement_text="accepted text",
        tracked_changes=[],
        alternatives=[],
        explanation="x",
        counterparty_comment="x",
        rationale={},
        status="proposed",
    )

    accept_session = AsyncMock()
    accept_session.get = AsyncMock(return_value=flag_row)
    accept_contract_repo = MagicMock()
    accept_contract_repo.get_contract = AsyncMock(return_value=MagicMock(context={}))

    with (
        patch("app.services.redline.operations.contract_repo", accept_contract_repo),
        patch("app.services.redline.operations.exception_repo", fake_repo),
        patch(f"{_RESOLVER_MODULE}.authority_repo", mock_authority_repo),
        patch(f"{_RESOLVER_MODULE}.playbook_repo", mock_playbook_repo),
    ):
        await operations._create_exception_for_acceptance(
            accept_session, redline, None, position, "accepted text"
        )

    assert len(fake_repo.rows) == 1, "gate and accept must dedupe to the SAME row, not two"
    assert fake_repo.rows[0].dedup_key == gate_row.dedup_key
    assert fake_repo.rows[0].id == gate_row.id


@pytest.mark.asyncio
async def test_two_flags_same_rule_and_clause_collapse_to_one_row():
    """Two non-green flags that share the same ``rule_key``/``clause_key``
    (the same deviation, re-flagged) must collapse into one open row
    in-process, not race the real unique index with a duplicate insert."""
    clause_key = uuid.uuid4()
    flag_a = _make_flag(zone="yellow", rule_key="rk.shared", clause_key=clause_key)
    flag_b = _make_flag(zone="yellow", rule_key="rk.shared", clause_key=clause_key)
    pipeline = _make_pipeline(flags=[flag_a, flag_b])

    fake_repo = _FakeExceptionRepo()
    result, _, _ = await _run_gate(
        pipeline, contract=MagicMock(context={}), exception_repo_double=fake_repo
    )

    assert result.gate_decision == "needs_approval"
    assert len(fake_repo.rows) == 1
    # The in-place update path took the second flag's id -- not duplicated,
    # not a race against the unique index.
    assert fake_repo.rows[0].flag_id == flag_b.id
