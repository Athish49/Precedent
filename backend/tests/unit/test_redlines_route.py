"""Unit tests for S3 Redlines API endpoints (T-051).

All DB and service calls are mocked — no real database or LLM.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.api.routes.redlines import _get_session
from app.db.models.redline import Redline
from app.main import app

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_CONTRACT_ID = uuid.uuid4()
_REDLINE_ID = uuid.uuid4()
_CLAUSE_ID = uuid.uuid4()
_FLAG_ID = uuid.uuid4()


def _make_redline(
    redline_id: uuid.UUID = _REDLINE_ID,
    contract_id: uuid.UUID = _CONTRACT_ID,
    clause_id: uuid.UUID = _CLAUSE_ID,
    flag_id: uuid.UUID = _FLAG_ID,
    stance_mode: str = "balanced",
    position: str = "preferred",
    status: str = "proposed",
) -> MagicMock:
    r = MagicMock(spec=Redline)
    r.id = redline_id
    r.contract_id = contract_id
    r.clause_id = clause_id
    r.flag_id = flag_id
    r.stance_mode = stance_mode
    r.position = position
    r.replacement_text = "Revised clause text."
    r.tracked_changes = [
        {
            "op": "equal",
            "text": "Revised",
            "old_start": 0,
            "old_end": 7,
            "new_start": 0,
            "new_end": 7,
        }
    ]
    r.alternatives = [{"label": "fallback", "text": "Alternative text."}]
    r.explanation = "The original clause imposed unlimited liability."
    r.counterparty_comment = "This limits our exposure appropriately."
    r.rationale = {"flag_type": "liability", "flag_severity": "high"}
    r.status = status
    r.created_at = _NOW
    # Task 5.11 / P2-J: RedlineDTO now reads these real Redline columns
    # directly. A MagicMock(spec=Redline) auto-generates a child MagicMock
    # for any attribute left unset (unlike a real, unconstructed ORM
    # column, which would be None) -- left unset, RedlineDTO.model_validate
    # would try (and fail) to parse that MagicMock as a UUID.
    r.position_id = None
    r.objection_id = None
    r.analysis_run_id = None
    r.review_run_id = None
    return r


@asynccontextmanager
async def _nested_transaction():
    """No-op stand-in for ``AsyncSession.begin_nested()`` (task 3.8 /
    plan P1-C's per-flag SAVEPOINT). A bare ``AsyncMock()``'s auto-generated
    ``begin_nested()`` returns a coroutine, not an async context manager,
    so this is wired in explicitly below."""
    yield


mock_session = AsyncMock()
mock_session.commit = AsyncMock()
mock_session.begin_nested = MagicMock(side_effect=_nested_transaction)


async def _mock_get_session():
    yield mock_session


client = TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _override_get_session():
    app.dependency_overrides[_get_session] = _mock_get_session
    try:
        yield
    finally:
        app.dependency_overrides.pop(_get_session, None)


# ── GET /api/redlines/{contract_id} ───────────────────────────────────────────


def test_get_redlines_returns_list() -> None:
    """Task 3.8 / plan §B4: defaults to the contract's current run, not
    every run's redlines ever generated."""
    redline = _make_redline()
    current_run = SimpleNamespace(id=uuid.uuid4())
    with (
        patch(
            "app.api.routes.redlines.analysis_repo.get_current_run",
            new=AsyncMock(return_value=current_run),
        ),
        patch(
            "app.db.repositories.redline_repo.get_redlines_for_run",
            new=AsyncMock(return_value=[redline]),
        ) as get_mock,
    ):
        response = client.get(f"/api/redlines/{_CONTRACT_ID}")

    assert response.status_code == 200
    body = response.json()
    assert "redlines" in body
    assert len(body["redlines"]) == 1
    assert body["redlines"][0]["status"] == "proposed"
    assert body["redlines"][0]["stance_mode"] == "balanced"
    assert get_mock.call_args.args[2] == current_run.id


def test_get_redlines_empty() -> None:
    with (
        patch(
            "app.api.routes.redlines.analysis_repo.get_current_run",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "app.db.repositories.redline_repo.get_redlines_for_run",
            new=AsyncMock(return_value=[]),
        ),
    ):
        response = client.get(f"/api/redlines/{_CONTRACT_ID}")

    assert response.status_code == 200
    assert response.json() == {"redlines": [], "skipped": [], "failed": [], "assumptions": []}


def test_get_redlines_explicit_run_id_overrides_current_run() -> None:
    """?run_id= picks a different (e.g. historical) run explicitly,
    without even consulting get_current_run."""
    redline = _make_redline()
    other_run_id = uuid.uuid4()
    with (
        patch("app.api.routes.redlines.analysis_repo.get_current_run") as current_run_mock,
        patch(
            "app.db.repositories.redline_repo.get_redlines_for_run",
            new=AsyncMock(return_value=[redline]),
        ) as get_mock,
    ):
        response = client.get(f"/api/redlines/{_CONTRACT_ID}", params={"run_id": str(other_run_id)})

    assert response.status_code == 200
    assert len(response.json()["redlines"]) == 1
    assert get_mock.call_args.args[2] == other_run_id
    current_run_mock.assert_not_called()


def test_get_redlines_no_current_run_scopes_to_null_run_id() -> None:
    """With no ?run_id= and no current analysis_run, the GET is scoped to
    the NULL-run grain (consistent with generate_for_flags's own
    analysis_run_id=None scoping), not every run ever."""
    with (
        patch(
            "app.api.routes.redlines.analysis_repo.get_current_run",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "app.db.repositories.redline_repo.get_redlines_for_run",
            new=AsyncMock(return_value=[]),
        ) as get_mock,
    ):
        response = client.get(f"/api/redlines/{_CONTRACT_ID}")

    assert response.status_code == 200
    assert get_mock.call_args.args[2] is None


# ── POST /api/redlines/{redline_id}/toggle-fallback ───────────────────────────


def test_toggle_fallback_not_found() -> None:
    with patch(
        "app.db.repositories.redline_repo.get_redline_for_update",
        new=AsyncMock(return_value=None),
    ):
        response = client.post(f"/api/redlines/{_REDLINE_ID}/toggle-fallback")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_toggle_fallback_success() -> None:
    redline = _make_redline(position="fallback")
    mock_clause = MagicMock()
    mock_clause.text = "Original clause text."

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.clause_repo.get_clause",
            new=AsyncMock(return_value=mock_clause),
        ),
        patch(
            "app.services.redline.operations.toggle_fallback",
            new=AsyncMock(return_value=redline),
        ),
    ):
        response = client.post(f"/api/redlines/{_REDLINE_ID}/toggle-fallback")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == str(_REDLINE_ID)
    assert body["position"] == "fallback"


