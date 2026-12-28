"""Versioning endpoints for contract repository (T-032 / T-034)."""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Form, Query, Response, UploadFile
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError
from app.db.base import get_session_factory
from app.db.repositories.contract_repo import get_contract as repo_get_contract
from app.db.repositories.contract_repo import (
    list_contracts_enriched as repo_list_contracts_enriched,
)
from app.db.repositories.contract_repo import update_contract as repo_update_contract
from app.db.repositories.nms_repo import get_closed_events_for_contract
from app.db.repositories.search_repo import faceted_search, full_text_search
from app.services.document_processing.context_capture import (
    validate_context,
    validate_contract_type,
    validate_party_role,
)
from app.services.document_processing.ingest import run_ingest
from app.services.export.service import (
    ExportBlocked,
    ExportBuildFailedError,
    export_contract_version,
)
from app.services.repository.service import list_versions, store_version
from app.services.repository.smart_search import SmartSearchResult, smart_search
from app.services.repository.vector import PrecedentResult, precedent_search

_DOCX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_UNSAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._ -]")


def _sanitize_filename(name: str | None) -> str:
    """Strips anything outside ``[A-Za-z0-9._ -]`` and truncates to a safe
    length -- *name* must never be passed into a `Content-Disposition`
    header unescaped (it may be a user-controlled contract title)."""
    cleaned = _UNSAFE_FILENAME_RE.sub("", name or "").strip()
    cleaned = cleaned[:80].strip()
    return cleaned or "contract"


router = APIRouter(tags=["repository"])

# ── Session dependency ────────────────────────────────────────────────────────


async def _get_session() -> AsyncIterator[AsyncSession]:
    factory = get_session_factory()
    async with factory() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(_get_session)]

# ── Response models ───────────────────────────────────────────────────────────

_VALID_RELATIONS = {"version", "amendment", "addendum"}


class ContractSummary(BaseModel):
    id: uuid.UUID
    title: str
    source_format: str
    paper_origin: str
    status: str
    contract_type: str | None
    counterparty_id: uuid.UUID | None
    counterparty_name: str | None = None
    effective_date: date | None = None
    expiry_date: date | None = None
    value: float | None = None
    risk_score: float | None = None
    max_clause_severity: str | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class ContractListResponse(BaseModel):
    items: list[ContractSummary]
    total: int
    limit: int
    offset: int


class RedlineHistoryItem(BaseModel):
    """One row per decision event (plan P2-I). Shape is defined by the
    deprecated frontend (``frontend/lib/api/types.ts:257``); confirm it
    before ``frontend_v2`` builds its own history panel on top of it."""

    clause_type: str
    position_offered: str
    recommended_stance: str
    outcome: str | None
    final_text: str | None
    created_at: datetime


class SmartSearchRequest(BaseModel):
    query: str


class ContractContextUpdate(BaseModel):
    """PATCH body for /repository/contracts/{id} (task 4.1, item 5).

    ``exclude_unset`` semantics apply: a field the client omits is left
    unchanged; one sent explicitly as ``null`` clears it.
    """

    contract_type: str | None = None
    party_role: str | None = None
    context: dict | None = None


class ContractContextResponse(BaseModel):
    id: uuid.UUID
    contract_type: str | None
    party_role: str | None
    context: dict | None

    model_config = {"from_attributes": True}


class ContractVersionResponse(BaseModel):
    id: uuid.UUID
    contract_id: uuid.UUID
    version_number: int
    parent_version_id: uuid.UUID | None
    object_key: str
    canonical_text: str
    relation: str
    created_at: datetime
    # R1 fix item 7: taken from the version's latest ingest_run / the
    # contract's current_version_id. Default to None/False so the plain
    # ``ContractVersionResponse.model_validate(version)`` used elsewhere in
    # this file (GET .../versions, which this task does not own) still
    # works against a bare ContractVersion row that carries none of these.
    status: str | None = None
    status_reason: str | None = None
    is_current: bool = False

    model_config = {"from_attributes": True}


# ── Endpoints ─────────────────────────────────────────────────────────────────


@router.get("/repository/contracts/{contract_id}", response_model=ContractSummary)
async def get_contract(contract_id: uuid.UUID, session: SessionDep) -> ContractSummary:
    """Fetch a single contract by ID."""
    contract = await repo_get_contract(session, contract_id)
    if contract is None:
        raise AppError(404, "contract_not_found", f"Contract {contract_id} not found")
    return ContractSummary.model_validate(contract)


