from __future__ import annotations

import datetime
import uuid
from typing import Any, Literal

from pydantic import BaseModel, model_validator


class GenerateRedlinesRequest(BaseModel):
    # Plan P1-D: typed so FastAPI/Pydantic 422s on a bad value instead of
    # letting it reach a DB CHECK constraint or a ValueError (500).
    stance_mode: Literal["light", "balanced", "firm"]
    # Plan P1-C / task 3.8. Reserved: until task 3.12 builds the real
    # input_hash, a 'proposed' redline is always treated as differing from
    # its prior inputs and regenerated regardless of this flag -- a
    # non-'proposed' (decided) redline is never regenerated, force or not.
    force: bool = False


class AlternativeDTO(BaseModel):
    """One ladder rung offered alongside the primary redline.

    Task 5.11 / P2-J: mirrors ``app.core.llm.schemas.redline.
    AlternativeProposal`` field-for-field -- that is the exact shape
    ``persist.py`` serialises (``model_dump(mode="json")``) into
    ``redline.alternatives`` (JSONB), including task 4.6's
    ``position_id``/``rung`` and task 5.7 / N8's rung metadata (``zone``,
    ``approver_role_key``, ``give_get``, ``summary``, ``internal_note``).
    Previously this ground-truth-audit-flagged DTO existed but every call
    site typed ``alternatives`` as a raw ``list[dict]`` instead of using it.
    """

    label: str
    text: str
    position_id: uuid.UUID | None = None
    rung: int | None = None
    zone: str | None = None
    approver_role_id: uuid.UUID | None = None
    approver_role_key: str | None = None
    give_get: str | None = None
    summary: str | None = None
    internal_note: str | None = None


class _AttrFallback:
    """Proxy used by ``RedlineDTO._lift_rationale_signals`` for a non-dict
    input (an ORM ``Redline`` row, or a duck-typed stand-in such as a
    ``SimpleNamespace`` in tests).

    ``model_validate``'s ``from_attributes=True`` extraction does
    ``getattr(obj, field_name)`` for every declared field. Swapping the
    ``before``-validator's input for a plain dict (as the dict branch
    above does) would break that for every field this class doesn't also
    carry (``id``, ``contract_id``, ...). This wraps the original object
    instead: the three derived signals resolve from *derived*, and every
    other attribute lookup falls through to the wrapped object untouched.
    """

    def __init__(self, obj: Any, derived: dict) -> None:
        self._obj = obj
        self._derived = derived

    def __getattr__(self, name: str) -> Any:
        derived = object.__getattribute__(self, "_derived")
        if name in derived:
            return derived[name]
        return getattr(object.__getattribute__(self, "_obj"), name)