def test_toggle_fallback_null_clause_id_returns_409() -> None:
    # C9: a redline with a NULL clause_id (e.g. survives a forced reprocess)
    # must not reach clause.text and crash with a 500.
    redline = _make_redline(clause_id=None)

    with patch(
        "app.db.repositories.redline_repo.get_redline_for_update",
        new=AsyncMock(return_value=redline),
    ):
        response = client.post(f"/api/redlines/{_REDLINE_ID}/toggle-fallback")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "clause_gone"


def test_toggle_fallback_clause_gone_returns_409() -> None:
    # clause_id is set but the clause row itself is gone.
    redline = _make_redline()

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.clause_repo.get_clause",
            new=AsyncMock(return_value=None),
        ),
    ):
        response = client.post(f"/api/redlines/{_REDLINE_ID}/toggle-fallback")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "clause_gone"


# ── POST /api/redlines/{redline_id}/jump-to-rung ──────────────────────────────


def test_jump_to_rung_not_found() -> None:
    with patch(
        "app.db.repositories.redline_repo.get_redline_for_update",
        new=AsyncMock(return_value=None),
    ):
        response = client.post(f"/api/redlines/{_REDLINE_ID}/jump-to-rung", json={"rung": 2})

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_jump_to_rung_success() -> None:
    redline = _make_redline(position="fallback_2")
    mock_clause = MagicMock()
    mock_clause.text = "Original clause text."

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.clause_repo.get_clause",
            new=AsyncMock(return_value=mock_clause),
        ),
        patch(
            "app.services.redline.operations.jump_to_rung",
            new=AsyncMock(return_value=redline),
        ) as jump_mock,
    ):
        response = client.post(f"/api/redlines/{_REDLINE_ID}/jump-to-rung", json={"rung": 2})

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == str(_REDLINE_ID)
    assert body["position"] == "fallback_2"
    assert jump_mock.call_args.args[3] == 2
    assert jump_mock.call_args.kwargs == {
        "confirm": False,
        "heading_text": mock_clause.heading_text,
    }


def test_jump_to_rung_null_clause_id_returns_409() -> None:
    redline = _make_redline(clause_id=None)

    with patch(
        "app.db.repositories.redline_repo.get_redline_for_update",
        new=AsyncMock(return_value=redline),
    ):
        response = client.post(f"/api/redlines/{_REDLINE_ID}/jump-to-rung", json={"rung": 1})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "clause_gone"


def test_jump_to_rung_invalid_rung_returns_409() -> None:
    from app.services.redline import operations as ops_module

    redline = _make_redline()
    mock_clause = MagicMock()
    mock_clause.text = "Original clause text."

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.clause_repo.get_clause",
            new=AsyncMock(return_value=mock_clause),
        ),
        patch(
            "app.services.redline.operations.jump_to_rung",
            new=AsyncMock(side_effect=ops_module.InvalidRungError("no such rung")),
        ),
    ):
        response = client.post(f"/api/redlines/{_REDLINE_ID}/jump-to-rung", json={"rung": 99})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "invalid_rung"


def test_jump_to_rung_needs_confirm_returns_409() -> None:
    from app.services.redline import operations as ops_module

    redline = _make_redline()
    mock_clause = MagicMock()
    mock_clause.text = "Original clause text."

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.clause_repo.get_clause",
            new=AsyncMock(return_value=mock_clause),
        ),
        patch(
            "app.services.redline.operations.jump_to_rung",
            new=AsyncMock(side_effect=ops_module.NeedsConfirmError("needs confirm")),
        ),
    ):
        response = client.post(f"/api/redlines/{_REDLINE_ID}/jump-to-rung", json={"rung": 2})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "needs_confirm"


def test_jump_to_rung_after_accept_returns_409_not_proposed() -> None:
    from app.services.redline import operations as ops_module

    redline = _make_redline(status="accepted")
    mock_clause = MagicMock()
    mock_clause.text = "Original clause text."

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.clause_repo.get_clause",
            new=AsyncMock(return_value=mock_clause),
        ),
        patch(
            "app.services.redline.operations.jump_to_rung",
            new=AsyncMock(side_effect=ops_module.RedlineNotProposedError("not proposed")),
        ),
    ):
        response = client.post(f"/api/redlines/{_REDLINE_ID}/jump-to-rung", json={"rung": 1})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "not_proposed"


# ── POST /api/redlines/{redline_id}/refine ────────────────────────────────────


