from __future__ import annotations

from fastapi import APIRouter

from app.api.deps import SessionDep
from app.schemas.drafting import (
    DraftClauseRequest,
    DraftDocumentRequest,
    DraftMemoRequest,
    DraftPrecedentRequest,
    DraftResponse,
)
from app.services.drafting import service as drafting_service

router = APIRouter(tags=["drafting"])


@router.post("/drafting/clause", response_model=DraftResponse, status_code=200)
async def draft_clause(body: DraftClauseRequest, session: SessionDep) -> DraftResponse:
    result = await drafting_service.draft_clause(
        session,
        body.clause_type,
        context=body.context,
        instruction=body.instruction,
        preferred_language=body.preferred_language,
        contract_type=body.contract_type,
        party_role=body.party_role,
        paper_origin=body.paper_origin,
        deal_context=body.deal_context,
        mode=body.mode,
    )
    return DraftResponse(text=result.text, source=result.source)


@router.post("/drafting/document", response_model=DraftResponse, status_code=200)
async def draft_document(body: DraftDocumentRequest, session: SessionDep) -> DraftResponse:
    result = await drafting_service.draft_document(
        session, body.template, body.variables, polish=body.polish
    )
    return DraftResponse(text=result.text, source=result.source)


@router.post("/drafting/precedent", response_model=DraftResponse, status_code=200)
async def draft_precedent(body: DraftPrecedentRequest, session: SessionDep) -> DraftResponse:
    result = await drafting_service.draft_precedent(
        session, body.clause_type, context=body.context
    )
    return DraftResponse(text=result.text, source=result.source)


@router.post("/drafting/memo", response_model=DraftResponse, status_code=200)
async def draft_memo(body: DraftMemoRequest, session: SessionDep) -> DraftResponse:
    result = await drafting_service.draft_memo(body.context)
    return DraftResponse(text=result.text, source=result.source)
