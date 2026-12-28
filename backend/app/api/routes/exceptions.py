"""S3/Playbook API — exceptions routes (task 8.4; ``redlining&suggestion_plan.md``
§R3 "Endpoints").

Pure plumbing on top of task 8.3's state machine
(``app.services.approvals.workflow``) and its repository
(``app.db.repositories.exception_repo``): no transition, role-rule, SLA or
dedup logic is reimplemented here. Auto-discovered by ``app.main.create_app``
like every other module under ``app/api/routes`` -- no registration needed.

**Identity is self-asserted.** ``decided_by`` and ``acting_role_key`` on the
decision endpoints below are taken from the request body as-is; there is no
auth layer behind them (task 8.3's workflow module docstring; plan §R3's
"Identity" note).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError
from app.db.base import get_session_factory
from app.db.models.exception import PlaybookException
from app.db.repositories import authority_repo, exception_repo
from app.schemas.exception import (
    ApproveExceptionRequest,
    ExceptionDTO,
    ReassignExceptionRequest,
    RejectExceptionRequest,
    WithdrawExceptionRequest,
)
from app.services.approvals import workflow

router = APIRouter(tags=["exceptions"])


async def _get_session() -> AsyncIterator[AsyncSession]:
    factory = get_session_factory()
    async with factory() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(_get_session)]

# Plan §R3 "Effects of a decision": surfaced on a rejected row's DTO, with
# no automatic revert of anything else.
_REJECTED_ADVISORY = "approval rejected, redline must be revised"


async def _role_key_for(session: AsyncSession, role_id: uuid.UUID | None) -> str | None:
    if role_id is None:
        return None
    role = await authority_repo.get_approver_role(session, role_id)
    return role.key if role is not None else None


def _required_info_list(info: list | dict | None) -> list[str]:
    """Same normalisation as ``workflow._required_info_items`` (a dict's
    keys read the same as a list) -- duplicated here as a pure display
    coercion, not a reimplementation of any transition logic."""
    if isinstance(info, dict):
        return list(info.keys())
    if isinstance(info, list):
        return list(info)
    return []


def _build_dto(row: PlaybookException, role_key: str | None, now: datetime) -> ExceptionDTO:
    effective = workflow.effective_status(row, now)
    overdue = workflow.is_overdue(row, now)
    overdue_by = workflow.overdue_by(row, now)
    return ExceptionDTO(
        id=row.id,
        contract_id=row.contract_id,
        review_run_id=row.review_run_id,
        rule_id=row.rule_id,
        rule_key=row.rule_key,
        position_id=row.position_id,
        flag_id=row.flag_id,
        clause_key=row.clause_key,
        rung=row.rung,
        dedup_key=row.dedup_key,
        zone=row.zone,
        agreed_text=row.agreed_text,
        parameter_values=row.parameter_values or {},
        approver_role_id=row.approver_role_id,
        role_key=role_key,
        approved_by=row.approved_by,
        approved_at=row.approved_at,
        decided_by=row.decided_by,
        decided_at=row.decided_at,
        decided_role_key=row.decided_role_key,
        decision_note=row.decision_note,
        floor_role_key=row.floor_role_key,
        suspended=workflow.is_suspended(row),
        suspended_at=row.suspended_at,
        suspended_reason=row.suspended_reason,
        requested_by=row.requested_by,
        sla_due_at=row.sla_due_at,
        required_info=_required_info_list(row.required_info),
        rationale=row.rationale,
        give_get_obtained=row.give_get_obtained,
        expires_at=row.expires_at,
        status=row.status,
        effective_status=effective,
        overdue=overdue,
        overdue_by_seconds=overdue_by.total_seconds() if overdue_by is not None else None,
        advisory_message=_REJECTED_ADVISORY if effective == "rejected" else None,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def _to_dto(session: AsyncSession, row: PlaybookException, now: datetime) -> ExceptionDTO:
    role_key = await _role_key_for(session, row.approver_role_id)
    return _build_dto(row, role_key, now)


@router.get("/exceptions", response_model=list[ExceptionDTO])
async def list_exceptions(
    session: SessionDep,
    status: str | None = Query(default=None),
    role_key: str | None = Query(default=None),
    contract_id: uuid.UUID | None = Query(default=None),
    review_run_id: uuid.UUID | None = Query(default=None),
    overdue: bool | None = Query(default=None),
    zone: str | None = Query(default=None),
) -> list[ExceptionDTO]:
    """List exceptions, sorted by ``sla_due_at`` (plan §R3).

    Materialises expired rows first (global, like a plain ``list`` read is
    documented to) so the ``status`` filter and the display
    ``effective_status`` agree.
    """
    now = datetime.now(UTC)
    await exception_repo.materialize_expired_exceptions(session, now=now)
    await session.commit()

    # Deliberately one unfiltered-by-these-params query (ordered by
    # sla_due_at as the plan requires) with every filter applied in Python
    # below: `status`/`overdue` depend on read-time derivations
    # (``workflow.effective_status``/``is_overdue``), not raw columns, and
    # `role_key` has no column of its own (only `approver_role_id`), so
    # mixing SQL and Python filters here would split one filter set across
    # two different mechanisms for no real gain at this table's scale.
    result = await session.execute(select(PlaybookException).order_by(PlaybookException.sla_due_at))
    rows = list(result.scalars().all())

    resolved_role: authority_repo.ApproverRole | None = None
    if role_key is not None:
        resolved_role = await authority_repo.get_approver_role_by_key(session, role_key)
        if resolved_role is None:
            return []

    role_cache: dict[uuid.UUID, str | None] = {}
    dtos: list[ExceptionDTO] = []
    for row in rows:
        if contract_id is not None and row.contract_id != contract_id:
            continue
        if review_run_id is not None and row.review_run_id != review_run_id:
            continue
        if zone is not None and row.zone != zone:
            continue
        if resolved_role is not None and row.approver_role_id != resolved_role.id:
            continue

        if row.approver_role_id is not None and row.approver_role_id not in role_cache:
            role_cache[row.approver_role_id] = await _role_key_for(session, row.approver_role_id)
        rk = role_cache.get(row.approver_role_id) if row.approver_role_id is not None else None
        dto = _build_dto(row, rk, now)

        if status is not None and dto.effective_status != status:
            continue
        if overdue is not None and dto.overdue != overdue:
            continue
        dtos.append(dto)
    return dtos


@router.get("/exceptions/{exception_id}", response_model=ExceptionDTO)
async def get_exception(exception_id: uuid.UUID, session: SessionDep) -> ExceptionDTO:
    """A single exception. Deliberately does **not** materialise an expired
    row -- task 8.3's workflow docstring: that flip happens "on the next
    transition or list read", never on a plain single-row GET without a
    lock. The ``effective_status`` field still reports it correctly."""
    row = await exception_repo.get_exception(session, exception_id)
    if row is None:
        raise AppError(404, "not_found", f"Exception {exception_id} not found.")
    return await _to_dto(session, row, datetime.now(UTC))


@router.post("/exceptions/{exception_id}/approve", response_model=ExceptionDTO)
async def approve_exception(
    exception_id: uuid.UUID, body: ApproveExceptionRequest, session: SessionDep
) -> ExceptionDTO:
    """Approve a ``requested`` exception. ``decided_by``/``acting_role_key``
    are self-asserted: there is no auth layer verifying who is calling."""
    row = await workflow.approve_exception(
        session,
        exception_id,
        decided_by=body.decided_by,
        acting_role_key=body.acting_role_key,
        provided_info=body.provided_info,
        expires_at=body.expires_at,
        decision_note=body.decision_note,
    )
    await session.commit()
    return await _to_dto(session, row, datetime.now(UTC))


@router.post("/exceptions/{exception_id}/reject", response_model=ExceptionDTO)
async def reject_exception(
    exception_id: uuid.UUID, body: RejectExceptionRequest, session: SessionDep
) -> ExceptionDTO:
    """Reject a ``requested`` exception (note required). ``decided_by``/
    ``acting_role_key`` are self-asserted: there is no auth layer verifying
    who is calling. The resulting DTO's ``advisory_message`` surfaces
    "approval rejected, redline must be revised"; the redline's own status
    is never auto-reverted."""
    row = await workflow.reject_exception(
        session,
        exception_id,
        decided_by=body.decided_by,
        acting_role_key=body.acting_role_key,
        decision_note=body.decision_note,
    )
    await session.commit()
    return await _to_dto(session, row, datetime.now(UTC))


@router.post("/exceptions/{exception_id}/reassign", response_model=ExceptionDTO)
async def reassign_exception(
    exception_id: uuid.UUID, body: ReassignExceptionRequest, session: SessionDep
) -> ExceptionDTO:
    """Reassign an ``unassigned``/``requested`` exception to a new role
    (must meet the row's own floor). ``decided_by``/``acting_role_key`` are
    self-asserted: there is no auth layer verifying who is calling."""
    row = await workflow.reassign_exception(
        session,
        exception_id,
        role_key=body.role_key,
        decided_by=body.decided_by,
        acting_role_key=body.acting_role_key,
    )
    await session.commit()
    return await _to_dto(session, row, datetime.now(UTC))


@router.post("/exceptions/{exception_id}/withdraw", response_model=ExceptionDTO)
async def withdraw_exception(
    exception_id: uuid.UUID, body: WithdrawExceptionRequest, session: SessionDep
) -> ExceptionDTO:
    """Withdraw an ``unassigned``/``requested`` exception. ``decided_by`` is
    self-asserted: there is no auth layer verifying who is calling."""
    row = await workflow.withdraw_exception(
        session,
        exception_id,
        decided_by=body.decided_by,
        acting_role_key=body.acting_role_key,
    )
    await session.commit()
    return await _to_dto(session, row, datetime.now(UTC))


@router.get("/contracts/{contract_id}/exceptions", response_model=list[ExceptionDTO])
async def list_contract_exceptions(
    contract_id: uuid.UUID, session: SessionDep
) -> list[ExceptionDTO]:
    """Plan §R3: "the repo already has this; it just needs exposing" --
    ``exception_repo.list_exceptions_for_contract`` (task 8.2/8.3)."""
    now = datetime.now(UTC)
    rows = await exception_repo.list_exceptions_for_contract(session, contract_id, now=now)
    await session.commit()
    return [await _to_dto(session, row, now) for row in rows]