def test_refine_not_found() -> None:
    with patch(
        "app.db.repositories.redline_repo.get_redline_for_update",
        new=AsyncMock(return_value=None),
    ):
        response = client.post(
            f"/api/redlines/{_REDLINE_ID}/refine",
            json={"instruction": "Make it shorter."},
        )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_refine_success() -> None:
    redline = _make_redline()
    mock_clause = MagicMock()
    mock_clause.text = "Original clause text."

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.clause_repo.get_clause",
            new=AsyncMock(return_value=mock_clause),
        ),
        patch(
            "app.services.redline.operations.refine",
            new=AsyncMock(return_value=redline),
        ),
    ):
        response = client.post(
            f"/api/redlines/{_REDLINE_ID}/refine",
            json={"instruction": "Make it shorter."},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == str(_REDLINE_ID)


def test_refine_null_clause_id_returns_409() -> None:
    # C9: a redline with a NULL clause_id must not reach clause.text and
    # crash with a 500.
    redline = _make_redline(clause_id=None)

    with patch(
        "app.db.repositories.redline_repo.get_redline_for_update",
        new=AsyncMock(return_value=redline),
    ):
        response = client.post(
            f"/api/redlines/{_REDLINE_ID}/refine",
            json={"instruction": "Make it shorter."},
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "clause_gone"


def test_refine_clause_gone_returns_409() -> None:
    redline = _make_redline()

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.clause_repo.get_clause",
            new=AsyncMock(return_value=None),
        ),
    ):
        response = client.post(
            f"/api/redlines/{_REDLINE_ID}/refine",
            json={"instruction": "Make it shorter."},
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "clause_gone"


# ── POST /api/redlines/{redline_id}/decision ──────────────────────────────────


def test_decision_not_found() -> None:
    with patch(
        "app.db.repositories.redline_repo.get_redline_for_update",
        new=AsyncMock(return_value=None),
    ):
        response = client.post(
            f"/api/redlines/{_REDLINE_ID}/decision",
            json={"outcome": "accepted"},
        )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_decision_success() -> None:
    redline = _make_redline(status="accepted")
    redline.contract_id = _CONTRACT_ID

    mock_contract = MagicMock()
    mock_contract.counterparty_id = uuid.uuid4()

    mock_clause = MagicMock()
    mock_clause.clause_type = "liability"

    mock_event = MagicMock()

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.contract_repo.get_contract",
            new=AsyncMock(return_value=mock_contract),
        ),
        patch(
            "app.db.repositories.clause_repo.get_clause",
            new=AsyncMock(return_value=mock_clause),
        ),
        patch(
            "app.services.redline.operations.record_decision",
            new=AsyncMock(return_value=(redline, mock_event)),
        ),
    ):
        response = client.post(
            f"/api/redlines/{_REDLINE_ID}/decision",
            json={"outcome": "accepted"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == str(_REDLINE_ID)
    assert body["status"] == "accepted"


def test_decision_modified_requires_final_text_returns_422() -> None:
    response = client.post(
        f"/api/redlines/{_REDLINE_ID}/decision",
        json={"outcome": "modified"},
    )
    assert response.status_code == 422


def test_decision_modified_missing_clause_returns_409_clause_gone() -> None:
    redline = _make_redline(clause_id=None)
    mock_contract = MagicMock()
    mock_contract.counterparty_id = uuid.uuid4()

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.contract_repo.get_contract",
            new=AsyncMock(return_value=mock_contract),
        ),
    ):
        response = client.post(
            f"/api/redlines/{_REDLINE_ID}/decision",
            json={"outcome": "modified", "final_text": "Edited text."},
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "clause_gone"


def test_decision_accepted_with_edited_final_text_and_missing_clause_returns_409_clause_gone() -> (
    None
):
    """Gap 7: the server promotes accepted+different-final_text to the
    "modified" path -- a missing clause must get the same 409 that
    outcome="modified" gets, never a 500 from operations.record_decision's
    own ValueError leaking past the route."""
    redline = _make_redline(clause_id=None)
    mock_contract = MagicMock()
    mock_contract.counterparty_id = uuid.uuid4()

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.contract_repo.get_contract",
            new=AsyncMock(return_value=mock_contract),
        ),
    ):
        response = client.post(
            f"/api/redlines/{_REDLINE_ID}/decision",
            json={"outcome": "accepted", "final_text": "An edited replacement, not the original."},
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "clause_gone"


def test_decision_modified_success_passes_original_clause_text() -> None:
    redline = _make_redline(status="accepted")
    redline.contract_id = _CONTRACT_ID

    mock_contract = MagicMock()
    mock_contract.counterparty_id = uuid.uuid4()

    mock_clause = MagicMock()
    mock_clause.clause_type = "liability"
    mock_clause.text = "Original clause text."

    mock_event = MagicMock()

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.contract_repo.get_contract",
            new=AsyncMock(return_value=mock_contract),
        ),
        patch(
            "app.db.repositories.clause_repo.get_clause",
            new=AsyncMock(return_value=mock_clause),
        ),
        patch(
            "app.services.redline.operations.record_decision",
            new=AsyncMock(return_value=(redline, mock_event)),
        ) as record_mock,
    ):
        response = client.post(
            f"/api/redlines/{_REDLINE_ID}/decision",
            json={"outcome": "modified", "final_text": "Edited text."},
        )

    assert response.status_code == 200
    assert record_mock.call_args.kwargs["original_clause_text"] == "Original clause text."
    assert record_mock.call_args.args[4] == "modified"
    assert record_mock.call_args.args[5] == "Edited text."


# ── P1-D: typed outcome/stance_mode -> 422 on a bad value ────────────────────


def test_decision_bad_outcome_returns_422() -> None:
    response = client.post(
        f"/api/redlines/{_REDLINE_ID}/decision",
        json={"outcome": "maybe"},
    )
    assert response.status_code == 422


def test_generate_redlines_bad_stance_mode_returns_422() -> None:
    response = client.post(
        f"/api/redlines/{_CONTRACT_ID}",
        json={"stance_mode": "aggressive"},
    )
    assert response.status_code == 422


# ── P1-D: toggle/refine/decision only operate on a 'proposed' redline ────────


def test_toggle_fallback_after_accept_returns_409_not_proposed() -> None:
    redline = _make_redline(status="accepted")
    mock_clause = MagicMock()
    mock_clause.text = "Original clause text."

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.clause_repo.get_clause",
            new=AsyncMock(return_value=mock_clause),
        ),
    ):
        response = client.post(f"/api/redlines/{_REDLINE_ID}/toggle-fallback")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "not_proposed"


def test_refine_after_accept_returns_409_not_proposed() -> None:
    redline = _make_redline(status="rejected")
    mock_clause = MagicMock()
    mock_clause.text = "Original clause text."

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.clause_repo.get_clause",
            new=AsyncMock(return_value=mock_clause),
        ),
    ):
        response = client.post(
            f"/api/redlines/{_REDLINE_ID}/refine",
            json={"instruction": "Make it shorter."},
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "not_proposed"


def test_decision_second_decision_returns_409_not_proposed() -> None:
    redline = _make_redline(status="accepted")
    mock_contract = MagicMock()
    mock_contract.counterparty_id = uuid.uuid4()
    mock_clause = MagicMock()
    mock_clause.clause_type = "liability"

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.contract_repo.get_contract",
            new=AsyncMock(return_value=mock_contract),
        ),
        patch(
            "app.db.repositories.clause_repo.get_clause",
            new=AsyncMock(return_value=mock_clause),
        ),
    ):
        response = client.post(
            f"/api/redlines/{_REDLINE_ID}/decision",
            json={"outcome": "rejected"},
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "not_proposed"


def test_concurrent_decisions_on_same_redline_serialise() -> None:
    """Simulates ``SELECT ... FOR UPDATE`` serialisation the same way task
    8.3's ``test_concurrent_approvals_one_succeeds_one_409`` does: both
    requests "load" the same shared redline object. The first request's
    status mutation (in place, on that shared object) is visible to the
    second request's load, which then hits the not-proposed guard instead
    of racing past it and creating a second decision_event/exception."""
    redline = _make_redline(status="proposed")
    mock_contract = MagicMock()
    mock_contract.counterparty_id = uuid.uuid4()
    mock_clause = MagicMock()
    mock_clause.clause_type = "liability"

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.contract_repo.get_contract",
            new=AsyncMock(return_value=mock_contract),
        ),
        patch(
            "app.db.repositories.clause_repo.get_clause",
            new=AsyncMock(return_value=mock_clause),
        ),
        patch(
            "app.services.redline.operations.playbook_repo.get_rule_position",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "app.services.redline.operations.nms_repo.create_decision_event",
            new=AsyncMock(side_effect=lambda s, e: e),
        ),
        # Bug fix (this task): every outcome's own final gate-reconciliation
        # sweep now loads the redline's flag via `session.get` -- see
        # `test_decision_reject_with_interference_needs_no_acknowledge`'s
        # own comment on this same shared, bare `mock_session`.
        patch.object(mock_session, "get", new=AsyncMock(return_value=None)),
    ):
        first = client.post(f"/api/redlines/{_REDLINE_ID}/decision", json={"outcome": "accepted"})
        second = client.post(f"/api/redlines/{_REDLINE_ID}/decision", json={"outcome": "rejected"})

    assert first.status_code == 200
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "not_proposed"


