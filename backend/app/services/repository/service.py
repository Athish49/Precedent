"""Repository service — contract version store and retrieval (T-032)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError
from app.core.config import get_settings
from app.core.storage import get_storage
from app.db.models.contract import Contract, ContractVersion
from app.db.models.ingest_run import IngestRun
from app.db.repositories import ingest_repo
from app.db.repositories.contract_repo import get_contract
from app.services.document_processing.upload_validation import validate_upload

# A `running` ingest_run older than this is dead, not merely slow (plan
# §R1 fix item 6.3; matches ingest.sweep_stale's cutoff).
_STALE_MINUTES = 15

# ── Service functions ─────────────────────────────────────────────────────────


async def store_version(
    session: AsyncSession,
    contract_id: uuid.UUID,
    file_bytes: bytes,
    filename: str,
    relation: Literal["version", "amendment", "addendum"],
) -> tuple[ContractVersion, uuid.UUID | None]:
    """Store a new version of a contract. Returns ``(version, run_id)``.

    *run_id* is the id of the ``running`` ``ingest_run`` the caller must
    schedule ``run_ingest(..., run_id=...)`` for, or ``None`` when this call
    returned an *existing* pending version (the double-click exception
    below) that is already being ingested by an earlier request -- the
    caller must not schedule a second ingest for it.

    Follows plan §R1 fix item 6 exactly, in order:

    1. Validate the upload, then lock the contract row (``FOR UPDATE``).
    2. 409 ``processing`` while the contract's own ingest (any version) is
       still running -- this is the v1/initial-ingest case, read off
       ``contract.status`` rather than ``ingest_run`` (step 3 covers the
       version-upload case).
    3. Fail the latest version's ``ingest_run`` if it has been ``running``
       for more than :data:`_STALE_MINUTES`. If a live one remains, 409
       ``version_in_progress`` -- except the same sha256 as that pending
       version returns the existing row, so a double-click is idempotent
       (no second Extend run is scheduled for it).
    4. 409 ``duplicate_version`` if the upload's sha256 equals the
       *current* version's.
    5. ``n = MAX(version_number) + 1``; ``parent = contract.current_version_id``
       (not ``MAX``, so a failed v2 is never v3's parent).
    6. Insert the version with ``object_key = contracts/{cid}/v{n}/{safe_filename}``
       plus a ``running`` ``ingest_run``, then commit.
    7. Store the file with ``await asyncio.to_thread(storage.put, ...)``,
       after the commit.

    Unlike the old implementation, this makes no Extend call and does not
    flip ``contract.current_version_id`` -- promotion happens only inside
    ``run_ingest`` (task 7.2), once the background ingest succeeds.
    """
    settings = get_settings()
    max_mb = int(getattr(settings, "max_upload_mb", 25))
    validated = validate_upload(filename, file_bytes, max_mb)

    # 1. Lock the contract row.
    result = await session.execute(
        select(Contract).where(Contract.id == contract_id).with_for_update()
    )
    contract = result.scalar_one_or_none()
    if contract is None:
        raise AppError(404, "not_found", "Contract not found")

    # 2. 409 while the contract's own (v1) ingest is still running.
    if contract.status == "processing":
        raise AppError(409, "processing", "Contract is currently processing.")

    # 3. Sweep/guard against a pending version upload.
    latest_version_result = await session.execute(
        select(ContractVersion)
        .where(ContractVersion.contract_id == contract_id)
        .order_by(ContractVersion.version_number.desc())
        .limit(1)
    )
    latest_version = latest_version_result.scalar_one_or_none()

    if latest_version is not None:
        run_result = await session.execute(
            select(IngestRun)
            .where(IngestRun.contract_version_id == latest_version.id)
            .order_by(IngestRun.started_at.desc())
            .limit(1)
        )
        latest_run = run_result.scalar_one_or_none()
        if latest_run is not None and latest_run.status == "running":
            cutoff = datetime.now(UTC) - timedelta(minutes=_STALE_MINUTES)
            if latest_run.started_at < cutoff:
                await ingest_repo.fail_run(session, latest_run.id, "timeout")
                await session.commit()
            elif latest_version.file_sha256 == validated.sha256:
                # Double-click: the exact same file is already pending.
                return latest_version, None
            else:
                raise AppError(
                    409,
                    "version_in_progress",
                    "A version upload is already being processed for this contract.",
                )

    # 4. 409 duplicate_version.
    current_version = None
    if contract.current_version_id is not None:
        current_version = await session.get(ContractVersion, contract.current_version_id)
    if current_version is not None and current_version.file_sha256 == validated.sha256:
        raise AppError(
            409,
            "duplicate_version",
            "This file is identical to the contract's current version.",
        )

    # 5. New version number and parent.
    max_result = await session.execute(
        select(func.max(ContractVersion.version_number)).where(
            ContractVersion.contract_id == contract_id
        )
    )
    max_ver = max_result.scalar_one_or_none() or 0
    new_ver = max_ver + 1
    parent_version_id = contract.current_version_id

    # 6. Insert the version + a running ingest_run, then commit.
    version_id = uuid.uuid4()
    object_key = f"contracts/{contract_id}/v{new_ver}/{validated.safe_filename}"
    version = ContractVersion(
        id=version_id,
        contract_id=contract_id,
        version_number=new_ver,
        parent_version_id=parent_version_id,
        object_key=object_key,
        canonical_text="",
        relation=relation,
        file_sha256=validated.sha256,
        file_size_bytes=validated.size_bytes,
        source_format=validated.source_format,
        original_filename=validated.safe_filename,
    )
    session.add(version)
    await session.flush()

    run = await ingest_repo.start_run(
        session,
        version_id,
        provider="extend",
        processor=getattr(settings, "extend_extract_processor", "extraction_light"),
        processor_version=getattr(settings, "extend_extract_version", "3.8.0"),
        parse_engine_version=getattr(settings, "extend_parse_version", "1.0.0"),
    )

    await session.commit()

    # 7. Store the file after the commit.
    storage = get_storage(settings)
    await asyncio.to_thread(storage.put, object_key, file_bytes)

    return version, run.id


async def list_versions(
    session: AsyncSession,
    contract_id: uuid.UUID,
) -> list[ContractVersion]:
    """Return all versions for a contract, ordered by version_number ascending.

    Raise AppError(404, "not_found", "Contract not found") if contract doesn't exist.
    """
    contract = await get_contract(session, contract_id)
    if contract is None:
        raise AppError(404, "not_found", "Contract not found")

    result = await session.execute(
        select(ContractVersion)
        .where(ContractVersion.contract_id == contract_id)
        .order_by(ContractVersion.version_number)
    )
    return list(result.scalars().all())