@router.patch("/repository/contracts/{contract_id}", response_model=ContractContextResponse)
async def update_contract_context(
    contract_id: uuid.UUID, body: ContractContextUpdate, session: SessionDep
) -> ContractContextResponse:
    """Update contract_type, party_role and/or context for a contract
    (task 4.1, item 5). Invalid values return 400; unknown contract returns
    404. Fields omitted from the body are left unchanged.

    ``context`` sent as a non-null, non-empty object is merged into the
    contract's existing context (so setting e.g. ``counterparty_tier`` does
    not wipe out ``deal_value_band``/``data_sensitivity``/etc. set earlier,
    at upload or by derivation); a key given as ``null`` inside it is
    removed. ``context`` sent as the literal JSON ``null`` clears it
    entirely. ``context`` sent as the empty object ``{}`` (present, but with
    nothing in it) is a no-op -- it merges nothing and changes nothing,
    exactly as if ``context`` had been omitted from the body altogether.
    """
    kwargs = body.model_dump(exclude_unset=True)

    if kwargs.get("party_role") is not None:
        validate_party_role(kwargs["party_role"])
    if kwargs.get("contract_type") is not None:
        await validate_contract_type(session, kwargs["contract_type"])
    if "context" in kwargs and kwargs["context"] == {}:
        # Bug fix (this task): `{}` is falsy in Python, so the `.get()`
        # check below used to treat a present-but-empty `context` the same
        # as "nothing to merge" and fall straight through to
        # `repo_update_contract` with `kwargs["context"] == {}` still set
        # -- overwriting the contract's ENTIRE existing context with an
        # empty one, instead of leaving it untouched. Popped here, before
        # that check ever runs, so `repo_update_contract` never sees a
        # `context` key at all for this case -- a true no-op, never
        # reachable as a wipe. `context: null` (`kwargs["context"] is
        # None`, never `== {}`) is unaffected and still falls through
        # below to clear the context entirely, exactly as before.
        kwargs.pop("context")
    elif kwargs.get("context"):
        await validate_context(session, kwargs["context"])
        existing = await repo_get_contract(session, contract_id)
        if existing is None:
            raise AppError(404, "contract_not_found", f"Contract {contract_id} not found")
        merged = {**(existing.context or {}), **kwargs["context"]}
        kwargs["context"] = {k: v for k, v in merged.items() if v is not None}

    contract = await repo_update_contract(session, contract_id, **kwargs)
    if contract is None:
        raise AppError(404, "contract_not_found", f"Contract {contract_id} not found")
    await session.commit()
    await session.refresh(contract)
    return ContractContextResponse.model_validate(contract)


@router.get(
    "/repository/contracts/{contract_id}/versions",
    response_model=list[ContractVersionResponse],
)
async def get_versions(
    contract_id: uuid.UUID, session: SessionDep
) -> list[ContractVersionResponse]:
    """Return all versions for a contract, ordered by version_number ascending."""
    versions = await list_versions(session, contract_id)
    return [ContractVersionResponse.model_validate(v) for v in versions]


@router.post(
    "/repository/contracts/{contract_id}/versions",
    response_model=ContractVersionResponse,
    status_code=202,
)
async def create_version(
    contract_id: uuid.UUID,
    file: UploadFile,
    background_tasks: BackgroundTasks,
    relation: str = Form(default="version"),
    session: SessionDep = ...,
) -> ContractVersionResponse:
    """Upload a new version of a contract (plan §R1 fix items 6-7).

    202: the upload itself is synchronous (validate, store the row, store
    the file), but Extend ingest runs in the background. ``run_id`` is
    None only when this call returned an *already-pending* version (a
    double-click of the same file) -- that version is already being
    ingested by an earlier request, so no second ingest is scheduled for
    it. Either way the response reports ``status="running"``: the version
    returned here is never current (``is_current`` stays False) until its
    background ingest promotes it.
    """
    if relation not in _VALID_RELATIONS:
        raise AppError(400, "invalid_relation", "relation must be version|amendment|addendum")
    file_bytes = await file.read()
    version, run_id = await store_version(
        session,
        contract_id,
        file_bytes,
        file.filename or "upload",
        relation,  # type: ignore[arg-type]
    )
    if run_id is not None:
        background_tasks.add_task(
            run_ingest, get_session_factory(), contract_id, version.id, run_id=run_id
        )
    return ContractVersionResponse(
        id=version.id,
        contract_id=version.contract_id,
        version_number=version.version_number,
        parent_version_id=version.parent_version_id,
        object_key=version.object_key,
        canonical_text=version.canonical_text,
        relation=version.relation,
        created_at=version.created_at,
        status="running",
        status_reason=None,
        is_current=False,
    )