# ── task 5.11 / P2-K: accept-with-signal requires acknowledge_warnings ──────


def test_decision_accept_with_interference_no_acknowledge_returns_409() -> None:
    redline = _make_redline(status="proposed")
    redline.rationale = {"interference_detected": True}
    mock_contract = MagicMock()
    mock_contract.counterparty_id = uuid.uuid4()
    mock_clause = MagicMock()
    mock_clause.clause_type = "liability"

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.contract_repo.get_contract",
            new=AsyncMock(return_value=mock_contract),
        ),
        patch(
            "app.db.repositories.clause_repo.get_clause",
            new=AsyncMock(return_value=mock_clause),
        ),
        patch(
            "app.services.redline.operations.playbook_repo.get_rule_position",
            new=AsyncMock(return_value=None),
        ),
    ):
        response = client.post(
            f"/api/redlines/{_REDLINE_ID}/decision",
            json={"outcome": "accepted"},
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "acknowledge_required"
    # No state change on refusal.
    assert redline.status == "proposed"


def test_decision_accept_with_interference_and_acknowledge_warnings_succeeds() -> None:
    redline = _make_redline(status="proposed")
    redline.rationale = {"interference_detected": True}
    mock_contract = MagicMock()
    mock_contract.counterparty_id = uuid.uuid4()
    mock_clause = MagicMock()
    mock_clause.clause_type = "liability"

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.contract_repo.get_contract",
            new=AsyncMock(return_value=mock_contract),
        ),
        patch(
            "app.db.repositories.clause_repo.get_clause",
            new=AsyncMock(return_value=mock_clause),
        ),
        patch(
            "app.services.redline.operations.playbook_repo.get_rule_position",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "app.services.redline.operations.nms_repo.create_decision_event",
            new=AsyncMock(side_effect=lambda s, e: e),
        ),
        # Bug fix (this task): see
        # `test_decision_reject_with_interference_needs_no_acknowledge`'s
        # own comment on this same shared, bare `mock_session`.
        patch.object(mock_session, "get", new=AsyncMock(return_value=None)),
    ):
        response = client.post(
            f"/api/redlines/{_REDLINE_ID}/decision",
            json={"outcome": "accepted", "acknowledge_warnings": True},
        )

    assert response.status_code == 200
    assert response.json()["status"] == "accepted"


def test_decision_reject_with_interference_needs_no_acknowledge() -> None:
    """Rejecting a flawed redline is never gated -- only accepting one is."""
    redline = _make_redline(status="proposed")
    redline.rationale = {"interference_detected": True, "unanchored": True}
    mock_contract = MagicMock()
    mock_contract.counterparty_id = uuid.uuid4()
    mock_clause = MagicMock()
    mock_clause.clause_type = "liability"

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.contract_repo.get_contract",
            new=AsyncMock(return_value=mock_contract),
        ),
        patch(
            "app.db.repositories.clause_repo.get_clause",
            new=AsyncMock(return_value=mock_clause),
        ),
        patch(
            "app.services.redline.operations.playbook_repo.get_rule_position",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "app.services.redline.operations.nms_repo.create_decision_event",
            new=AsyncMock(side_effect=lambda s, e: e),
        ),
        # Bug fix (this task): a "rejected" outcome now also reconciles
        # (withdraws) any gate-opened exception for the redline's own
        # flag, via `session.get(Flag, ...)` -- the shared, bare
        # `mock_session` at module scope has no `.get` configured at all,
        # which would otherwise make this new lookup return an
        # auto-generated (truthy, non-`None`) child mock and crash deeper
        # in. Scoped to this one test via `patch.object` so it doesn't
        # leak into any other test sharing `mock_session`.
        patch.object(mock_session, "get", new=AsyncMock(return_value=None)),
    ):
        response = client.post(
            f"/api/redlines/{_REDLINE_ID}/decision",
            json={"outcome": "rejected"},
        )

    assert response.status_code == 200
    assert response.json()["status"] == "rejected"


def test_decision_accept_with_no_signals_needs_no_acknowledge() -> None:
    """Default `acknowledge_warnings=False` is fine when there is nothing
    to acknowledge."""
    redline = _make_redline(status="proposed")
    redline.rationale = {}
    mock_contract = MagicMock()
    mock_contract.counterparty_id = uuid.uuid4()
    mock_clause = MagicMock()
    mock_clause.clause_type = "liability"

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.contract_repo.get_contract",
            new=AsyncMock(return_value=mock_contract),
        ),
        patch(
            "app.db.repositories.clause_repo.get_clause",
            new=AsyncMock(return_value=mock_clause),
        ),
        patch(
            "app.services.redline.operations.playbook_repo.get_rule_position",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "app.services.redline.operations.nms_repo.create_decision_event",
            new=AsyncMock(side_effect=lambda s, e: e),
        ),
        # Bug fix (this task): see
        # `test_decision_reject_with_interference_needs_no_acknowledge`'s
        # own comment on this same shared, bare `mock_session`.
        patch.object(mock_session, "get", new=AsyncMock(return_value=None)),
    ):
        response = client.post(
            f"/api/redlines/{_REDLINE_ID}/decision",
            json={"outcome": "accepted"},
        )

    assert response.status_code == 200
    assert response.json()["status"] == "accepted"