class RedlineDTO(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    contract_id: uuid.UUID
    clause_id: uuid.UUID | None
    flag_id: uuid.UUID | None
    stance_mode: str
    position: str
    replacement_text: str
    tracked_changes: list[dict]
    alternatives: list[AlternativeDTO]
    explanation: str
    counterparty_comment: str
    rationale: dict
    # Plan §0 / task 5.11 docstring item: 'auto_applied' and 'escalated' are
    # part of the ck_redline_status CHECK constraint but are never actually
    # written by this codebase -- escalation and auto-apply are
    # `review_run.gate_decision` concepts, not per-redline-row ones. A
    # `status` of one of those two values would mean some future code path
    # started writing them; as of this task, only 'proposed'/'accepted'/
    # 'rejected' are ever observed here.
    status: str
    created_at: datetime.datetime
    # Task 8.4 / plan §R3 "Effects of a decision": the linked exception's
    # (if any, via flag_id) effective_status -- "approved", "rejected",
    # "requested", "unassigned", "expired" or "withdrawn" -- or None when
    # this redline has no flag_id or the flag has no exception row. Not a
    # column: only a route that resolves it populates it; a bare
    # ``model_validate(redline_row)`` elsewhere leaves it at this default.
    # Deciding the exception never reverts the redline's own `status`.
    exception_status: str | None = None

    # -- Task 5.11 / P2-J: surface the quality signal --------------------
    #
    # `interference_detected`/`validation_warnings`/`unanchored` are not
    # columns on `Redline` -- they live inside the already-persisted
    # `rationale` dict (populated at generation time by `persist.py`, and
    # refreshed on every toggle/refine by `operations.
    # _reselect_objection_and_revalidate` -- tasks 2.1/5.2/5.7/5.10). The
    # `_lift_rationale_signals` validator below lifts them onto the DTO
    # itself so every existing call site's bare
    # ``RedlineDTO.model_validate(redline_row)`` picks them up for free,
    # with no extra plumbing required at each of generate/get/toggle/
    # refine/decision.
    interference_detected: bool = False
    validation_warnings: list | None = None
    unanchored: bool = False

    # `position_id`/`objection_id` and `analysis_run_id`/`review_run_id`
    # are plain columns on `Redline` (migrations 012 and 020/030) that were
    # never exposed on this DTO before this task -- `from_attributes` reads
    # them like any other field, no extra computation needed.
    position_id: uuid.UUID | None = None
    objection_id: uuid.UUID | None = None
    analysis_run_id: uuid.UUID | None = None
    review_run_id: uuid.UUID | None = None

    # `field_mismatches` (the deviating parameter keys recorded in
    # `Flag.detail["field_mismatches"]` by
    # `app.services.contract_analysis.layer2_content`) and `page_start`/
    # `page_end` (plain columns on the *target* `Clause` row, not on
    # `Redline` itself) both require a join `Redline` alone cannot supply.
    # Like `exception_status` above, these stay at their default on a bare
    # ``model_validate(redline_row)``; only a route holding the associated
    # Flag/Clause row populates them explicitly.
    field_mismatches: list[str] | None = None
    page_start: int | None = None
    page_end: int | None = None

    @model_validator(mode="before")
    @classmethod
    def _lift_rationale_signals(cls, data: Any) -> Any:
        if isinstance(data, dict):
            rationale = data.get("rationale") or {}
            derived = {
                "interference_detected": bool(rationale.get("interference_detected", False)),
                "validation_warnings": rationale.get("validation_warnings"),
                "unanchored": bool(rationale.get("unanchored", False)),
            }
            # An explicit key already in the input dict (e.g. a test
            # constructing a DTO payload directly) wins over the derived
            # value.
            return {**derived, **data}

        rationale = getattr(data, "rationale", None) or {}
        derived = {
            "interference_detected": bool(rationale.get("interference_detected", False)),
            "validation_warnings": rationale.get("validation_warnings"),
            "unanchored": bool(rationale.get("unanchored", False)),
        }
        return _AttrFallback(data, derived)


class GenerateRedlinesResponse(BaseModel):
    redlines: list[RedlineDTO]
    # generate_for_flags' own bookkeeping. skipped/failed entries are
    # {"flag_id": str, "reason": str}; assumptions are human-readable notes
    # (e.g. a guessed party_role) for human review.
    skipped: list[dict] = []
    failed: list[dict] = []
    assumptions: list[str] = []


class ToggleFallbackRequest(BaseModel):
    # Task 6.1 / N11: stepping onto a rung hidden by the active stance's
    # zone policy (e.g. a yellow-zone rung under firm stance) is refused
    # with 409 `needs_confirm` (`operations.NeedsConfirmError`) unless this
    # is True -- a human-override surface, not a hard block, mirroring
    # `DecisionRequest.acknowledge_warnings` below.
    confirm: bool = False


class JumpToRungRequest(BaseModel):
    # P3 "Jump-to-rung endpoint": pick a specific ladder rung directly,
    # instead of stepping through toggle-fallback one rung at a time.
    # 0 means the preferred position; `app.services.redline.operations
    # .jump_to_rung` resolves this against the redline's own rule only.
    rung: int
    confirm: bool = False


class RefineRequest(BaseModel):
    instruction: str


class DecisionRequest(BaseModel):
    # Plan P1-D: typed so a bad value 422s instead of hitting the
    # ck_redline_status CHECK constraint (500). "modified" (P3, owner-
    # approved) is a reviewer edit applied and accepted in one step --
    # `redline.status` still ends up "accepted" (migration 039's own
    # docstring), only `decision_event.outcome` carries "modified".
    outcome: Literal["accepted", "rejected", "modified"]
    final_text: str | None = None
    # Task 5.11 / P2-K: accepting (never rejecting -- a rejected redline
    # needs no sign-off) a redline that has `interference_detected`, a
    # non-empty `validation_warnings`, or `unanchored` set, without this
    # flag, is refused with 409 `acknowledge_required`
    # (`operations.AcknowledgeRequiredError`) -- this is a human-override
    # surface, not a hard block: setting it `True` always proceeds. For
    # "modified" these signals are recomputed fresh against the edited
    # text, never trusted from the original proposal.
    acknowledge_warnings: bool = False

    @model_validator(mode="after")
    def _modified_requires_final_text(self) -> DecisionRequest:
        if self.outcome == "modified" and not (self.final_text or "").strip():
            raise ValueError("final_text is required when outcome is 'modified'")
        return self