@router.get("/repository/contracts", response_model=ContractListResponse)
async def list_contracts(
    session: SessionDep,
    contract_type: str | None = Query(default=None),
    counterparty_id: uuid.UUID | None = Query(default=None),
    status: str | None = Query(default=None),
    effective_date_from: date | None = Query(default=None),
    effective_date_to: date | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> ContractListResponse:
    """Faceted contract list with optional filters."""
    items, total = await repo_list_contracts_enriched(
        session,
        contract_type=contract_type,
        counterparty_id=counterparty_id,
        status=status,
        effective_date_from=effective_date_from,
        effective_date_to=effective_date_to,
        limit=limit,
        offset=offset,
    )
    return ContractListResponse(
        items=[ContractSummary.model_validate(c) for c in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/repository/search", response_model=ContractListResponse)
async def search_contracts(
    session: SessionDep,
    q: str | None = Query(default=None),
    type: str = Query(default="fulltext"),
    contract_type: str | None = Query(default=None),
    status: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> ContractListResponse:
    """Keyword full-text OR faceted search, selected by the `type` query param."""
    if type == "fulltext" and q:
        items, total = await full_text_search(session, q, limit=limit, offset=offset)
    elif type == "faceted":
        items, total = await faceted_search(
            session,
            contract_type=contract_type,
            status=status,
            q=q,
            limit=limit,
            offset=offset,
        )
    else:
        items, total = [], 0
    return ContractListResponse(
        items=[ContractSummary.model_validate(c) for c in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post("/repository/smart-search", response_model=SmartSearchResult)
async def smart_search_endpoint(
    body: SmartSearchRequest,
    session: SessionDep,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> SmartSearchResult:
    """NL query → LLM filters → faceted + vector search."""
    return await smart_search(body.query, session, limit=limit, offset=offset)


@router.get("/repository/precedent-search", response_model=list[PrecedentResult])
async def precedent_search_endpoint(
    session: SessionDep,
    query: str = Query(...),
    clause_type: str | None = Query(default=None),
    limit: int = Query(default=10, ge=1, le=50),
) -> list[PrecedentResult]:
    """Vector ANN search over clause_embedding."""
    return await precedent_search(query, session, clause_type=clause_type, limit=limit)


@router.get(
    "/repository/contracts/{contract_id}/redline-history",
    response_model=list[RedlineHistoryItem],
)
async def get_redline_history(
    contract_id: uuid.UUID,
    session: SessionDep,
) -> list[RedlineHistoryItem]:
    """One row per decided (non-pending) decision event, oldest first."""
    events = await get_closed_events_for_contract(session, contract_id)
    return [
        RedlineHistoryItem(
            clause_type=event.clause_type,
            position_offered=event.position_offered,
            recommended_stance=event.recommended_stance,
            outcome=event.outcome,
            final_text=event.final_text,
            created_at=event.created_at,
        )
        for event in events
    ]


@router.get("/repository/contracts/{contract_id}/versions/{version_id}/export")
async def export_version(
    contract_id: uuid.UUID, version_id: uuid.UUID, session: SessionDep
) -> Response:
    """Export a native .docx version with real Word tracked changes for
    every placeable accepted redline, and an appendix for anything that
    cannot be safely placed.

    404: unknown contract/version. 422 ``export_requires_docx``: the
    version was not a native .docx upload. 409 ``export_blocked``: one or
    more flags still need approval before this contract can export; the
    body's ``detail`` carries ``blockers``/``proposed_count``/
    ``no_redline_flag_count``. 500 with no body: the writer's own
    round-trip verification failed -- never a partial/corrupted file. 200:
    the redlined .docx bytes, with a sanitized
    ``Content-Disposition: attachment`` filename.
    """
    try:
        result = await export_contract_version(session, contract_id, version_id)
    except ExportBuildFailedError:
        return Response(status_code=500)

    if isinstance(result, ExportBlocked):
        gate_result = result.gate_result
        raise AppError(
            409,
            "export_blocked",
            "This contract has unresolved approvals and cannot be exported yet.",
            detail={
                "blockers": [
                    {"clause_label": b.clause_label, "reason": b.reason}
                    for b in gate_result.blockers
                ],
                "proposed_count": gate_result.proposed_count,
                "no_redline_flag_count": gate_result.no_redline_flag_count,
            },
        )

    filename = f"{_sanitize_filename(result.contract_title)}-v{result.version_number}-redlined.docx"
    return Response(
        content=result.file_bytes,
        media_type=_DOCX_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