# ── P2-K: record-decision clause_type fallback to the flag's own clause_type ─


def test_decision_clause_gone_uses_flag_clause_type_fallback() -> None:
    """C9's 409 clause_gone is toggle/refine-only -- the decision path must
    still go through, using the flag's own clause_type (task 1.6's FlagDTO
    field) instead of writing the empty-string placeholder (P2-K)."""
    redline = _make_redline(status="proposed", clause_id=None)
    mock_contract = MagicMock()
    mock_contract.counterparty_id = None
    mock_flag = SimpleNamespace(clause_type="indemnification", detail={})

    captured: dict[str, str] = {}

    async def fake_record_decision(
        session,
        r,
        counterparty_id,
        clause_type,
        outcome,
        final_text,
        acknowledge_warnings=False,
        original_clause_text=None,
        clause_heading_text=None,
    ):
        captured["clause_type"] = clause_type
        return r, MagicMock()

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.contract_repo.get_contract",
            new=AsyncMock(return_value=mock_contract),
        ),
        patch.object(mock_session, "get", new=AsyncMock(return_value=mock_flag)),
        patch("app.services.redline.operations.record_decision", new=fake_record_decision),
    ):
        response = client.post(
            f"/api/redlines/{_REDLINE_ID}/decision",
            json={"outcome": "accepted"},
        )

    assert response.status_code == 200
    assert captured["clause_type"] == "indemnification"


def test_decision_clause_gone_falls_back_to_detail_clause_type() -> None:
    redline = _make_redline(status="proposed", clause_id=None)
    mock_contract = MagicMock()
    mock_contract.counterparty_id = None
    mock_flag = SimpleNamespace(clause_type=None, detail={"clause_type": "privacy"})

    captured: dict[str, str] = {}

    async def fake_record_decision(
        session,
        r,
        counterparty_id,
        clause_type,
        outcome,
        final_text,
        acknowledge_warnings=False,
        original_clause_text=None,
        clause_heading_text=None,
    ):
        captured["clause_type"] = clause_type
        return r, MagicMock()

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.contract_repo.get_contract",
            new=AsyncMock(return_value=mock_contract),
        ),
        patch.object(mock_session, "get", new=AsyncMock(return_value=mock_flag)),
        patch("app.services.redline.operations.record_decision", new=fake_record_decision),
    ):
        response = client.post(
            f"/api/redlines/{_REDLINE_ID}/decision",
            json={"outcome": "accepted"},
        )

    assert response.status_code == 200
    assert captured["clause_type"] == "privacy"


def test_decision_clause_gone_no_flag_falls_back_to_empty_string() -> None:
    redline = _make_redline(status="proposed", clause_id=None, flag_id=None)
    mock_contract = MagicMock()
    mock_contract.counterparty_id = None

    captured: dict[str, str] = {}

    async def fake_record_decision(
        session,
        r,
        counterparty_id,
        clause_type,
        outcome,
        final_text,
        acknowledge_warnings=False,
        original_clause_text=None,
        clause_heading_text=None,
    ):
        captured["clause_type"] = clause_type
        return r, MagicMock()

    with (
        patch(
            "app.db.repositories.redline_repo.get_redline_for_update",
            new=AsyncMock(return_value=redline),
        ),
        patch(
            "app.db.repositories.contract_repo.get_contract",
            new=AsyncMock(return_value=mock_contract),
        ),
        patch("app.services.redline.operations.record_decision", new=fake_record_decision),
    ):
        response = client.post(
            f"/api/redlines/{_REDLINE_ID}/decision",
            json={"outcome": "accepted"},
        )

    assert response.status_code == 200
    assert captured["clause_type"] == ""


# ── POST /api/redlines/{contract_id}: preferred-language fallback (task 5.5) ──


