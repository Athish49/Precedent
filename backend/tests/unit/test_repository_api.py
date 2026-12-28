"""Unit tests for repository versioning API endpoints (T-032).

All tests use dependency overrides and mocks — no real DB or file processing.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.api.errors import AppError
from app.api.routes.repository import _get_session
from app.main import app

# ── Shared mock session setup ─────────────────────────────────────────────────

mock_session = AsyncMock()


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


# ── Helpers ───────────────────────────────────────────────────────────────────

_UNKNOWN_ID = str(uuid.uuid4())


def _not_found_execute():
    """Configure mock_session so scalar_one_or_none() returns None."""
    result_mock = MagicMock()
    result_mock.scalar_one_or_none.return_value = None
    mock_session.execute = AsyncMock(return_value=result_mock)


def _make_version_obj(contract_id: uuid.UUID, version_number: int = 1) -> MagicMock:
    v = MagicMock()
    v.id = uuid.uuid4()
    v.contract_id = contract_id
    v.version_number = version_number
    v.parent_version_id = None
    v.object_key = f"contracts/{contract_id}/versions/{version_number}/file.pdf"
    v.canonical_text = "Sample text"
    v.relation = "version"
    v.created_at = datetime(2024, 1, 1, tzinfo=UTC)
    return v


# ── Tests ─────────────────────────────────────────────────────────────────────


def test_get_versions_not_found() -> None:
    """GET /api/repository/contracts/{id}/versions for unknown contract returns 404."""
    with patch(
        "app.api.routes.repository.list_versions",
        side_effect=AppError(404, "not_found", "Contract not found"),
    ):
        response = client.get(f"/api/repository/contracts/{_UNKNOWN_ID}/versions")

    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "not_found"


def test_get_versions_empty() -> None:
    """GET /api/repository/contracts/{id}/versions returns empty list when no versions."""
    contract_id = uuid.uuid4()
    with patch(
        "app.api.routes.repository.list_versions",
        return_value=[],
    ):
        response = client.get(f"/api/repository/contracts/{contract_id}/versions")

    assert response.status_code == 200
    assert response.json() == []


def test_create_version_invalid_relation() -> None:
    """POST /api/repository/contracts/{id}/versions with invalid relation returns 400."""
    contract_id = uuid.uuid4()
    response = client.post(
        f"/api/repository/contracts/{contract_id}/versions",
        data={"relation": "bad"},
        files={"file": ("contract.pdf", b"%PDF-fake", "application/pdf")},
    )
    assert response.status_code == 400
    body = response.json()
    assert body["error"]["code"] == "invalid_relation"


# ── task 7.3: 202 + scheduled ingest, version status ────────────────────────


def test_create_version_returns_202_and_schedules_ingest_with_run_id() -> None:
    """POST .../versions returns 202 (not 201) and schedules
    ``run_ingest(..., run_id=...)`` with the run id ``store_version``
    returned -- never an Extend call made directly by the route."""
    contract_id = uuid.uuid4()
    version = _make_version_obj(contract_id, version_number=2)
    run_id = uuid.uuid4()

    with (
        patch(
            "app.api.routes.repository.store_version",
            new=AsyncMock(return_value=(version, run_id)),
        ),
        patch("app.api.routes.repository.run_ingest", new=AsyncMock()) as mock_run_ingest,
        patch("app.api.routes.repository.get_session_factory", return_value=MagicMock()),
    ):
        response = client.post(
            f"/api/repository/contracts/{contract_id}/versions",
            data={"relation": "version"},
            files={"file": ("contract.docx", b"fake bytes", "application/octet-stream")},
        )

    assert response.status_code == 202
    body = response.json()
    assert body["id"] == str(version.id)
    assert body["status"] == "running"
    assert body["status_reason"] is None
    assert body["is_current"] is False
    # TestClient runs BackgroundTasks synchronously after the response body
    # is built, so by the time control returns here it has already run.
    mock_run_ingest.assert_called_once()
    args, kwargs = mock_run_ingest.call_args
    assert args[1] == contract_id
    assert args[2] == version.id
    assert kwargs["run_id"] == run_id


def test_create_version_409_while_pending() -> None:
    """A live pending version upload surfaces as 409 ``version_in_progress``."""
    contract_id = uuid.uuid4()
    with patch(
        "app.api.routes.repository.store_version",
        new=AsyncMock(
            side_effect=AppError(409, "version_in_progress", "A version upload is pending.")
        ),
    ):
        response = client.post(
            f"/api/repository/contracts/{contract_id}/versions",
            data={"relation": "version"},
            files={"file": ("contract.docx", b"fake bytes", "application/octet-stream")},
        )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "version_in_progress"


def test_create_version_409_duplicate() -> None:
    """A sha256 matching the current version surfaces as 409 ``duplicate_version``."""
    contract_id = uuid.uuid4()
    with patch(
        "app.api.routes.repository.store_version",
        new=AsyncMock(
            side_effect=AppError(409, "duplicate_version", "Identical to current version.")
        ),
    ):
        response = client.post(
            f"/api/repository/contracts/{contract_id}/versions",
            data={"relation": "version"},
            files={"file": ("contract.docx", b"fake bytes", "application/octet-stream")},
        )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "duplicate_version"


def test_create_version_idempotent_does_not_schedule_second_ingest() -> None:
    """When ``store_version`` returns ``run_id=None`` (the double-click
    exception), the route must not schedule a second ``run_ingest`` for a
    run that is already in flight."""
    contract_id = uuid.uuid4()
    version = _make_version_obj(contract_id, version_number=2)

    with (
        patch(
            "app.api.routes.repository.store_version",
            new=AsyncMock(return_value=(version, None)),
        ),
        patch("app.api.routes.repository.run_ingest", new=AsyncMock()) as mock_run_ingest,
    ):
        response = client.post(
            f"/api/repository/contracts/{contract_id}/versions",
            data={"relation": "version"},
            files={"file": ("contract.docx", b"fake bytes", "application/octet-stream")},
        )

    assert response.status_code == 202
    assert response.json()["status"] == "running"
    mock_run_ingest.assert_not_called()


# ── T-034 tests ───────────────────────────────────────────────────────────────


def test_list_contracts_returns_200() -> None:
    """GET /api/repository/contracts returns 200 with empty list."""
    with patch(
        "app.api.routes.repository.repo_list_contracts_enriched",
        new=AsyncMock(return_value=([], 0)),
    ):
        resp = client.get("/api/repository/contracts")
    assert resp.status_code == 200
    body = resp.json()
    assert body["items"] == []
    assert body["total"] == 0


def test_search_fulltext_returns_200() -> None:
    """GET /api/repository/search?q=test returns 200 for fulltext type."""
    with patch(
        "app.api.routes.repository.full_text_search",
        new=AsyncMock(return_value=([], 0)),
    ):
        resp = client.get("/api/repository/search?q=test")
    assert resp.status_code == 200
    body = resp.json()
    assert body["items"] == []
    assert body["total"] == 0


def test_search_faceted_returns_200() -> None:
    """GET /api/repository/search?type=faceted returns 200."""
    with patch(
        "app.api.routes.repository.faceted_search",
        new=AsyncMock(return_value=([], 0)),
    ):
        resp = client.get("/api/repository/search?type=faceted")
    assert resp.status_code == 200
    body = resp.json()
    assert body["items"] == []
    assert body["total"] == 0


def test_precedent_search_requires_query() -> None:
    """GET /api/repository/precedent-search without query param returns 422."""
    resp = client.get("/api/repository/precedent-search")
    assert resp.status_code == 422


def _make_decision_event(
    contract_id: uuid.UUID,
    clause_type: str = "indemnification",
    position_offered: str = "preferred",
    recommended_stance: str = "firm",
    outcome: str | None = "accepted",
    final_text: str | None = "Final clause text.",
    created_at: datetime | None = None,
) -> MagicMock:
    e = MagicMock()
    e.contract_id = contract_id
    e.clause_type = clause_type
    e.position_offered = position_offered
    e.recommended_stance = recommended_stance
    e.outcome = outcome
    e.final_text = final_text
    e.created_at = created_at or datetime(2024, 1, 1, tzinfo=UTC)
    return e


def test_redline_history_returns_empty_when_no_events() -> None:
    """GET /api/repository/contracts/{id}/redline-history returns 200 empty list
    when there are no decided events."""
    contract_id = uuid.uuid4()
    with patch(
        "app.api.routes.repository.get_closed_events_for_contract",
        new=AsyncMock(return_value=[]),
    ):
        resp = client.get(f"/api/repository/contracts/{contract_id}/redline-history")
    assert resp.status_code == 200
    assert resp.json() == []


def test_redline_history_returns_one_row_per_event_oldest_first() -> None:
    """Rows come back in the frontend's per-event shape, oldest first
    (ordering is the repo's job -- the route trusts what it returns)."""
    contract_id = uuid.uuid4()
    first = _make_decision_event(
        contract_id,
        clause_type="indemnification",
        outcome="accepted",
        created_at=datetime(2024, 1, 1, tzinfo=UTC),
    )
    second = _make_decision_event(
        contract_id,
        clause_type="termination",
        outcome="rejected",
        final_text=None,
        created_at=datetime(2024, 1, 2, tzinfo=UTC),
    )
    with patch(
        "app.api.routes.repository.get_closed_events_for_contract",
        new=AsyncMock(return_value=[first, second]),
    ):
        resp = client.get(f"/api/repository/contracts/{contract_id}/redline-history")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 2
    assert body[0] == {
        "clause_type": "indemnification",
        "position_offered": "preferred",
        "recommended_stance": "firm",
        "outcome": "accepted",
        "final_text": "Final clause text.",
        "created_at": "2024-01-01T00:00:00Z",
    }
    assert body[1]["clause_type"] == "termination"
    assert body[1]["outcome"] == "rejected"
    assert body[1]["final_text"] is None


# ── Task 4.1: PATCH /repository/contracts/{id} ──────────────────────────────


def _make_contract_obj(
    contract_id: uuid.UUID,
    contract_type: str | None = "saas_msa",
    party_role: str | None = "vendor",
    context: dict | None = None,
) -> MagicMock:
    c = MagicMock()
    c.id = contract_id
    c.contract_type = contract_type
    c.party_role = party_role
    c.context = context
    return c


def test_patch_contract_not_found() -> None:
    """PATCH /api/repository/contracts/{id} for an unknown contract returns 404."""
    contract_id = uuid.uuid4()
    with patch(
        "app.api.routes.repository.repo_update_contract",
        new=AsyncMock(return_value=None),
    ):
        resp = client.patch(
            f"/api/repository/contracts/{contract_id}",
            json={"party_role": "vendor"},
        )
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "contract_not_found"


def test_patch_contract_invalid_contract_type() -> None:
    """PATCH with an invalid contract_type returns 400 and never touches the repo."""
    contract_id = uuid.uuid4()
    with (
        patch(
            "app.api.routes.repository.validate_contract_type",
            new=AsyncMock(side_effect=AppError(400, "invalid_contract_type", "bad type")),
        ),
        patch("app.api.routes.repository.repo_update_contract", new=AsyncMock()) as repo_update,
    ):
        resp = client.patch(
            f"/api/repository/contracts/{contract_id}",
            json={"contract_type": "not_a_real_type"},
        )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_contract_type"
    repo_update.assert_not_called()


def test_patch_contract_invalid_party_role() -> None:
    """PATCH with an invalid party_role returns 400."""
    contract_id = uuid.uuid4()
    resp = client.patch(
        f"/api/repository/contracts/{contract_id}",
        json={"party_role": "partner"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_party_role"


def test_patch_contract_invalid_context_value() -> None:
    """PATCH with an invalid context value returns 400."""
    contract_id = uuid.uuid4()
    with patch(
        "app.api.routes.repository.validate_context",
        new=AsyncMock(
            side_effect=AppError(400, "invalid_context_value", "region value not allowed")
        ),
    ):
        resp = client.patch(
            f"/api/repository/contracts/{contract_id}",
            json={"context": {"region": "mars"}},
        )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_context_value"


def test_patch_contract_success() -> None:
    """PATCH with valid fields updates the contract and returns 200."""
    contract_id = uuid.uuid4()
    existing = _make_contract_obj(contract_id, context={})
    updated = _make_contract_obj(
        contract_id, contract_type="dpa", party_role="vendor", context={"region": "eu"}
    )
    with (
        patch("app.api.routes.repository.validate_contract_type", new=AsyncMock()),
        patch("app.api.routes.repository.validate_context", new=AsyncMock()),
        patch(
            "app.api.routes.repository.repo_get_contract",
            new=AsyncMock(return_value=existing),
        ),
        patch(
            "app.api.routes.repository.repo_update_contract",
            new=AsyncMock(return_value=updated),
        ) as repo_update,
    ):
        resp = client.patch(
            f"/api/repository/contracts/{contract_id}",
            json={"contract_type": "dpa", "party_role": "vendor", "context": {"region": "eu"}},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["contract_type"] == "dpa"
    assert body["party_role"] == "vendor"
    assert body["context"] == {"region": "eu"}
    # exclude_unset: only the three supplied fields are passed through.
    assert repo_update.call_args.kwargs == {
        "contract_type": "dpa",
        "party_role": "vendor",
        "context": {"region": "eu"},
    }


def test_patch_contract_context_merges_with_existing() -> None:
    """Setting one context key (e.g. counterparty_tier) must not wipe out
    other context keys already on the contract (deal_value_band,
    data_sensitivity, etc. set at upload or derived during ingest)."""
    contract_id = uuid.uuid4()
    existing = _make_contract_obj(
        contract_id, context={"deal_value_band": "enterprise", "data_sensitivity": "phi"}
    )
    updated = _make_contract_obj(contract_id)
    with (
        patch("app.api.routes.repository.validate_context", new=AsyncMock()),
        patch(
            "app.api.routes.repository.repo_get_contract",
            new=AsyncMock(return_value=existing),
        ),
        patch(
            "app.api.routes.repository.repo_update_contract",
            new=AsyncMock(return_value=updated),
        ) as repo_update,
    ):
        resp = client.patch(
            f"/api/repository/contracts/{contract_id}",
            json={"context": {"counterparty_tier": "tier_2"}},
        )
    assert resp.status_code == 200
    assert repo_update.call_args.kwargs["context"] == {
        "deal_value_band": "enterprise",
        "data_sensitivity": "phi",
        "counterparty_tier": "tier_2",
    }


def test_patch_contract_context_null_value_removes_key() -> None:
    """A key sent as ``null`` inside ``context`` is removed, not stored as
    ``None`` nor left to overwrite the whole dict."""
    contract_id = uuid.uuid4()
    existing = _make_contract_obj(
        contract_id, context={"counterparty_tier": "tier_1", "region": "us"}
    )
    updated = _make_contract_obj(contract_id)
    with (
        patch("app.api.routes.repository.validate_context", new=AsyncMock()),
        patch(
            "app.api.routes.repository.repo_get_contract",
            new=AsyncMock(return_value=existing),
        ),
        patch(
            "app.api.routes.repository.repo_update_contract",
            new=AsyncMock(return_value=updated),
        ) as repo_update,
    ):
        resp = client.patch(
            f"/api/repository/contracts/{contract_id}",
            json={"context": {"counterparty_tier": None}},
        )
    assert resp.status_code == 200
    assert repo_update.call_args.kwargs["context"] == {"region": "us"}


def test_patch_contract_empty_context_is_noop() -> None:
    """Bug fix (this task): ``context: {}`` (present in the body, but
    empty) must be a no-op -- merge nothing, change nothing -- not fall
    through to overwriting the whole stored context with ``{}``. ``{}``
    is falsy in Python, so the old ``if kwargs.get("context"):`` merge
    gate silently skipped the merge branch for this exact value and let
    it fall straight through to ``repo_update_contract`` unchanged,
    wiping the contract's entire context. Never even reaches the
    merge/DB-lookup path (``repo_get_contract``) at all, unlike a
    genuinely non-empty ``context``."""
    contract_id = uuid.uuid4()
    updated = _make_contract_obj(contract_id, context={"deal_value_band": "enterprise"})
    with (
        patch("app.api.routes.repository.repo_get_contract", new=AsyncMock()) as repo_get,
        patch(
            "app.api.routes.repository.repo_update_contract",
            new=AsyncMock(return_value=updated),
        ) as repo_update,
    ):
        resp = client.patch(
            f"/api/repository/contracts/{contract_id}",
            json={"context": {}, "party_role": "vendor"},
        )
    assert resp.status_code == 200
    assert resp.json()["context"] == {"deal_value_band": "enterprise"}
    repo_get.assert_not_called()
    assert "context" not in repo_update.call_args.kwargs
    assert repo_update.call_args.kwargs == {"party_role": "vendor"}


def test_patch_contract_null_context_clears_it_entirely() -> None:
    """``context: null`` (the field itself, not a key inside it) clears the
    whole context rather than merging."""
    contract_id = uuid.uuid4()
    updated = _make_contract_obj(contract_id, context=None)
    with patch(
        "app.api.routes.repository.repo_update_contract",
        new=AsyncMock(return_value=updated),
    ) as repo_update:
        resp = client.patch(
            f"/api/repository/contracts/{contract_id}",
            json={"context": None},
        )
    assert resp.status_code == 200
    assert repo_update.call_args.kwargs == {"context": None}


def test_patch_contract_partial_update_only_sends_supplied_fields() -> None:
    """PATCH with only one field set must not pass the other two to the repo
    (exclude_unset semantics: omitted fields stay unchanged)."""
    contract_id = uuid.uuid4()
    updated = _make_contract_obj(contract_id, contract_type="dpa")
    with (
        patch("app.api.routes.repository.validate_contract_type", new=AsyncMock()),
        patch(
            "app.api.routes.repository.repo_update_contract",
            new=AsyncMock(return_value=updated),
        ) as repo_update,
    ):
        resp = client.patch(
            f"/api/repository/contracts/{contract_id}",
            json={"contract_type": "dpa"},
        )
    assert resp.status_code == 200
    assert repo_update.call_args.kwargs == {"contract_type": "dpa"}
