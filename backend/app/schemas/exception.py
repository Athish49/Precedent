"""DTOs for the exceptions API (task 8.4; ``redlining&suggestion_plan.md`` §R3).

Pure API plumbing over task 8.3's ``app.services.approvals.workflow`` state
machine and ``app.db.repositories.exception_repo``: this module does not
reimplement any transition, role-rule or SLA logic of its own.
"""

from __future__ import annotations

import datetime
import uuid

from pydantic import BaseModel


class ExceptionDTO(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    contract_id: uuid.UUID
    review_run_id: uuid.UUID | None
    rule_id: uuid.UUID | None
    rule_key: str | None
    position_id: uuid.UUID | None
    flag_id: uuid.UUID | None
    clause_key: uuid.UUID | None
    rung: int | None
    dedup_key: str
    zone: str
    agreed_text: str | None
    parameter_values: dict
    approver_role_id: uuid.UUID | None
    # Display convenience: the approver role's ``key``, resolved by the
    # route (``approver_role_id`` has no ``key`` of its own to read off the
    # ORM row directly) -- not a column, so this is never populated by a
    # bare ``model_validate(row)``.
    role_key: str | None = None
    approved_by: str | None
    approved_at: datetime.datetime | None
    decided_by: str | None
    decided_at: datetime.datetime | None
    decided_role_key: str | None
    decision_note: str | None
    floor_role_key: str | None
    # Derived from ``suspended_at`` (task 8.3's ``workflow.is_suspended``),
    # not a column itself.
    suspended: bool = False
    suspended_at: datetime.datetime | None
    suspended_reason: str | None
    requested_by: str | None
    sla_due_at: datetime.datetime | None
    # Normalised to a list even when the underlying column carries the
    # legacy dict shape (see ``workflow.py``'s module docstring).
    required_info: list[str] = []
    rationale: str
    give_get_obtained: str | None
    expires_at: datetime.date | None
    # The raw column plus the read-time derivation (``workflow.effective_status``):
    # an ``approved`` row past ``expires_at`` reads as ``expired`` here even
    # before it is materialised under lock.
    status: str
    effective_status: str
    overdue: bool = False
    overdue_by_seconds: float | None = None
    # Plan §R3 "Effects of a decision": a rejection "surfaces 'approval
    # rejected, redline must be revised'" -- carried here rather than on
    # ``RedlineDTO`` (task 8.4 owns only the ``exception_status`` field
    # there), since the message is about *this* decision record.
    advisory_message: str | None = None
    created_at: datetime.datetime
    updated_at: datetime.datetime


class ApproveExceptionRequest(BaseModel):
    """``decided_by``/``acting_role_key`` are self-asserted: they guard
    against mistakes and leave an audit trail, but there is no auth layer
    behind them (task 8.3's workflow module docstring; plan §R3)."""

    decided_by: str
    acting_role_key: str
    provided_info: dict[str, str] | None = None
    expires_at: datetime.date | None = None
    decision_note: str | None = None


class RejectExceptionRequest(BaseModel):
    """Self-asserted identity, as above. ``decision_note`` is required."""

    decided_by: str
    acting_role_key: str
    decision_note: str


class ReassignExceptionRequest(BaseModel):
    """Self-asserted identity, as above."""

    role_key: str
    decided_by: str
    acting_role_key: str | None = None


class WithdrawExceptionRequest(BaseModel):
    """Self-asserted identity, as above."""

    decided_by: str
    acting_role_key: str | None = None
