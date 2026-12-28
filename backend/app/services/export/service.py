"""Export module 3c: the service layer tying selection + gate + the reader/
writer modules together behind one call.

Call order (locked by the plan):

1. Async, on the session: resolve the contract/version, check
   ``ContractVersion.source_format == "docx"``, load+dedupe candidate
   redlines, run the approval gate. A blocked contract returns immediately
   -- storage is never touched and no XML is ever parsed for it.
2. Async: fetch the original file bytes from object storage (its own
   ``asyncio.to_thread``, since `boto3` is synchronous) -- a missing object
   (`KeyError`) maps to a clean 404, not a 500.
3. One `asyncio.to_thread` call for every CPU-bound, pure piece: read the
   docx, align it, place the redlines, write the tracked-changes XML,
   verify the round trip, repackage the zip. Only plain dataclasses
   (`selection.RedlineCandidate`) and the raw bytes/text cross into this
   call -- no ORM object, no session.

Any unhandled exception out of step 3 (including a verification failure)
propagates as `ExportBuildFailedError` -- the route maps that to a 500 with
no body, never a partial/corrupted file.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError
from app.core.config import get_settings
from app.core.storage import get_storage
from app.db.models.contract import ContractVersion
from app.db.repositories import contract_repo
from app.services.export import gate, selection
from app.services.export.docx_reader import align_document, read_docx
from app.services.export.docx_writer import repackage, verify_round_trip, write_docx

logger = logging.getLogger(__name__)


class ExportBuildFailedError(Exception):
    """Raised when the pure docx-build pipeline (step 3) fails for any
    reason, including a `VerificationFailedError` -- the route maps this to
    a 500 with no body. Never raised for a 404/422/409 condition; those are
    `AppError`s raised earlier, before any file is touched."""


@dataclass(frozen=True)
class ExportBlocked:
    gate_result: gate.ExportGateResult


@dataclass(frozen=True)
class ExportReady:
    file_bytes: bytes
    contract_title: str
    version_number: int


def _build_export_docx(
    zip_bytes: bytes,
    canonical_text: str,
    candidates: list[selection.RedlineCandidate],
) -> bytes:
    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)
    placement = selection.place_candidates(docx, alignment, candidates)
    write_result = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, write_result)
    return repackage(zip_bytes, docx.document_part_path, write_result.document_xml)


async def export_contract_version(
    session: AsyncSession, contract_id: uuid.UUID, version_id: uuid.UUID
) -> ExportBlocked | ExportReady:
    contract = await contract_repo.get_contract(session, contract_id)
    if contract is None:
        raise AppError(404, "contract_not_found", f"Contract {contract_id} not found")

    version = await session.get(ContractVersion, version_id)
    if version is None or version.contract_id != contract_id:
        raise AppError(404, "version_not_found", f"Version {version_id} not found")

    if version.source_format != "docx":
        raise AppError(
            422, "export_requires_docx", "This contract version is not a native .docx upload"
        )

    load_result = await selection.load_candidates(session, version_id)
    gate_result = await gate.run_export_gate(
        session,
        contract_id,
        version_id,
        load_result.winners,
        proposed_count=load_result.proposed_count,
        no_redline_flag_count=load_result.no_redline_flag_count,
    )
    if gate_result.blockers:
        return ExportBlocked(gate_result=gate_result)

    settings = get_settings()
    storage = get_storage(settings)
    try:
        file_bytes = await asyncio.to_thread(storage.get, version.object_key)
    except KeyError as exc:
        raise AppError(
            404, "file_not_found", "The stored contract file could not be found"
        ) from exc

    try:
        final_bytes = await asyncio.to_thread(
            _build_export_docx, file_bytes, version.canonical_text, load_result.kept
        )
    except Exception as exc:  # noqa: BLE001 -- step 3 must never return a partial file
        # The route maps this to a bare 500 with no body -- log here or the
        # cause is lost entirely.
        logger.exception("Export build failed for contract %s version %s", contract_id, version_id)
        raise ExportBuildFailedError(str(exc)) from exc

    return ExportReady(
        file_bytes=final_bytes,
        contract_title=contract.title,
        version_number=version.version_number,
    )


__all__ = [
    "ExportBlocked",
    "ExportBuildFailedError",
    "ExportReady",
    "export_contract_version",
]
