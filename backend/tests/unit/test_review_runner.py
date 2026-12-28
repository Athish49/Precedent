"""Tests for app.workflows.review_runner (task 2.4 / P1-E).

review_run_repo.fail_review_run previously had zero callers, so an
exception anywhere in run_pipeline/evaluate_gate left the review_run row
stuck at 'running' forever. review_runner.run_review is the one caller
that fixes this: on any exception it rolls back, re-reads the run, fails
it with the error recorded, commits, and re-raises.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.api.errors import AppError
from app.core.llm.errors import LLMError
from app.db.models.review_run import ReviewRun
from app.db.repositories import review_run_repo
from app.workflows import review_runner
from app.workflows.gate import GateResult

_CONTRACT_ID = uuid.uuid4()
_RUN_ID = uuid.uuid4()
_MODULE = "app.workflows.review_runner"


def _running_run(run_id: uuid.UUID = _RUN_ID, contract_id: uuid.UUID = _CONTRACT_ID) -> ReviewRun:
    return ReviewRun(
        id=run_id,
        contract_id=contract_id,
        trigger="manual",
        status="running",
        started_at=datetime.now(UTC),
    )


def _mock_session() -> AsyncMock:
    session = AsyncMock()
    session.rollback = AsyncMock()
    session.commit = AsyncMock()
    session.flush = AsyncMock()
    return session


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_review_happy_path_no_rollback_or_fail() -> None:
    session = _mock_session()
    gate = GateResult(
        review_run_id=_RUN_ID,
        contract_id=_CONTRACT_ID,
        gate_decision="auto_applied",
        gate_reason={},
        pipeline=AsyncMock(),
    )

    with (
        patch(f"{_MODULE}.run_pipeline", AsyncMock(return_value=AsyncMock(review_run_id=_RUN_ID))),
        patch(f"{_MODULE}.evaluate_gate", AsyncMock(return_value=gate)),
        patch(f"{_MODULE}.review_run_repo.fail_review_run", AsyncMock()) as mock_fail,
    ):
        result = await review_runner.run_review(session, _CONTRACT_ID, "balanced", "manual")

    assert result is gate
    session.rollback.assert_not_called()
    mock_fail.assert_not_called()


# ---------------------------------------------------------------------------
# LLMError mid-S3 (inside run_pipeline, before any PipelineResult exists)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_review_llm_error_in_pipeline_fails_run_via_contract_lookup() -> None:
    session = _mock_session()
    run = _running_run()
    exc = LLMError("redline generation refused")

    latest_run_mock = AsyncMock(return_value=run)
    with (
        patch(f"{_MODULE}.run_pipeline", AsyncMock(side_effect=exc)),
        patch(f"{_MODULE}.review_run_repo.get_latest_running_run", latest_run_mock) as mock_latest,
        patch(f"{_MODULE}.review_run_repo.get_review_run", AsyncMock()) as mock_by_id,
    ):
        with pytest.raises(LLMError):
            await review_runner.run_review(session, _CONTRACT_ID, "balanced", "manual")

    mock_latest.assert_awaited_once_with(session, _CONTRACT_ID)
    mock_by_id.assert_not_called()
    session.rollback.assert_awaited_once()
    session.commit.assert_awaited_once()
    assert run.status == "failed"
    assert run.gate_reason["error_class"] == "LLMError"
    assert run.gate_reason["error"] == "redline generation refused"
    assert run.completed_at is not None


# ---------------------------------------------------------------------------
# Exception inside evaluate_gate (PipelineResult exists, so the run is
# re-read by id rather than by the contract_id fallback)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_review_gate_failure_fails_run_via_id_lookup() -> None:
    session = _mock_session()
    run = _running_run()
    exc = RuntimeError("gate blew up")

    by_id_mock = AsyncMock(return_value=run)
    with (
        patch(f"{_MODULE}.run_pipeline", AsyncMock(return_value=AsyncMock(review_run_id=_RUN_ID))),
        patch(f"{_MODULE}.evaluate_gate", AsyncMock(side_effect=exc)),
        patch(f"{_MODULE}.review_run_repo.get_review_run", by_id_mock) as mock_by_id,
        patch(f"{_MODULE}.review_run_repo.get_latest_running_run", AsyncMock()) as mock_latest,
    ):
        with pytest.raises(RuntimeError):
            await review_runner.run_review(session, _CONTRACT_ID, "balanced", "manual")

    mock_by_id.assert_awaited_once_with(session, _RUN_ID)
    mock_latest.assert_not_called()
    assert run.status == "failed"
    assert run.gate_reason["error_class"] == "RuntimeError"


# ---------------------------------------------------------------------------
# No review_run row ever existed (contract_not_found before creation)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_review_contract_not_found_before_run_created_skips_fail() -> None:
    session = _mock_session()
    exc = AppError(404, "contract_not_found", "nope")

    with (
        patch(f"{_MODULE}.run_pipeline", AsyncMock(side_effect=exc)),
        patch(f"{_MODULE}.review_run_repo.get_latest_running_run", AsyncMock(return_value=None)),
        patch(f"{_MODULE}.review_run_repo.fail_review_run", AsyncMock()) as mock_fail,
    ):
        with pytest.raises(AppError):
            await review_runner.run_review(session, _CONTRACT_ID, "balanced", "manual")

    mock_fail.assert_not_called()
    session.commit.assert_not_called()


# ---------------------------------------------------------------------------
# Never downgrade a run the gate's own internal commit already completed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_review_does_not_fail_an_already_completed_run() -> None:
    session = _mock_session()
    run = _running_run()
    run.status = "completed"
    exc = RuntimeError("raised after the gate's own commit")

    with (
        patch(f"{_MODULE}.run_pipeline", AsyncMock(return_value=AsyncMock(review_run_id=_RUN_ID))),
        patch(f"{_MODULE}.evaluate_gate", AsyncMock(side_effect=exc)),
        patch(f"{_MODULE}.review_run_repo.get_review_run", AsyncMock(return_value=run)),
        patch(f"{_MODULE}.review_run_repo.fail_review_run", AsyncMock()) as mock_fail,
    ):
        with pytest.raises(RuntimeError):
            await review_runner.run_review(session, _CONTRACT_ID, "balanced", "manual")

    mock_fail.assert_not_called()


# ---------------------------------------------------------------------------
# The original exception always wins, even if cleanup itself fails
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_review_rollback_failure_still_raises_original_exception() -> None:
    session = _mock_session()
    session.rollback = AsyncMock(side_effect=RuntimeError("connection is gone"))
    exc = LLMError("original failure")

    with patch(f"{_MODULE}.run_pipeline", AsyncMock(side_effect=exc)):
        with pytest.raises(LLMError, match="original failure"):
            await review_runner.run_review(session, _CONTRACT_ID, "balanced", "manual")


# ---------------------------------------------------------------------------
# review_run_repo.effective_status (the stale-run rule)
# ---------------------------------------------------------------------------


def test_effective_status_stale_running_run_reads_failed() -> None:
    run = _running_run()
    run.started_at = datetime.now(UTC) - timedelta(minutes=31)
    assert review_run_repo.effective_status(run, datetime.now(UTC), 30) == "failed"


def test_effective_status_recent_running_run_reads_running() -> None:
    run = _running_run()
    run.started_at = datetime.now(UTC) - timedelta(minutes=29)
    assert review_run_repo.effective_status(run, datetime.now(UTC), 30) == "running"


def test_effective_status_non_running_status_passes_through() -> None:
    run = _running_run()
    run.status = "completed"
    run.started_at = datetime.now(UTC) - timedelta(minutes=120)
    assert review_run_repo.effective_status(run, datetime.now(UTC), 30) == "completed"


def test_fail_review_run_records_error_and_truncates_message() -> None:
    run = _running_run()
    session = _mock_session()
    long_message = "x" * 1000

    import asyncio

    asyncio.run(review_run_repo.fail_review_run(session, run, ValueError(long_message)))

    assert run.status == "failed"
    assert run.gate_reason["error_class"] == "ValueError"
    assert len(run.gate_reason["error"]) == 500
    assert run.completed_at is not None


# ---------------------------------------------------------------------------
# Task 3.11 / P2-E (part 2): create_running_review_run, run_review_background.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_running_review_run_creates_and_commits() -> None:
    session = _mock_session()
    contract = SimpleNamespace(id=_CONTRACT_ID, current_version_id=uuid.uuid4())

    created: list[ReviewRun] = []

    async def _create(sess, run):
        created.append(run)
        run.id = _RUN_ID
        return run

    with (
        patch(f"{_MODULE}.contract_repo.get_contract", AsyncMock(return_value=contract)),
        patch(f"{_MODULE}.review_run_repo.create_review_run", _create),
    ):
        run = await review_runner.create_running_review_run(session, _CONTRACT_ID, "manual")

    assert run.id == _RUN_ID
    assert run.status == "running"
    assert run.contract_id == _CONTRACT_ID
    assert run.trigger == "manual"
    assert run.contract_version_id == contract.current_version_id
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_running_review_run_404s_when_contract_missing() -> None:
    session = _mock_session()

    with patch(f"{_MODULE}.contract_repo.get_contract", AsyncMock(return_value=None)):
        with pytest.raises(AppError):
            await review_runner.create_running_review_run(session, _CONTRACT_ID, "manual")

    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_run_review_background_uses_factory_and_resumes_existing_run() -> None:
    """The background function opens its own session from the factory and
    resumes the pre-created row by id, rather than creating a new one."""
    session = _mock_session()

    def _factory():
        class _Ctx:
            async def __aenter__(self):
                return session

            async def __aexit__(self, *exc):
                return False

        return _Ctx()

    run = _running_run()
    gate = GateResult(
        review_run_id=_RUN_ID,
        contract_id=_CONTRACT_ID,
        gate_decision="auto_applied",
        gate_reason={},
        pipeline=AsyncMock(),
    )
    pipeline_result = AsyncMock(review_run_id=_RUN_ID)

    get_run_mock = AsyncMock(return_value=run)
    run_pipeline_mock = AsyncMock(return_value=pipeline_result)
    evaluate_gate_mock = AsyncMock(return_value=gate)

    with (
        patch(f"{_MODULE}.review_run_repo.get_review_run", get_run_mock),
        patch(f"{_MODULE}._run_pipeline_for_existing_run", run_pipeline_mock),
        patch(f"{_MODULE}.evaluate_gate", evaluate_gate_mock),
    ):
        await review_runner.run_review_background(
            _factory, _RUN_ID, _CONTRACT_ID, "balanced", "manual"
        )

    get_run_mock.assert_awaited_once_with(session, _RUN_ID)
    run_pipeline_mock.assert_awaited_once_with(session, run, _CONTRACT_ID, "balanced")
    evaluate_gate_mock.assert_awaited_once_with(session, pipeline_result, trigger="manual")


@pytest.mark.asyncio
async def test_run_review_background_marks_run_failed_on_exception() -> None:
    """A failure inside the background pipeline marks the pre-created run
    'failed' with the error recorded, and does not propagate (there is no
    request left to surface it to)."""
    session = _mock_session()

    def _factory():
        class _Ctx:
            async def __aenter__(self):
                return session

            async def __aexit__(self, *exc):
                return False

        return _Ctx()

    run = _running_run()
    exc = RuntimeError("background pipeline blew up")

    get_run_mock = AsyncMock(return_value=run)
    with (
        patch(f"{_MODULE}.review_run_repo.get_review_run", get_run_mock),
        patch(f"{_MODULE}._run_pipeline_for_existing_run", AsyncMock(side_effect=exc)),
        patch(f"{_MODULE}.review_run_repo.fail_review_run", AsyncMock()) as mock_fail,
    ):
        # Must not raise.
        await review_runner.run_review_background(
            _factory, _RUN_ID, _CONTRACT_ID, "balanced", "manual"
        )

    session.rollback.assert_awaited_once()
    mock_fail.assert_awaited_once()
    assert mock_fail.call_args.kwargs.get("error") is exc or mock_fail.call_args.args[-1] is exc


@pytest.mark.asyncio
async def test_run_review_background_logs_and_returns_when_run_row_missing() -> None:
    """If the pre-created row can't be found at all (e.g. a bad run_id),
    the background task logs and returns rather than raising or creating a
    new row."""
    session = _mock_session()

    def _factory():
        class _Ctx:
            async def __aenter__(self):
                return session

            async def __aexit__(self, *exc):
                return False

        return _Ctx()

    with (
        patch(f"{_MODULE}.review_run_repo.get_review_run", AsyncMock(return_value=None)),
        patch(f"{_MODULE}._run_pipeline_for_existing_run", AsyncMock()) as run_pipeline_mock,
    ):
        await review_runner.run_review_background(
            _factory, _RUN_ID, _CONTRACT_ID, "balanced", "manual"
        )

    run_pipeline_mock.assert_not_called()
