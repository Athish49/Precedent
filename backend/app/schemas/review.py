from __future__ import annotations

import datetime
import uuid

from pydantic import BaseModel

from app.schemas.redline import RedlineDTO


class RunReviewRequest(BaseModel):
    contract_id: uuid.UUID
    stance_mode: str = "balanced"


class WebhookRequest(BaseModel):
    contract_id: uuid.UUID
    stance_mode: str = "balanced"


class ReviewRunDTO(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    contract_id: uuid.UUID
    trigger: str
    gate_decision: str | None
    gate_reason: dict | None
    status: str
    started_at: datetime.datetime
    completed_at: datetime.datetime | None
    # Task 8.4 / plan §R3 "Effects of a decision": derived, never read off
    # `gate_decision` (the historical record, never modified by this task).
    # "cleared" requires every non-green flag on this run to be covered by
    # an approved or pre-approved exception AND at least one exception row
    # to exist -- a quality-failure run with zero rows is never "cleared".
    # Defaults to "pending" for any caller that builds this DTO without
    # resolving it (e.g. a plain `model_validate(run)` elsewhere).
    approval_state: str = "pending"


class RunReviewResponse(BaseModel):
    run: ReviewRunDTO
    gate_decision: str
    gate_reason: dict
    redlines: list[RedlineDTO]
    flags_count: int
    risk_score: float | None


class RunReviewAcceptedResponse(BaseModel):
    """Task 3.11 / P2-E (part 2): the 202 body for ``POST /review/run`` and
    ``POST /review/webhook`` -- the review_run row was created and
    committed synchronously, but the actual review (S2 + S3 + gate) runs in
    the background. Clients poll ``GET /review/runs/{run_id}`` for the
    outcome (``RunReviewResponse``)."""

    run_id: uuid.UUID
    status: str = "running"
