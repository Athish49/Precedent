"""Playbook exceptions: approved departures from the playbook (task 1.3).

``PlaybookException`` is bucket 13 ("Outcomes") of ``playbook_plan.md``
section 2, defined fully in section 3.13. It records what was conceded, to
whom, under which rule and rung, with the approval that authorised it. A
yellow rung creates one of these in ``requested`` status (plan section 5.4).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Index, Integer, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class PlaybookException(Base):
    """An approved departure from the playbook (``playbook_plan.md`` section 3.13).

    ``status`` moves through ``requested`` -> ``approved`` / ``rejected`` /
    ``expired`` / ``withdrawn`` (migration 029; task 8.2; §R3), so this table
    carries ``updated_at`` with ``onupdate`` like the other mutable playbook
    tables, in addition to ``created_at``.
    """

    __tablename__ = "playbook_exception"
    __table_args__ = (
        Index("ix_playbook_exception_contract_id", "contract_id"),
        Index("ix_playbook_exception_rule_key", "rule_key"),
        Index("ix_playbook_exception_flag_id", "flag_id"),
        # Migration 029 (task 8.2; §R3's dedup requirement): stops the same
        # deviation producing a second open row. Scoped to "open" statuses
        # only -- a withdrawn/rejected/expired row must not block a fresh
        # request carrying the same key.
        CheckConstraint(
            "status IN ('requested', 'unassigned', 'approved', 'rejected', 'expired', 'withdrawn')",
            name="ck_playbook_exception_status",
        ),
        Index(
            "uq_playbook_exception_contract_dedup_open",
            "contract_id",
            "dedup_key",
            unique=True,
            postgresql_where=text("status IN ('requested', 'unassigned', 'approved')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    contract_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contract.id", name="fk_playbook_exception_contract", ondelete="CASCADE"),
        nullable=False,
    )
    review_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("review_run.id", name="fk_playbook_exception_review_run"),
        nullable=True,
    )
    # Nullable (task 4.6): a request row created directly from the gate for
    # an ungoverned flag has no resolved ``PlaybookRule`` row to point at.
    rule_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("playbook_rule.id", name="fk_playbook_exception_rule"),
        nullable=True,
    )
    rule_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    position_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("rule_position.id", name="fk_playbook_exception_position"),
        nullable=True,
    )
    # task 4.6: the flag this request/exception was raised for.
    flag_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("flag.id", name="fk_playbook_exception_flag", ondelete="SET NULL"),
        nullable=True,
    )
    # Migration 029 (task 8.2): denormalised from the linked flag/position so
    # dedup_key and routing don't need a join. NULL when there is no
    # flag_id/position_id to read it from (no FK of its own, matching
    # flag.clause_key -- see that model's own comment).
    clause_key: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    rung: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Migration 029 (task 8.2): the single source of truth for collapsing a
    # repeat approval request into its existing open row -- see
    # app/services/approvals/resolver.py::dedup_key for the exact formula
    # this column's value must match.
    dedup_key: Mapped[str] = mapped_column(Text, nullable=False)
    zone: Mapped[str] = mapped_column(Text, nullable=False)
    # Nullable (task 4.6): a gate-created ``requested`` row has nothing
    # agreed yet -- "agreed_text" only exists once someone actually accepts
    # a rung (``operations._create_exception_for_acceptance``).
    agreed_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    parameter_values: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    # Nullable (task 4.6): no approver could be resolved -> status
    # "unassigned" instead of a fabricated role id.
    approver_role_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("approver_role.id", name="fk_playbook_exception_approver_role"),
        nullable=True,
    )
    # Nullable (task 4.6): unset until someone actually approves/rejects
    # this row -- no more "pending" placeholder string.
    approved_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Migration 029 (task 8.2): the decision audit trail task 8.3's workflow
    # writes to. Backfilled from approved_by/approved_at for any row that
    # predates this migration; a row's actual decision role (which may
    # differ from the resolved approver_role_id -- e.g. general_counsel
    # deciding on a floor override) is recorded separately in
    # decided_role_key.
    decided_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_role_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Migration 029 (task 8.2): set only when a block red line or a
    # non-negotiable deviation forced the floor (resolver.Approver's own
    # floor_role_key, mirrored here so a decided row still records why it
    # could never route below that role).
    floor_role_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Migration 029 / D8 (task 8.2, consumed by task 6.3): a green residual
    # risk "suspends" an approval instead of withdrawing it -- these columns
    # exist from this migration on, but nothing sets them until 6.3.
    suspended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    suspended_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    requested_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    sla_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Migration 029 (task 8.2): a JSON *list* of strings (the frontend's
    # GateReason.requiredInfo -- frontend/components/automations/gate-reason.ts:16
    # -- and the escalation-matrix seed data -- e.g.
    # seed/playbooks/data/halcyon/authority.yaml -- both read/write this as
    # string[], never as an object), not the dict the pre-029 column type
    # hint claimed.
    required_info: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    give_get_obtained: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
