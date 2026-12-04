"""Tests for ``GET /api/analysis/{contract_id}/flags`` SQL-side filtering
(task 1.14 / P2-K): ``zone`` and ``rule_key`` query params, filters pushed to
``analysis_repo`` rather than applied in Python, and an invalid ``zone`` value
rejected with 422. Same approach as ``test_playbook_tests_api.py``: a
dependency override swaps in a mocked ``AsyncSession``, and
``app.services.contract_analysis.service``'s repository imports are patched
directly so no real database is touched.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.api.routes.analysis import _get_session as _analysis_get_session
from app.main import app

mock_session = AsyncMock()


async def _mock_get_session():
    yield mock_session


client = TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _reset():
    previous = app.dependency_overrides.get(_analysis_get_session)
    app.dependency_overrides[_analysis_get_session] = _mock_get_session
    yield
    if previous is not None:
        app.dependency_overrides[_analysis_get_session] = previous
    else:
        app.dependency_overrides.pop(_analysis_get_session, None)


def _contract() -> MagicMock:
    c = MagicMock()
    c.id = uuid.uuid4()
    c.status = "analyzed"
    return c


def test_get_flags_invalid_zone_returns_422() -> None:
    contract_id = uuid.uuid4()
    response = client.get(f"/api/analysis/{contract_id}/flags", params={"zone": "amber"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_zone"


def test_get_flags_zone_and_rule_key_pushed_to_repo_query() -> None:
    contract_id = uuid.uuid4()
    contract = _contract()

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_ar.get_flags_for_contract = AsyncMock(return_value=[])

        response = client.get(
            f"/api/analysis/{contract_id}/flags",
            params={"zone": "red", "rule_key": "limitation_of_liability.cap_amount"},
        )

    assert response.status_code == 200
    assert response.json() == []
    mock_ar.get_flags_for_contract.assert_awaited_once()
    _, kwargs = mock_ar.get_flags_for_contract.call_args
    assert kwargs["zone"] == "red"
    assert kwargs["rule_key"] == "limitation_of_liability.cap_amount"
    assert kwargs["flag_type"] is None
    assert kwargs["severity"] is None


def test_get_flags_skips_risk_score_fetch() -> None:
    """The flags endpoint must never fetch the risk score (task 1.14 Step)."""
    contract_id = uuid.uuid4()
    contract = _contract()

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_ar.get_flags_for_contract = AsyncMock(return_value=[])
        mock_ar.get_risk_score_for_contract = AsyncMock(
            side_effect=AssertionError("must not be called")
        )

        response = client.get(f"/api/analysis/{contract_id}/flags")

    assert response.status_code == 200
    mock_ar.get_risk_score_for_contract.assert_not_awaited()


def test_get_flags_old_params_still_work() -> None:
    contract_id = uuid.uuid4()
    contract = _contract()

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_ar.get_flags_for_contract = AsyncMock(return_value=[])

        response = client.get(
            f"/api/analysis/{contract_id}/flags",
            params={"flag_type": "missing", "severity": "high"},
        )

    assert response.status_code == 200
    _, kwargs = mock_ar.get_flags_for_contract.call_args
    assert kwargs["flag_type"] == "missing"
    assert kwargs["severity"] == "high"
    assert kwargs["zone"] is None
    assert kwargs["rule_key"] is None


def test_get_flags_contract_not_found_returns_404() -> None:
    contract_id = uuid.uuid4()

    with patch("app.services.contract_analysis.service.contract_repo") as mock_cr:
        mock_cr.get_contract = AsyncMock(return_value=None)
        response = client.get(f"/api/analysis/{contract_id}/flags")

    assert response.status_code == 404
