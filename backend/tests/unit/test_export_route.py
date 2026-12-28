"""Tests for the export route (module 3d) and its filename sanitization.

Calls the route function directly (bypassing FastAPI's dependency
injection -- the `session` parameter is never touched once
`export_contract_version` itself is patched out), mirroring how this
backend's other route-level unit tests isolate routing/response-shaping
logic from the service layer underneath it.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest

import app.api.routes.repository as repository_module
from app.api.errors import AppError
from app.services.export.gate import Blocker, ExportGateResult
from app.services.export.service import ExportBlocked, ExportBuildFailedError, ExportReady


def test_sanitize_filename_strips_unsafe_characters():
    assert repository_module._sanitize_filename("My/Contract: Draft #1") == "MyContract Draft 1"


def test_sanitize_filename_truncates_long_names():
    long_name = "A" * 500
    result = repository_module._sanitize_filename(long_name)
    assert len(result) <= 80


def test_sanitize_filename_falls_back_when_empty():
    assert repository_module._sanitize_filename('/:*?"<>|') == "contract"
    assert repository_module._sanitize_filename(None) == "contract"
    assert repository_module._sanitize_filename("") == "contract"


@pytest.mark.asyncio
async def test_export_route_returns_409_with_blockers_on_gate_block():
    gate_result = ExportGateResult(
        blockers=[Blocker(clause_label="1.2 Liability", reason="Requires approval.")],
        proposed_count=2,
        no_redline_flag_count=0,
    )
    with patch.object(
        repository_module,
        "export_contract_version",
        new=AsyncMock(return_value=ExportBlocked(gate_result=gate_result)),
    ):
        with pytest.raises(AppError) as excinfo:
            await repository_module.export_version(uuid.uuid4(), uuid.uuid4(), session=object())

    err = excinfo.value
    assert err.status_code == 409
    assert err.code == "export_blocked"
    assert err.detail["proposed_count"] == 2
    assert err.detail["blockers"][0]["clause_label"] == "1.2 Liability"


@pytest.mark.asyncio
async def test_export_route_returns_500_with_no_body_on_build_failure():
    with patch.object(
        repository_module,
        "export_contract_version",
        new=AsyncMock(side_effect=ExportBuildFailedError("verification failed")),
    ):
        response = await repository_module.export_version(
            uuid.uuid4(), uuid.uuid4(), session=object()
        )

    assert response.status_code == 500
    assert response.body == b""


@pytest.mark.asyncio
async def test_export_route_returns_404_for_missing_contract():
    with patch.object(
        repository_module,
        "export_contract_version",
        new=AsyncMock(side_effect=AppError(404, "contract_not_found", "Contract not found")),
    ):
        with pytest.raises(AppError) as excinfo:
            await repository_module.export_version(uuid.uuid4(), uuid.uuid4(), session=object())

    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_export_route_returns_422_for_non_docx_version():
    with patch.object(
        repository_module,
        "export_contract_version",
        new=AsyncMock(side_effect=AppError(422, "export_requires_docx", "not a docx version")),
    ):
        with pytest.raises(AppError) as excinfo:
            await repository_module.export_version(uuid.uuid4(), uuid.uuid4(), session=object())

    assert excinfo.value.status_code == 422
    assert excinfo.value.code == "export_requires_docx"


@pytest.mark.asyncio
async def test_export_route_returns_200_with_file_and_headers():
    ready = ExportReady(file_bytes=b"fake-docx-bytes", contract_title="Acme/MSA", version_number=3)
    with patch.object(
        repository_module, "export_contract_version", new=AsyncMock(return_value=ready)
    ):
        response = await repository_module.export_version(
            uuid.uuid4(), uuid.uuid4(), session=object()
        )

    assert response.status_code == 200
    assert response.body == b"fake-docx-bytes"
    assert response.media_type == repository_module._DOCX_MEDIA_TYPE
    disposition = response.headers["content-disposition"]
    assert disposition == 'attachment; filename="AcmeMSA-v3-redlined.docx"'
