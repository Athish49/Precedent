"""Unit tests for repository versioning service (T-032; plan §R1 fix item 6).

All DB access and storage are mocked -- no real database or file I/O, and
no Extend client is patched anywhere here: ``store_version`` makes no
Extend call at all (that is the point of deleting the old
``extract_canonical_text`` -- one upload and one Extract per version, both
inside ``run_ingest``, never here). If the code under test ever called the
Extend client again, these tests would fail with a real network attempt
rather than silently pass.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.errors import AppError
from app.db.models.contract import Contract, ContractVersion
from app.db.models.ingest_run import IngestRun
from app.services.repository import service as repository_service
from app.services.repository.service import list_versions, store_version

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "ingest"


def _docx_bytes() -> bytes:
    """A real, valid DOCX payload, so ``validate_upload`` accepts it."""
    return (_FIXTURES / "documents" / "msa_styled.docx").read_bytes()


_FILE_BYTES = _docx_bytes()
_FILE_SHA256 = hashlib.sha256(_FILE_BYTES).hexdigest()

# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_session() -> AsyncMock:
    session = AsyncMock()
    session.add = MagicMock()
    return session


def _scalar_result(value) -> MagicMock:
    """Mock execute() result suitable for scalar_one_or_none()."""
    mock = MagicMock()
    mock.scalar_one_or_none.return_value = value
    return mock


def _make_contract(
    contract_id: uuid.UUID | None = None,
    *,
    status: str = "ready",
    current_version_id: uuid.UUID | None = None,
) -> MagicMock:
    contract = MagicMock(spec=Contract)
    contract.id = contract_id or uuid.uuid4()
    contract.status = status
    contract.current_version_id = current_version_id
    return contract


def _make_version(
    contract_id: uuid.UUID,
    version_number: int = 1,
    *,
    version_id: uuid.UUID | None = None,
    parent_version_id: uuid.UUID | None = None,
    file_sha256: str = "a" * 64,
) -> MagicMock:
    v = MagicMock(spec=ContractVersion)
    v.id = version_id or uuid.uuid4()
    v.contract_id = contract_id
    v.version_number = version_number
    v.parent_version_id = parent_version_id
    v.object_key = f"contracts/{contract_id}/v{version_number}/file.docx"
    v.canonical_text = ""
    v.relation = "version"
    v.file_sha256 = file_sha256
    return v


def _make_run(
    version_id: uuid.UUID,
    *,
    status: str = "succeeded",
    started_at: datetime | None = None,
) -> MagicMock:
    run = MagicMock(spec=IngestRun)
    run.id = uuid.uuid4()
    run.contract_version_id = version_id
    run.status = status
    run.started_at = started_at or datetime.now(UTC)
    return run


def _patched_storage():
    return patch.object(repository_service, "get_storage")


# ── store_version tests ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_store_version_does_not_flip_current_and_makes_no_extend_call() -> None:
    """A plain next-version upload inserts the row with a running
    ingest_run, but never touches ``contract.current_version_id`` --
    promotion only happens inside ``run_ingest`` once the background
    ingest succeeds (task 7.2), never here.
    """
    contract_id = uuid.uuid4()
    v1 = _make_version(contract_id, version_number=1, file_sha256="1" * 64)
    contract = _make_contract(contract_id, status="ready", current_version_id=v1.id)
    run_v1 = _make_run(v1.id, status="succeeded")

    session = _make_session()
    session.execute.side_effect = [
        _scalar_result(contract),  # lock contract
        _scalar_result(v1),  # latest version (by version_number desc)
        _scalar_result(run_v1),  # latest run for that version
        _scalar_result(1),  # MAX(version_number)
    ]
    session.get = AsyncMock(return_value=v1)  # current_version lookup

    with _patched_storage() as mock_get_storage:
        mock_storage = MagicMock()
        mock_get_storage.return_value = mock_storage

        version, run_id = await store_version(
            session, contract_id, _FILE_BYTES, "file.docx", "version"
        )

    assert version.version_number == 2
    assert version.parent_version_id == v1.id
    assert run_id is not None
    assert contract.current_version_id == v1.id  # unchanged
    mock_storage.put.assert_called_once()
    session.commit.assert_awaited()


@pytest.mark.asyncio
async def test_store_version_409_while_pending() -> None:
    """A live (non-stale) ``running`` ingest_run on the latest version
    blocks a new upload with a different file.
    """
    contract_id = uuid.uuid4()
    pending = _make_version(contract_id, version_number=2, file_sha256="2" * 64)
    contract = _make_contract(contract_id, status="ready", current_version_id=uuid.uuid4())
    pending_run = _make_run(pending.id, status="running", started_at=datetime.now(UTC))

    session = _make_session()
    session.execute.side_effect = [
        _scalar_result(contract),
        _scalar_result(pending),
        _scalar_result(pending_run),
    ]

    with pytest.raises(AppError) as exc_info:
        await store_version(session, contract_id, _FILE_BYTES, "file.docx", "version")

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "version_in_progress"


@pytest.mark.asyncio
async def test_store_version_idempotent_on_same_sha256_as_pending() -> None:
    """A double-click of the exact same file while a version is pending
    returns the existing (still-pending) row instead of erroring, and
    signals the caller not to schedule a second ingest (``run_id is None``).
    """
    contract_id = uuid.uuid4()
    pending = _make_version(contract_id, version_number=2, file_sha256=_FILE_SHA256)
    contract = _make_contract(contract_id, status="ready", current_version_id=uuid.uuid4())
    pending_run = _make_run(pending.id, status="running", started_at=datetime.now(UTC))

    session = _make_session()
    session.execute.side_effect = [
        _scalar_result(contract),
        _scalar_result(pending),
        _scalar_result(pending_run),
    ]

    version, run_id = await store_version(session, contract_id, _FILE_BYTES, "file.docx", "version")

    assert version is pending
    assert run_id is None
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_store_version_409_duplicate_of_current() -> None:
    """The upload's sha256 matching the *current* version's raises
    ``duplicate_version``, independent of any pending-version check.
    """
    contract_id = uuid.uuid4()
    current = _make_version(contract_id, version_number=1, file_sha256=_FILE_SHA256)
    contract = _make_contract(contract_id, status="ready", current_version_id=current.id)

    session = _make_session()
    session.execute.side_effect = [
        _scalar_result(contract),
        _scalar_result(None),  # no versions at all (edge case, still handled)
    ]
    session.get = AsyncMock(return_value=current)

    with pytest.raises(AppError) as exc_info:
        await store_version(session, contract_id, _FILE_BYTES, "file.docx", "version")

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "duplicate_version"


@pytest.mark.asyncio
async def test_store_version_409_processing() -> None:
    """A contract whose own (v1) ingest is still running refuses any new
    version upload outright."""
    contract_id = uuid.uuid4()
    contract = _make_contract(contract_id, status="processing", current_version_id=None)

    session = _make_session()
    session.execute.side_effect = [_scalar_result(contract)]

    with pytest.raises(AppError) as exc_info:
        await store_version(session, contract_id, _FILE_BYTES, "file.docx", "version")

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "processing"


@pytest.mark.asyncio
async def test_store_version_parent_is_current_not_max() -> None:
    """``parent_version_id`` is always ``contract.current_version_id``, not
    the highest version number -- a late, out-of-order version must never
    become the parent of the next upload (plan §R1 fix item 6.5)."""
    contract_id = uuid.uuid4()
    v1 = _make_version(contract_id, version_number=1, file_sha256="1" * 64)
    # v2 exists (e.g. a failed out-of-order ingest) but never promoted, so
    # the contract's current version is still v1.
    v2 = _make_version(contract_id, version_number=2, file_sha256="2" * 64)
    contract = _make_contract(contract_id, status="ready", current_version_id=v1.id)
    v2_run = _make_run(v2.id, status="failed")

    session = _make_session()
    session.execute.side_effect = [
        _scalar_result(contract),
        _scalar_result(v2),  # latest version by version_number is v2
        _scalar_result(v2_run),  # v2's run already failed -- not blocking
        _scalar_result(2),  # MAX(version_number) = 2
    ]
    session.get = AsyncMock(return_value=v1)  # current_version lookup

    with _patched_storage() as mock_get_storage:
        mock_storage = MagicMock()
        mock_get_storage.return_value = mock_storage

        version, run_id = await store_version(
            session, contract_id, _FILE_BYTES, "file.docx", "version"
        )

    assert version.version_number == 3
    assert version.parent_version_id == v1.id
    assert run_id is not None


@pytest.mark.asyncio
async def test_store_version_fails_stale_run_then_proceeds() -> None:
    """A ``running`` ingest_run older than 15 minutes is dead, not live --
    it gets failed (``timeout``) and the new upload proceeds normally
    rather than being blocked by it."""
    contract_id = uuid.uuid4()
    pending = _make_version(contract_id, version_number=1, file_sha256="1" * 64)
    contract = _make_contract(contract_id, status="ready", current_version_id=pending.id)
    stale_run = _make_run(
        pending.id, status="running", started_at=datetime.now(UTC) - timedelta(minutes=20)
    )

    session = _make_session()
    session.execute.side_effect = [
        _scalar_result(contract),
        _scalar_result(pending),
        _scalar_result(stale_run),
        _scalar_result(1),  # MAX(version_number)
    ]
    session.get = AsyncMock(return_value=pending)

    with (
        patch(
            "app.db.repositories.ingest_repo.fail_run", new=AsyncMock(return_value=stale_run)
        ) as mock_fail_run,
        _patched_storage() as mock_get_storage,
    ):
        mock_storage = MagicMock()
        mock_get_storage.return_value = mock_storage

        version, run_id = await store_version(
            session, contract_id, _FILE_BYTES, "file.docx", "version"
        )

    mock_fail_run.assert_awaited_once_with(session, stale_run.id, "timeout")
    assert version.version_number == 2
    assert run_id is not None


@pytest.mark.asyncio
async def test_store_version_contract_not_found() -> None:
    """Raises AppError 404 when contract does not exist."""
    session = _make_session()
    session.execute.return_value = _scalar_result(None)  # lock contract -> None

    with pytest.raises(AppError) as exc_info:
        await store_version(session, uuid.uuid4(), _FILE_BYTES, "file.docx", "version")

    assert exc_info.value.status_code == 404
    assert exc_info.value.code == "not_found"


# ── list_versions tests ────────────────────────────────────────────────────────


def _scalars_all_result(items: list) -> MagicMock:
    """Mock execute() result suitable for scalars().all()."""
    mock = MagicMock()
    mock.scalars.return_value.all.return_value = items
    return mock


@pytest.mark.asyncio
async def test_list_versions_returns_ordered_list() -> None:
    """Returns list of versions when contract exists."""
    contract_id = uuid.uuid4()
    contract = _make_contract(contract_id)
    v1 = _make_version(contract_id, version_number=1)
    v2 = _make_version(contract_id, version_number=2)

    session = _make_session()
    session.execute.side_effect = [
        _scalar_result(contract),  # get_contract
        _scalars_all_result([v1, v2]),  # SELECT versions
    ]

    result = await list_versions(session, contract_id)

    assert result == [v1, v2]


@pytest.mark.asyncio
async def test_list_versions_contract_not_found() -> None:
    """Raises AppError 404 when contract does not exist."""
    session = _make_session()
    session.execute.return_value = _scalar_result(None)  # get_contract returns None

    with pytest.raises(AppError) as exc_info:
        await list_versions(session, uuid.uuid4())

    assert exc_info.value.status_code == 404
    assert exc_info.value.code == "not_found"