def _position_response(kind: str, rung: int | None, language: str):
    from app.schemas.playbook import RulePositionResponse

    return RulePositionResponse(
        id=uuid.uuid4(),
        rule_id=uuid.uuid4(),
        kind=kind,
        rung=rung,
        label=kind,
        language=language,
        summary=None,
        zone="green",
        approver_role_id=None,
        conditions=None,
        give_get=None,
        internal_note=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _generate_with_rule(rule: object | None) -> MagicMock:
    """POST /api/redlines/{id} over one flagged 'indemnification' clause with
    *rule* as its resolved rule; return the generate_redline mock.

    The per-flag body now lives in app.services.redline.generate, so most
    of the per-flag pieces are patched there; only the route-level lookups
    (contract/flags/current_run) are patched on the route module.

    C10: generate.py looks a flag's rule up by the flag's own ``rule_key``
    via the real ``rules_by_rule_key``/``rule_for_flag`` -- the old
    clause-type fallback (``rules_by_clause_type``) is never consulted for a
    flag that carries no ``rule_key``. So *rule*, when given, is wired in
    through ``routing.resolve``'s returned ``rules`` list with a matching
    ``flag.rule_key``, not through the (now otherwise-unused)
    ``rules_by_clause_type`` patch below.
    """
    from types import SimpleNamespace

    from app.schemas.analysis import FlagDTO

    mod = "app.api.routes.redlines"
    gm = "app.services.redline.generate"
    contract = MagicMock()
    contract.counterparty_id = None
    contract.contract_type = "nda"
    contract.party_role = "vendor"
    contract.paper_origin = "own"
    contract.context = None
    rule_key = None
    if rule is not None:
        rule.rule_key = getattr(rule, "rule_key", None) or "indemnification.rule"
        rule.clause_type = getattr(rule, "clause_type", None) or "indemnification"
        rule_key = rule.rule_key
    flag = FlagDTO(
        id=_FLAG_ID,
        contract_id=_CONTRACT_ID,
        clause_id=_CLAUSE_ID,
        flag_type="deviation",
        severity="high",
        source="deterministic",
        char_start=0,
        char_end=10,
        detail={},
        matched_rule_id=None,
        created_at=_NOW,
        rule_key=rule_key,
    )
    clause = SimpleNamespace(
        id=_CLAUSE_ID, clause_type="indemnification", text="Clause text.", char_start=0
    )
    redline_out = MagicMock(replacement_text="Revised.")
    generate = MagicMock(return_value=redline_out)
    rules = {"indemnification": rule} if rule is not None else {}
    resolved = MagicMock()
    resolved.rules = [rule] if rule is not None else []

    with (
        patch(f"{mod}.contract_repo.get_contract", new=AsyncMock(return_value=contract)),
        patch(f"{mod}.analysis_repo.get_flags_for_contract", new=AsyncMock(return_value=[flag])),
        patch(f"{mod}.analysis_repo.get_current_run", new=AsyncMock(return_value=None)),
        patch(f"{gm}.redline_repo.delete_proposed_for_clause_in_run", new=AsyncMock()),
        patch(
            f"{gm}.redline_repo.get_existing_redline_for_clause", new=AsyncMock(return_value=None)
        ),
        patch(f"{gm}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
        patch(f"{gm}.routing.rules_by_clause_type", return_value=rules),
        patch(f"{gm}.stance.queue_clauses", return_value=[flag]),
        patch(f"{gm}.clause_repo.get_clauses_for_contract", new=AsyncMock(return_value=[clause])),
        patch(f"{gm}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{gm}.llm_call.generate_redline", new=generate),
        patch(f"{gm}.render.render", return_value=MagicMock()),
        patch(
            f"{gm}.persist.persist_redline",
            new=AsyncMock(return_value=(_make_redline(), MagicMock())),
        ),
    ):
        response = client.post(f"/api/redlines/{_CONTRACT_ID}", json={"stance_mode": "balanced"})
    assert response.status_code == 200
    return generate


def test_generate_redlines_twice_clears_prior_proposed_redline_for_same_clause_in_run() -> None:
    """Task 3.8 / plan P1-C (was task 4.7, now re-scoped by clause + status
    instead of flag): calling the endpoint twice for the same clause within
    the same analysis_run deletes the prior *proposed* redline before
    inserting the new one, keyed on (contract_id, analysis_run_id,
    clause_id) — not a growing pile, and never a non-proposed row."""
    from types import SimpleNamespace

    from app.schemas.analysis import FlagDTO

    mod = "app.api.routes.redlines"
    gm = "app.services.redline.generate"
    run_id = uuid.uuid4()
    contract = MagicMock()
    contract.id = _CONTRACT_ID
    contract.counterparty_id = None
    contract.contract_type = "nda"
    contract.party_role = "vendor"
    contract.paper_origin = "own"
    contract.context = None
    contract.current_version_id = uuid.uuid4()
    # Not stale: the flag's own analysis_run_id matches the current run
    # (task 3.8's stale-version guard compares the two).
    flag = FlagDTO(
        id=_FLAG_ID,
        contract_id=_CONTRACT_ID,
        clause_id=_CLAUSE_ID,
        flag_type="deviation",
        severity="high",
        source="deterministic",
        char_start=0,
        char_end=10,
        detail={},
        matched_rule_id=None,
        created_at=_NOW,
        analysis_run_id=run_id,
    )
    clause = SimpleNamespace(
        id=_CLAUSE_ID, clause_type="indemnification", text="Clause text.", char_start=0
    )
    current_run = SimpleNamespace(id=run_id, playbook_version_ids=[])
    delete_mock = AsyncMock()
    persist_mock = AsyncMock(return_value=(_make_redline(), MagicMock()))

    with (
        patch(f"{mod}.contract_repo.get_contract", new=AsyncMock(return_value=contract)),
        patch(f"{mod}.analysis_repo.get_flags_for_contract", new=AsyncMock(return_value=[flag])),
        patch(f"{mod}.analysis_repo.get_current_run", new=AsyncMock(return_value=current_run)),
        patch(f"{gm}.redline_repo.delete_proposed_for_clause_in_run", new=delete_mock),
        patch(
            f"{gm}.redline_repo.get_existing_redline_for_clause", new=AsyncMock(return_value=None)
        ),
        patch(f"{gm}.routing.resolve_pinned", new=AsyncMock(return_value=MagicMock())),
        patch(f"{gm}.routing.rules_by_clause_type", return_value={}),
        patch(f"{gm}.stance.queue_clauses", return_value=[flag]),
        patch(f"{gm}.clause_repo.get_clauses_for_contract", new=AsyncMock(return_value=[clause])),
        patch(f"{gm}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{gm}.llm_call.generate_redline", return_value=MagicMock(replacement_text="x")),
        patch(f"{gm}.render.render", return_value=MagicMock()),
        patch(f"{gm}.persist.persist_redline", new=persist_mock),
    ):
        for _ in range(2):
            response = client.post(
                f"/api/redlines/{_CONTRACT_ID}", json={"stance_mode": "balanced"}
            )
            assert response.status_code == 200

    assert delete_mock.call_count == 2
    for call in delete_mock.call_args_list:
        assert call.args[1] == _CONTRACT_ID
        assert call.args[2] == run_id
        assert call.args[3] == _CLAUSE_ID
    # Every persist call carries the current run's id, not NULL.
    for call in persist_mock.call_args_list:
        assert call.kwargs["analysis_run_id"] == run_id


def test_generate_redlines_preferred_language_from_rung_zero_position() -> None:
    """With no kind='preferred' position, the rung-0 position's language
    feeds redline generation. The legacy column fallback is gone."""
    from types import SimpleNamespace

    rule = SimpleNamespace(
        positions=[_position_response("acceptable_variant", 0, "Rung zero text.")],
        objections=[],
    )
    generate = _generate_with_rule(rule)
    assert generate.call_args.args[2] == "Rung zero text."


def test_generate_redlines_preferred_language_none_without_rung_zero() -> None:
    from types import SimpleNamespace

    rule = SimpleNamespace(
        positions=[_position_response("fallback", 1, "Fallback.")], objections=[]
    )
    assert _generate_with_rule(rule).call_args.args[2] is None
    assert _generate_with_rule(None).call_args.args[2] is None


# ── POST /api/redlines/{contract_id}: ladder chosen by the flag's rule_key ────


def _generate_with_family(flag_rule_key: str | None) -> tuple[MagicMock, AsyncMock, list]:
    """Two resolved rules share clause_type 'indemnification'. Uses the REAL
    routing.rules_by_clause_type / rules_by_rule_key / rule_for_flag."""
    from types import SimpleNamespace

    from app.schemas.analysis import FlagDTO

    mod = "app.api.routes.redlines"
    gm = "app.services.redline.generate"
    contract = MagicMock()
    contract.counterparty_id = None
    contract.contract_type = "nda"
    contract.party_role = "vendor"
    contract.paper_origin = "own"
    contract.context = None
    flag = FlagDTO(
        id=_FLAG_ID,
        contract_id=_CONTRACT_ID,
        clause_id=_CLAUSE_ID,
        flag_type="deviation",
        severity="high",
        source="deterministic",
        char_start=0,
        char_end=10,
        detail={},
        matched_rule_id=None,
        created_at=_NOW,
        rule_key=flag_rule_key,
    )
    clause = SimpleNamespace(
        id=_CLAUSE_ID, clause_type="indemnification", text="Clause text.", char_start=0
    )
    family = [
        SimpleNamespace(
            rule_key="indemnification.a_general",
            clause_type="indemnification",
            positions=[_position_response("preferred", 0, "GENERAL")],
            objections=[],
        ),
        SimpleNamespace(
            rule_key="indemnification.b_ip_infringement",
            clause_type="indemnification",
            positions=[_position_response("preferred", 0, "IP")],
            objections=[],
        ),
    ]
    resolved = MagicMock()
    resolved.rules = family
    generate = MagicMock(return_value=MagicMock(replacement_text="Revised."))
    persist_mock = AsyncMock(return_value=(_make_redline(), MagicMock()))

    with (
        patch(f"{mod}.contract_repo.get_contract", new=AsyncMock(return_value=contract)),
        patch(f"{mod}.analysis_repo.get_flags_for_contract", new=AsyncMock(return_value=[flag])),
        patch(f"{mod}.analysis_repo.get_current_run", new=AsyncMock(return_value=None)),
        patch(f"{gm}.redline_repo.delete_proposed_for_clause_in_run", new=AsyncMock()),
        patch(
            f"{gm}.redline_repo.get_existing_redline_for_clause", new=AsyncMock(return_value=None)
        ),
        patch(f"{gm}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
        patch(f"{gm}.stance.queue_clauses", return_value=[flag]),
        patch(f"{gm}.clause_repo.get_clauses_for_contract", new=AsyncMock(return_value=[clause])),
        patch(f"{gm}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{gm}.llm_call.generate_redline", new=generate),
        patch(f"{gm}.render.render", return_value=MagicMock()),
        patch(f"{gm}.persist.persist_redline", new=persist_mock),
    ):
        response = client.post(f"/api/redlines/{_CONTRACT_ID}", json={"stance_mode": "balanced"})
    assert response.status_code == 200
    return generate, persist_mock, family


def test_generate_redlines_uses_flag_rule_key_not_first_rule_in_family() -> None:
    generate, persist_mock, family = _generate_with_family("indemnification.b_ip_infringement")
    assert persist_mock.call_args.kwargs["rule"] is family[1]
    assert generate.call_args.args[2] == "IP"


def test_generate_redlines_flag_without_rule_key_gets_no_rule_not_a_clause_type_guess() -> None:
    """C10: a flag with no rule_key at all gets the free-form path -- the
    old clause-type-family guess (whichever rule sorts first) is gone."""
    generate, persist_mock, _family = _generate_with_family(None)
    assert persist_mock.call_args.kwargs["rule"] is None
    assert generate.call_args.args[2] is None


def test_generate_redlines_unresolved_rule_key_gets_no_rule() -> None:
    generate, persist_mock, _ = _generate_with_family("indemnification.not_resolved")
    assert persist_mock.call_args.kwargs["rule"] is None
    assert generate.call_args.args[2] is None


# ---------------------------------------------------------------------------
# Task 3.5 / C6: the manual generate route maps "every queued flag's rule is
# outside the pinned playbook versions" to 409, but a single stale flag
# among healthy ones stays a normal 200 (plan §0 item 10: record the skip,
# don't block the batch).
# ---------------------------------------------------------------------------


def test_generate_redlines_all_flags_stale_returns_409() -> None:
    """Every queued flag's matched_rule_id is absent from the pinned
    resolution -- the whole batch produced zero redlines, so the route
    reports 409 rather than a 200 with an empty list."""
    mod = "app.api.routes.redlines"
    gm = "app.services.redline.generate"
    contract = MagicMock()
    contract.counterparty_id = None
    contract.contract_type = "nda"
    contract.party_role = "vendor"
    contract.paper_origin = "own"
    contract.context = None
    from types import SimpleNamespace

    from app.schemas.analysis import FlagDTO

    flag = FlagDTO(
        id=_FLAG_ID,
        contract_id=_CONTRACT_ID,
        clause_id=_CLAUSE_ID,
        flag_type="deviation",
        severity="high",
        source="deterministic",
        char_start=0,
        char_end=10,
        detail={},
        matched_rule_id=uuid.uuid4(),
        created_at=_NOW,
        rule_key="indemnification.rule",
    )

    clause = SimpleNamespace(
        id=_CLAUSE_ID, clause_type="indemnification", text="Clause text.", char_start=0
    )
    # resolved.rules has a rule under the same rule_key but a different id --
    # the flag's own matched_rule_id never appears in the pinned set.
    stale_rule = MagicMock(id=uuid.uuid4(), rule_key="indemnification.rule")
    resolved = MagicMock()
    resolved.rules = [stale_rule]
    resolved.context_notices = []

    with (
        patch(f"{mod}.contract_repo.get_contract", new=AsyncMock(return_value=contract)),
        patch(f"{mod}.analysis_repo.get_flags_for_contract", new=AsyncMock(return_value=[flag])),
        patch(f"{mod}.analysis_repo.get_current_run", new=AsyncMock(return_value=None)),
        patch(f"{gm}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
        patch(f"{gm}.clause_repo.get_clauses_for_contract", new=AsyncMock(return_value=[clause])),
    ):
        response = client.post(f"/api/redlines/{_CONTRACT_ID}", json={"stance_mode": "balanced"})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "rule_not_in_pinned_versions"


def test_generate_redlines_one_stale_flag_among_others_stays_200() -> None:
    """A stale flag mixed with a healthy one is recorded in `skipped`, not
    turned into a 409 -- the healthy flag still gets redlined."""
    from types import SimpleNamespace

    mod = "app.api.routes.redlines"
    gm = "app.services.redline.generate"
    contract = MagicMock()
    contract.counterparty_id = None
    contract.contract_type = "nda"
    contract.party_role = "vendor"
    contract.paper_origin = "own"
    contract.context = None
    from app.schemas.analysis import FlagDTO

    ok_clause_id = uuid.uuid4()
    stale_flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=_CONTRACT_ID,
        clause_id=_CLAUSE_ID,
        flag_type="deviation",
        severity="high",
        source="deterministic",
        char_start=0,
        char_end=10,
        detail={},
        matched_rule_id=uuid.uuid4(),
        created_at=_NOW,
        rule_key="indemnification.rule",
    )
    ok_flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=_CONTRACT_ID,
        clause_id=ok_clause_id,
        flag_type="missing_clause",
        severity="high",
        source="deterministic",
        char_start=0,
        char_end=10,
        detail={},
        matched_rule_id=None,
        created_at=_NOW,
    )
    stale_clause = SimpleNamespace(
        id=_CLAUSE_ID, clause_type="indemnification", text="Clause text.", char_start=0
    )
    ok_clause = SimpleNamespace(
        id=ok_clause_id, clause_type="liability", text="Liability text.", char_start=0
    )
    stale_rule = MagicMock(id=uuid.uuid4(), rule_key="indemnification.rule")
    resolved = MagicMock()
    resolved.rules = [stale_rule]
    resolved.context_notices = []
    persist_mock = AsyncMock(return_value=(_make_redline(), MagicMock()))

    with (
        patch(f"{mod}.contract_repo.get_contract", new=AsyncMock(return_value=contract)),
        patch(
            f"{mod}.analysis_repo.get_flags_for_contract",
            new=AsyncMock(return_value=[stale_flag, ok_flag]),
        ),
        patch(f"{mod}.analysis_repo.get_current_run", new=AsyncMock(return_value=None)),
        patch(f"{gm}.redline_repo.delete_proposed_for_clause_in_run", new=AsyncMock()),
        patch(
            f"{gm}.redline_repo.get_existing_redline_for_clause", new=AsyncMock(return_value=None)
        ),
        patch(f"{gm}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
        patch(
            f"{gm}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[stale_clause, ok_clause]),
        ),
        patch(f"{gm}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{gm}.llm_call.generate_redline", return_value=MagicMock(replacement_text="x")),
        patch(f"{gm}.render.render", return_value=MagicMock()),
        patch(f"{gm}.persist.persist_redline", new=persist_mock),
    ):
        response = client.post(f"/api/redlines/{_CONTRACT_ID}", json={"stance_mode": "balanced"})

    assert response.status_code == 200
    body = response.json()
    assert len(body["redlines"]) == 1
    assert body["skipped"] == [
        {"flag_id": str(stale_flag.id), "reason": "rule_not_in_pinned_versions"}
    ]


# ---------------------------------------------------------------------------
# Task 3.8 / plan §B4: stale contract_version_id -> 409, same all-fail-only
# semantics as the rule_not_in_pinned_versions 409 above. `force` is also
# plumbed from the request body through to generate_for_flags.
# ---------------------------------------------------------------------------


def test_generate_redlines_stale_version_returns_409() -> None:
    """Every queued flag's own analysis_run_id doesn't match the contract's
    current run -- e.g. ``get_flags_for_contract``'s fallback mixed in
    flags from an abandoned/demoted run (a version promotion raced ahead
    of this call) -- so the whole batch produced zero redlines and the
    route reports 409 rather than a 200 with an empty list."""
    mod = "app.api.routes.redlines"
    gm = "app.services.redline.generate"
    run_id = uuid.uuid4()
    contract = MagicMock()
    contract.counterparty_id = None
    contract.contract_type = "nda"
    contract.party_role = "vendor"
    contract.paper_origin = "own"
    contract.context = None
    contract.current_version_id = uuid.uuid4()
    from app.schemas.analysis import FlagDTO

    # No analysis_run_id of its own -- doesn't match the current run below.
    flag = FlagDTO(
        id=_FLAG_ID,
        contract_id=_CONTRACT_ID,
        clause_id=_CLAUSE_ID,
        flag_type="deviation",
        severity="high",
        source="deterministic",
        char_start=0,
        char_end=10,
        detail={},
        matched_rule_id=None,
        created_at=_NOW,
    )
    clause = SimpleNamespace(
        id=_CLAUSE_ID, clause_type="indemnification", text="Clause text.", char_start=0
    )
    current_run = SimpleNamespace(id=run_id, playbook_version_ids=[])

    with (
        patch(f"{mod}.contract_repo.get_contract", new=AsyncMock(return_value=contract)),
        patch(f"{mod}.analysis_repo.get_flags_for_contract", new=AsyncMock(return_value=[flag])),
        patch(f"{mod}.analysis_repo.get_current_run", new=AsyncMock(return_value=current_run)),
        patch(f"{gm}.routing.resolve_pinned", new=AsyncMock(return_value=MagicMock())),
        patch(f"{gm}.clause_repo.get_clauses_for_contract", new=AsyncMock(return_value=[clause])),
    ):
        response = client.post(f"/api/redlines/{_CONTRACT_ID}", json={"stance_mode": "balanced"})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "stale_version"


def test_generate_redlines_force_flag_is_passed_through() -> None:
    """GenerateRedlinesRequest.force is plumbed to generate_for_flags
    (task 3.8). Defaults to False when omitted."""
    mod = "app.api.routes.redlines"

    with (
        patch(f"{mod}.contract_repo.get_contract", new=AsyncMock(return_value=MagicMock())),
        patch(f"{mod}.analysis_repo.get_flags_for_contract", new=AsyncMock(return_value=[])),
        patch(f"{mod}.analysis_repo.get_current_run", new=AsyncMock(return_value=None)),
        patch(f"{mod}.generate.generate_for_flags", new=AsyncMock()) as generate_mock,
    ):
        from app.services.redline.generate import GenerateResult

        generate_mock.return_value = GenerateResult(redlines=[])
        response = client.post(
            f"/api/redlines/{_CONTRACT_ID}", json={"stance_mode": "balanced", "force": True}
        )

    assert response.status_code == 200
    assert generate_mock.call_args.kwargs["force"] is True


def test_generate_redlines_force_defaults_to_false() -> None:
    mod = "app.api.routes.redlines"

    with (
        patch(f"{mod}.contract_repo.get_contract", new=AsyncMock(return_value=MagicMock())),
        patch(f"{mod}.analysis_repo.get_flags_for_contract", new=AsyncMock(return_value=[])),
        patch(f"{mod}.analysis_repo.get_current_run", new=AsyncMock(return_value=None)),
        patch(f"{mod}.generate.generate_for_flags", new=AsyncMock()) as generate_mock,
    ):
        from app.services.redline.generate import GenerateResult

        generate_mock.return_value = GenerateResult(redlines=[])
        response = client.post(f"/api/redlines/{_CONTRACT_ID}", json={"stance_mode": "balanced"})

    assert response.status_code == 200
    assert generate_mock.call_args.kwargs["force"] is False
