"""Tests for review API routes (T-062)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.schemas.analysis import AnalysisResult, FlagDTO, RiskDTO

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_NOW = datetime.now(UTC)
_CONTRACT_ID = uuid.uuid4()
_RUN_ID = uuid.uuid4()


def _make_redline_dto(contract_id: uuid.UUID) -> dict:
    return dict(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=None,
        flag_id=None,
        stance_mode="balanced",
        position="preferred",
        replacement_text="revised clause text",
        tracked_changes=[],
        alternatives=[],
        explanation="explanation",
        counterparty_comment="",
        rationale={},
        status="proposed",
        created_at=_NOW,
    )


def _make_flag_dto(contract_id: uuid.UUID) -> FlagDTO:
    return FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=None,
        flag_type="missing",
        severity="high",
        source="deterministic",
        char_start=None,
        char_end=None,
        detail={},
        matched_rule_id=None,
        created_at=_NOW,
    )


def _make_review_run(
    contract_id: uuid.UUID,
    run_id: uuid.UUID,
    trigger: str = "manual",
    analysis_run_id: uuid.UUID | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=run_id,
        contract_id=contract_id,
        trigger=trigger,
        gate_decision="auto_applied",
        gate_reason={"hard_stop": None, "aggregate_score": 0.2},
        status="completed",
        started_at=_NOW,
        completed_at=_NOW,
        analysis_run_id=analysis_run_id,
    )


def _make_pipeline(contract_id: uuid.UUID, redlines: list | None = None):
    from app.schemas.redline import RedlineDTO
    from app.workflows.review_pipeline import PipelineResult

    flag = _make_flag_dto(contract_id)
    risk = RiskDTO(score=0.2, max_clause_severity="low", weights_version="v1")
    analysis = AnalysisResult(flags=[flag], risk=risk)
    rdto_list = redlines or [RedlineDTO(**_make_redline_dto(contract_id))]
    return PipelineResult(
        contract_id=contract_id,
        analysis=analysis,
        redlines=rdto_list,
        stance_mode="balanced",
        review_run_id=uuid.uuid4(),
    )


def _make_gate(contract_id: uuid.UUID, run_id: uuid.UUID, pipeline, trigger: str = "manual"):
    from app.workflows.gate import GateResult

    return GateResult(
        review_run_id=run_id,
        contract_id=contract_id,
        gate_decision="auto_applied",
        gate_reason={"hard_stop": None, "aggregate_score": 0.2},
        pipeline=pipeline,
    )


def _mock_session() -> AsyncMock:
    return AsyncMock()


def _override_session(session):
    """Return a dependency override that injects the given session."""

    async def _dep():
        yield session

    return _dep


def _patch_approval_lookups(flags: list | None = None, exceptions: list | None = None):
    """Task 8.4: ``_review_run_dto``/``_attach_exception_status`` now query
    ``analysis_repo.get_flags_for_contract`` and
    ``exception_repo.list_exceptions_for_contract`` to derive
    ``approval_state``/``exception_status``. These tests use a bare
    ``AsyncMock()`` session with no real SQLAlchemy result to return, so
    patch both lookups directly rather than deep-mocking ``session.execute``."""
    return (
        patch(
            "app.api.routes.review.analysis_repo.get_flags_for_contract",
            AsyncMock(return_value=flags or []),
        ),
        patch(
            "app.api.routes.review.exception_repo.list_exceptions_for_contract",
            AsyncMock(return_value=exceptions or []),
        ),
    )


# ---------------------------------------------------------------------------
# Test: POST /api/review/run
# ---------------------------------------------------------------------------


def test_run_review_returns_202_with_run_id() -> None:
    """Task 3.11 / P2-E (part 2): the route creates the review_run row
    synchronously (via review_runner.create_running_review_run) and
    returns 202 with its id -- it no longer waits for the pipeline/gate to
    finish."""
    contract_id = _CONTRACT_ID
    run_id = _RUN_ID
    session = _mock_session()
    run_row = _make_review_run(contract_id, run_id)
    run_row.status = "running"

    create_mock = AsyncMock(return_value=run_row)
    add_task_mock = MagicMock()
    fake_factory = MagicMock()

    with (
        patch(
            "app.api.routes.review.review_runner.create_running_review_run", create_mock
        ),
        patch("fastapi.BackgroundTasks.add_task", add_task_mock),
        patch("app.api.routes.review.get_session_factory", return_value=fake_factory),
    ):
        from app.api.routes import review as review_module

        app.dependency_overrides[review_module._get_session] = _override_session(session)
        try:
            client = TestClient(app, raise_server_exceptions=True)
            resp = client.post("/api/review/run", json={"contract_id": str(contract_id)})
        finally:
            app.dependency_overrides.pop(review_module._get_session, None)

    assert resp.status_code == 202
    body = resp.json()
    assert body["run_id"] == str(run_id)
    assert body["status"] == "running"

    create_mock.assert_awaited_once()
    assert create_mock.call_args.args[1] == contract_id
    assert create_mock.call_args.args[2] == "manual"

    # The background function is scheduled with a session factory, the
    # run id, and the request's own contract_id/stance_mode/trigger.
    add_task_mock.assert_called_once()
    scheduled_args = add_task_mock.call_args.args
    assert scheduled_args[0] is review_module.review_runner.run_review_background
    assert callable(scheduled_args[1])  # the session factory
    assert scheduled_args[2] == run_id
    assert scheduled_args[3] == contract_id
    assert scheduled_args[4] == "balanced"
    assert scheduled_args[5] == "manual"


# ---------------------------------------------------------------------------
# Test: GET /api/review/runs/{run_id}
# ---------------------------------------------------------------------------


def test_get_review_run_returns_200_with_run_data() -> None:
    contract_id = _CONTRACT_ID
    run_id = _RUN_ID
    session = _mock_session()
    run_row = _make_review_run(contract_id, run_id)

    flag = _make_flag_dto(contract_id)
    risk = RiskDTO(score=0.3, max_clause_severity="medium", weights_version="v1")
    analysis = AnalysisResult(flags=[flag], risk=risk)


    redline_ns = SimpleNamespace(**_make_redline_dto(contract_id))

    flag_patch, exc_patch = _patch_approval_lookups()
    with (
        flag_patch,
        exc_patch,
        patch(
            "app.api.routes.review.review_run_repo.get_review_run", AsyncMock(return_value=run_row)
        ),
        patch(
            "app.api.routes.review.redline_repo.get_redlines_for_review_run",
            AsyncMock(return_value=[redline_ns]),
        ) as get_redlines_mock,
        patch(
            "app.api.routes.review.contract_analysis_service.get_analysis",
            AsyncMock(return_value=analysis),
        ),
    ):
        from app.api.routes import review as review_module

        app.dependency_overrides[review_module._get_session] = _override_session(session)
        try:
            client = TestClient(app, raise_server_exceptions=True)
            resp = client.get(f"/api/review/runs/{run_id}")
        finally:
            app.dependency_overrides.pop(review_module._get_session, None)

    assert resp.status_code == 200
    body = resp.json()
    assert body["run"]["id"] == str(run_id)
    assert body["gate_decision"] == "auto_applied"
    assert body["flags_count"] == 1
    assert body["risk_score"] == pytest.approx(0.3)
    # Task 3.8 / plan §B4: scoped to this run, not every run's redlines.
    assert get_redlines_mock.call_args.args[1] == contract_id
    assert get_redlines_mock.call_args.args[2] == run_id


def test_get_review_run_reports_stale_running_run_as_failed() -> None:
    """Task 2.4 / P1-E: a 'running' run older than review_run_stale_minutes
    (default 30) reads as 'failed' at GET time, with a stale reason, even
    though the row itself was never updated."""
    from datetime import timedelta

    contract_id = _CONTRACT_ID
    run_id = _RUN_ID
    session = _mock_session()
    run_row = _make_review_run(contract_id, run_id)
    run_row.status = "running"
    run_row.gate_decision = None
    run_row.gate_reason = None
    run_row.completed_at = None
    run_row.started_at = datetime.now(UTC) - timedelta(minutes=31)

    flag = _make_flag_dto(contract_id)
    risk = RiskDTO(score=0.3, max_clause_severity="medium", weights_version="v1")
    analysis = AnalysisResult(flags=[flag], risk=risk)

    flag_patch, exc_patch = _patch_approval_lookups()
    with (
        flag_patch,
        exc_patch,
        patch(
            "app.api.routes.review.review_run_repo.get_review_run", AsyncMock(return_value=run_row)
        ),
        patch(
            "app.api.routes.review.redline_repo.get_redlines_for_review_run",
            AsyncMock(return_value=[]),
        ),
        patch(
            "app.api.routes.review.contract_analysis_service.get_analysis",
            AsyncMock(return_value=analysis),
        ),
    ):
        from app.api.routes import review as review_module

        app.dependency_overrides[review_module._get_session] = _override_session(session)
        try:
            client = TestClient(app, raise_server_exceptions=True)
            resp = client.get(f"/api/review/runs/{run_id}")
        finally:
            app.dependency_overrides.pop(review_module._get_session, None)

    assert resp.status_code == 200
    body = resp.json()
    assert body["run"]["status"] == "failed"
    assert body["gate_reason"]["error_class"] == "stale"


def test_get_review_run_returns_404_when_not_found() -> None:
    session = _mock_session()

    with (
        patch("app.api.routes.review.review_run_repo.get_review_run", AsyncMock(return_value=None)),
    ):
        from app.api.routes import review as review_module

        app.dependency_overrides[review_module._get_session] = _override_session(session)
        try:
            client = TestClient(app, raise_server_exceptions=False)
            resp = client.get(f"/api/review/runs/{uuid.uuid4()}")
        finally:
            app.dependency_overrides.pop(review_module._get_session, None)

    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "run_not_found"


# ---------------------------------------------------------------------------
# Test: POST /api/review/webhook
# ---------------------------------------------------------------------------


def test_webhook_returns_202_with_upload_event_trigger() -> None:
    """Task 3.11: the webhook route gets the same 202 + background
    treatment as POST /review/run, with trigger='upload_event'."""
    contract_id = _CONTRACT_ID
    run_id = _RUN_ID
    session = _mock_session()
    run_row = _make_review_run(contract_id, run_id, trigger="upload_event")
    run_row.status = "running"

    create_mock = AsyncMock(return_value=run_row)
    add_task_mock = MagicMock()
    fake_factory = MagicMock()

    with (
        patch(
            "app.api.routes.review.review_runner.create_running_review_run", create_mock
        ),
        patch("fastapi.BackgroundTasks.add_task", add_task_mock),
        patch("app.api.routes.review.get_session_factory", return_value=fake_factory),
    ):
        from app.api.routes import review as review_module

        app.dependency_overrides[review_module._get_session] = _override_session(session)
        try:
            client = TestClient(app, raise_server_exceptions=True)
            resp = client.post("/api/review/webhook", json={"contract_id": str(contract_id)})
        finally:
            app.dependency_overrides.pop(review_module._get_session, None)

    assert resp.status_code == 202
    body = resp.json()
    assert body["run_id"] == str(run_id)
    assert body["status"] == "running"

    create_mock.assert_awaited_once()
    assert create_mock.call_args.args[2] == "upload_event"

    add_task_mock.assert_called_once()
    scheduled_args = add_task_mock.call_args.args
    assert scheduled_args[0] is review_module.review_runner.run_review_background
    assert scheduled_args[2] == run_id
    assert scheduled_args[3] == contract_id
    assert scheduled_args[5] == "upload_event"


# ---------------------------------------------------------------------------
# Task 3.8 / plan §B4: GET /review/runs/{id} is scoped to this review run
# (falling back to its analysis_run_id for a redline with no review_run_id
# of its own), not every run's redlines for the contract.
# ---------------------------------------------------------------------------


def test_get_review_run_passes_analysis_run_id_fallback_to_repo() -> None:
    contract_id = _CONTRACT_ID
    run_id = _RUN_ID
    analysis_run_id = uuid.uuid4()
    session = _mock_session()
    run_row = _make_review_run(contract_id, run_id, analysis_run_id=analysis_run_id)

    flag = _make_flag_dto(contract_id)
    risk = RiskDTO(score=0.1, max_clause_severity="low", weights_version="v1")
    analysis = AnalysisResult(flags=[flag], risk=risk)

    flag_patch, exc_patch = _patch_approval_lookups()
    with (
        flag_patch,
        exc_patch,
        patch(
            "app.api.routes.review.review_run_repo.get_review_run", AsyncMock(return_value=run_row)
        ),
        patch(
            "app.api.routes.review.redline_repo.get_redlines_for_review_run",
            AsyncMock(return_value=[]),
        ) as get_redlines_mock,
        patch(
            "app.api.routes.review.contract_analysis_service.get_analysis",
            AsyncMock(return_value=analysis),
        ),
    ):
        from app.api.routes import review as review_module

        app.dependency_overrides[review_module._get_session] = _override_session(session)
        try:
            client = TestClient(app, raise_server_exceptions=True)
            resp = client.get(f"/api/review/runs/{run_id}")
        finally:
            app.dependency_overrides.pop(review_module._get_session, None)

    assert resp.status_code == 200
    assert get_redlines_mock.call_args.args[1] == contract_id
    assert get_redlines_mock.call_args.args[2] == run_id
    assert get_redlines_mock.call_args.args[3] == analysis_run_id


# ---------------------------------------------------------------------------
# Task 8.4: `approval_state` derivation and `RedlineDTO.exception_status`.
# ---------------------------------------------------------------------------


def _make_flag(contract_id: uuid.UUID, **kwargs):
    from app.db.models.analysis import Flag

    defaults = dict(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=None,
        flag_type="deviation",
        severity="medium",
        source="llm",
        char_start=None,
        char_end=None,
        detail={},
        matched_rule_id=None,
        rule_key="rule.x",
        position_id=None,
        red_line_id=None,
        zone="yellow",
        parameter_values=None,
        analysis_run_id=uuid.uuid4(),
        contract_version_id=None,
        clause_key=None,
        playbook_version_id=None,
        clause_type=None,
        approver_role_id=None,
        needs_review=False,
        non_negotiable=False,
        needs_judgment=False,
        created_at=_NOW,
    )
    defaults.update(kwargs)
    return Flag(**defaults)


def _make_exception_row(**kwargs):
    from app.db.models.exception import PlaybookException

    defaults = dict(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        review_run_id=None,
        rule_id=None,
        rule_key="rule.x",
        position_id=None,
        flag_id=None,
        clause_key=None,
        rung=None,
        dedup_key=f"rule.x|{uuid.uuid4()}",
        zone="yellow",
        agreed_text=None,
        parameter_values={},
        approver_role_id=None,
        approved_by=None,
        approved_at=None,
        decided_by=None,
        decided_at=None,
        decided_role_key=None,
        decision_note=None,
        floor_role_key=None,
        suspended_at=None,
        suspended_reason=None,
        requested_by=None,
        sla_due_at=None,
        required_info=[],
        rationale="x",
        give_get_obtained=None,
        expires_at=None,
        status="requested",
        created_at=_NOW,
        updated_at=_NOW,
    )
    defaults.update(kwargs)
    return PlaybookException(**defaults)


def _patch_flags_and_exceptions(flags: list, exceptions: list):
    return (
        patch(
            "app.api.routes.review.analysis_repo.get_flags_for_contract",
            AsyncMock(return_value=flags),
        ),
        patch(
            "app.api.routes.review.exception_repo.list_exceptions_for_contract",
            AsyncMock(return_value=exceptions),
        ),
    )


async def _run_compute_approval_state(run, flags, exceptions):
    from app.api.routes import review as review_module

    flag_patch, exc_patch = _patch_flags_and_exceptions(flags, exceptions)
    session = _mock_session()
    with flag_patch, exc_patch:
        return await review_module._compute_approval_state(session, run)


def test_approval_state_pending_with_no_exceptions():
    contract_id = uuid.uuid4()
    run = _make_review_run(contract_id, uuid.uuid4())
    flag = _make_flag(contract_id, zone="yellow")
    result = asyncio.run(_run_compute_approval_state(run, [flag], []))
    assert result == "pending"


def test_approval_state_cleared_when_every_non_green_flag_approved():
    contract_id = uuid.uuid4()
    run = _make_review_run(contract_id, uuid.uuid4())
    flag = _make_flag(contract_id, zone="yellow")
    exc = _make_exception_row(contract_id=contract_id, flag_id=flag.id, status="approved")
    result = asyncio.run(_run_compute_approval_state(run, [flag], [exc]))
    assert result == "cleared"


def test_approval_state_rejected_when_any_flag_rejected():
    contract_id = uuid.uuid4()
    run = _make_review_run(contract_id, uuid.uuid4())
    yellow = _make_flag(contract_id, zone="yellow")
    red = _make_flag(contract_id, zone="red")
    approved_exc = _make_exception_row(
        contract_id=contract_id, flag_id=yellow.id, status="approved"
    )
    rejected_exc = _make_exception_row(contract_id=contract_id, flag_id=red.id, status="rejected")
    result = asyncio.run(
        _run_compute_approval_state(run, [yellow, red], [approved_exc, rejected_exc])
    )
    assert result == "rejected"


def test_approval_state_suspended_but_not_approved_counts_as_pending():
    """Task 8.4 / 8.3: a suspended row keeps its underlying status
    (``suspended_at`` set, but still ``requested``) -- it must read as
    ``pending``, never ``cleared`` or ``rejected``."""
    contract_id = uuid.uuid4()
    run = _make_review_run(contract_id, uuid.uuid4())
    flag = _make_flag(contract_id, zone="yellow")
    suspended_exc = _make_exception_row(
        contract_id=contract_id,
        flag_id=flag.id,
        status="requested",
        suspended_at=_NOW,
        suspended_reason="green residual risk",
    )
    result = asyncio.run(_run_compute_approval_state(run, [flag], [suspended_exc]))
    assert result == "pending"


def test_approval_state_quality_failure_zero_rows_never_cleared():
    """A quality-failure run can have zero non-green flags (green zone,
    but ``interference_detected`` forced ``escalated``) and zero exception
    rows -- vacuously "every non-green flag is covered" must not read as
    cleared without at least one row to back it."""
    contract_id = uuid.uuid4()
    run = _make_review_run(contract_id, uuid.uuid4())
    flag = _make_flag(contract_id, zone="green")
    result = asyncio.run(_run_compute_approval_state(run, [flag], []))
    assert result == "pending"


def test_approval_state_pre_approved_flag_with_exception_id_counts_as_cleared():
    """A yellow flag the exception-reuse path (task 6.4) already annotated
    ``pre_approved`` never gets a fresh exception row from the gate -- it
    must still count as covered, and its referenced exception_id counts
    towards "at least one row exists"."""
    contract_id = uuid.uuid4()
    run = _make_review_run(contract_id, uuid.uuid4())
    flag = _make_flag(
        contract_id, zone="yellow", detail={"pre_approved": True, "exception_id": str(uuid.uuid4())}
    )
    result = asyncio.run(_run_compute_approval_state(run, [flag], []))
    assert result == "cleared"


def test_gate_decision_unchanged_by_approval_state_computation():
    """Plan §R3: ``gate_decision`` is never modified by this task's new
    code paths -- a regression check that computing `approval_state`
    leaves the run's own `gate_decision` attribute exactly as it was."""
    contract_id = uuid.uuid4()
    run = _make_review_run(contract_id, uuid.uuid4())
    run.gate_decision = "needs_approval"
    flag = _make_flag(contract_id, zone="yellow")
    asyncio.run(_run_compute_approval_state(run, [flag], []))
    assert run.gate_decision == "needs_approval"


def test_exception_status_attached_to_redline_via_flag_id():
    from app.api.routes import review as review_module
    from app.schemas.redline import RedlineDTO

    contract_id = uuid.uuid4()
    flag_id = uuid.uuid4()
    redline = RedlineDTO(**{**_make_redline_dto(contract_id), "flag_id": flag_id})
    exc = _make_exception_row(contract_id=contract_id, flag_id=flag_id, status="approved")

    async def _run():
        session = _mock_session()
        with patch(
            "app.api.routes.review.exception_repo.list_exceptions_for_contract",
            AsyncMock(return_value=[exc]),
        ):
            return await review_module._attach_exception_status(session, contract_id, [redline])

    result = asyncio.run(_run())
    assert result[0].exception_status == "approved"


def test_exception_status_none_when_redline_has_no_flag():
    from app.api.routes import review as review_module
    from app.schemas.redline import RedlineDTO

    contract_id = uuid.uuid4()
    redline = RedlineDTO(**_make_redline_dto(contract_id))

    async def _run():
        session = _mock_session()
        return await review_module._attach_exception_status(session, contract_id, [redline])

    result = asyncio.run(_run())
    assert result[0].exception_status is None
