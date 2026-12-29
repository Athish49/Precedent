"""Unit tests for `GET /redlines/{contract_id}/projection` (task 6.3 / N15,
R7, D8). All DB calls are mocked -- no real database.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app.api.deps import _get_session
from app.api.routes.redline_projection import _project, _residual_map
from app.main import app

_CONTRACT_ID = uuid.uuid4()

client = TestClient(app, raise_server_exceptions=False)


async def _mock_get_session():
    yield AsyncMock()


@pytest.fixture(autouse=True)
def _override_get_session():
    app.dependency_overrides[_get_session] = _mock_get_session
    try:
        yield
    finally:
        app.dependency_overrides.pop(_get_session, None)


def _flag(
    rule_key: str | None, zone: str | None, flag_id: uuid.UUID | None = None
) -> SimpleNamespace:
    return SimpleNamespace(
        id=flag_id or uuid.uuid4(),
        rule_key=rule_key,
        zone=zone,
        clause_id=uuid.uuid4(),
    )


def _redline(
    status: str,
    rationale: dict,
    redline_id: uuid.UUID | None = None,
    flag_id: uuid.UUID | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=redline_id or uuid.uuid4(), status=status, rationale=rationale, flag_id=flag_id
    )


# ---------------------------------------------------------------------------
# _residual_map / _project (pure helpers -- no HTTP, no session).
# ---------------------------------------------------------------------------


def test_residual_map_merges_only_matching_statuses():
    accepted = _redline(
        "accepted", {"residual": {"liability_cap": {"zone": "green", "basis": "full"}}}
    )
    proposed = _redline(
        "proposed", {"residual": {"term_length": {"zone": "yellow", "basis": "full"}}}
    )
    merged = _residual_map([accepted, proposed], {"accepted"})
    assert merged == {"liability_cap": {"zone": "green", "basis": "full"}}


def test_residual_map_ignores_rows_without_residual():
    row = _redline("accepted", {})
    assert _residual_map([row], {"accepted"}) == {}


def test_project_no_overrides_uses_original_zone():
    flags = [_flag("liability_cap", "yellow")]
    projection = _project(flags, {}, {})
    assert projection.flags[0].zone == "yellow"
    assert projection.flags[0].basis == "original"
    assert projection.worst_zone == "yellow"


def test_project_accepted_residual_overrides_zone():
    flags = [_flag("liability_cap", "yellow")]
    accepted = {"liability_cap": {"zone": "green", "basis": "full"}}
    projection = _project(flags, accepted, {})
    assert projection.flags[0].zone == "green"
    assert projection.flags[0].basis == "full"
    assert projection.worst_zone == "green"


def test_project_partial_green_displays_with_star():
    flags = [_flag("liability_cap", "yellow")]
    accepted = {"liability_cap": {"zone": "green", "basis": "partial"}}
    projection = _project(flags, accepted, {})
    assert projection.flags[0].zone == "green"
    assert projection.flags[0].display_zone == "green*"


def test_project_full_green_displays_without_star():
    flags = [_flag("liability_cap", "yellow")]
    accepted = {"liability_cap": {"zone": "green", "basis": "full"}}
    projection = _project(flags, accepted, {})
    assert projection.flags[0].display_zone == "green"


def test_project_proposed_only_used_when_no_accepted_entry():
    flags = [_flag("liability_cap", "yellow")]
    proposed = {"liability_cap": {"zone": "green", "basis": "full"}}
    projection = _project(flags, {}, proposed)
    assert projection.flags[0].zone == "green"


def test_project_accepted_wins_over_proposed_for_same_rule():
    flags = [_flag("liability_cap", "yellow")]
    accepted = {"liability_cap": {"zone": "red", "basis": "full"}}
    proposed = {"liability_cap": {"zone": "green", "basis": "full"}}
    projection = _project(flags, accepted, proposed)
    assert projection.flags[0].zone == "red"


# ---------------------------------------------------------------------------
# Route-level, §R7 scenarios 4 and 5.
# ---------------------------------------------------------------------------


def _patch_route(*, flags, redlines, run_id=None, contract=SimpleNamespace(id=_CONTRACT_ID)):
    return (
        patch(
            "app.api.routes.redline_projection.contract_repo.get_contract",
            new=AsyncMock(return_value=contract),
        ),
        patch(
            "app.api.routes.redline_projection.analysis_repo.get_current_run",
            new=AsyncMock(return_value=SimpleNamespace(id=run_id) if run_id else None),
        ),
        patch(
            "app.api.routes.redline_projection.analysis_repo.get_flags_for_contract",
            new=AsyncMock(return_value=flags),
        ),
        patch(
            "app.api.routes.redline_projection.redline_repo.get_redlines_for_run",
            new=AsyncMock(return_value=redlines),
        ),
    )


def test_projection_contract_not_found_returns_404():
    with patch(
        "app.api.routes.redline_projection.contract_repo.get_contract",
        new=AsyncMock(return_value=None),
    ):
        response = client.get(f"/api/redlines/{_CONTRACT_ID}/projection")
    assert response.status_code == 404


def test_projection_accepted_green_residual_lowers_current_projection():
    """§R7 test 4: an accepted green residual lowers the projection."""
    flag = _flag("liability_cap", "yellow")
    accepted_redline = _redline(
        "accepted", {"residual": {"liability_cap": {"zone": "green", "basis": "full"}}}
    )
    patches = _patch_route(flags=[flag], redlines=[accepted_redline])
    with patches[0], patches[1], patches[2], patches[3]:
        response = client.get(f"/api/redlines/{_CONTRACT_ID}/projection")

    assert response.status_code == 200
    body = response.json()
    assert body["current"]["worst_zone"] == "green"
    assert body["current"]["flags"][0]["zone"] == "green"
    assert body["current"]["flags"][0]["original_zone"] == "yellow"


def test_projection_proposed_residual_does_not_affect_current_projection():
    """§R7 test 5: a proposed (not yet accepted) redline's residual does
    NOT affect the current-state projection -- only the separate
    "if accepted" projection."""
    flag = _flag("liability_cap", "yellow")
    proposed_redline = _redline(
        "proposed", {"residual": {"liability_cap": {"zone": "green", "basis": "full"}}}
    )
    patches = _patch_route(flags=[flag], redlines=[proposed_redline])
    with patches[0], patches[1], patches[2], patches[3]:
        response = client.get(f"/api/redlines/{_CONTRACT_ID}/projection")

    assert response.status_code == 200
    body = response.json()
    # Current state is untouched by the proposed redline's residual.
    assert body["current"]["worst_zone"] == "yellow"
    assert body["current"]["flags"][0]["zone"] == "yellow"
    # The "if accepted" picture reflects what accepting it would do.
    assert body["if_accepted"]["worst_zone"] == "green"
    assert body["if_accepted"]["flags"][0]["zone"] == "green"


def test_projection_no_redlines_at_all_reports_original_zones_both_sides():
    flag = _flag("liability_cap", "red")
    patches = _patch_route(flags=[flag], redlines=[])
    with patches[0], patches[1], patches[2], patches[3]:
        response = client.get(f"/api/redlines/{_CONTRACT_ID}/projection")

    assert response.status_code == 200
    body = response.json()
    assert body["current"]["worst_zone"] == "red"
    assert body["if_accepted"]["worst_zone"] == "red"
