from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Redline(Base):
    """A single clause redline proposal with tracked changes and NMS rationale."""

    __tablename__ = "redline"
    __table_args__ = (
        CheckConstraint(
            "stance_mode IN ('light','balanced','firm')",
            name="ck_redline_stance_mode",
        ),
        # Widened by migration 012 (task 1.3; plan section 4) from
        # "IN ('preferred','fallback')" to allow any fallback rung, e.g.
        # 'fallback_1', 'fallback_2', ... `toggle_fallback`
        # (app/services/redline/operations.py) no longer writes the bare
        # literal "fallback" either: it walks the whole ladder
        # (preferred -> fallback_1 -> fallback_2 -> ... -> back to
        # preferred), always writing a concrete rung.
        CheckConstraint(
            "position = 'preferred' OR position ~ '^fallback_[0-9]+$'",
            name="ck_redline_position",
        ),
        CheckConstraint(
            "status IN ('proposed','accepted','rejected','auto_applied','escalated')",
            name="ck_redline_status",
        ),
        Index("ix_redline_contract_id", "contract_id"),
        Index("ix_redline_flag_id", "flag_id"),
        # Added by migration 030 (task 3.7; plan §B4, P1-C corrected by Part
        # B, C5): one redline per clause, and a second grain for insertion
        # redlines that have no clause_id. NULL analysis_run_id rows never
        # collide with each other under either index (NULL is distinct from
        # NULL in a unique index).
        Index(
            "uq_redline_run_clause",
            "analysis_run_id",
            "clause_id",
            unique=True,
            postgresql_where=text("clause_id IS NOT NULL"),
        ),
        Index(
            "uq_redline_run_flag_insertion",
            "analysis_run_id",
            "flag_id",
            unique=True,
            postgresql_where=text("clause_id IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    contract_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contract.id", name="fk_redline_contract", ondelete="CASCADE"),
        nullable=False,
    )
    # FK added by migration 016 (doc_proc task 1.1); SET NULL on clause delete.
    clause_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("clause.id", name="fk_redline_clause", ondelete="SET NULL"),
        nullable=True,
    )
    flag_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # FK added by migration 030 (task 3.7; plan §B4), SET NULL on orphan
    # cleanup: rows with no matching review_run are nulled out first.
    review_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("review_run.id", name="fk_redline_review_run", ondelete="SET NULL"),
        nullable=True,
    )
    # Added by migration 020 (task 4.1; plan section B4).
    analysis_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("analysis_run.id", name="fk_redline_analysis_run", ondelete="CASCADE"),
        nullable=True,
    )
    # Added by migration 030 (task 3.7; plan §B4). Backfilled from
    # analysis_run.contract_version_id via analysis_run_id; set by the
    # application from here on (task 3.8).
    contract_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contract_version.id", name="fk_redline_contract_version", ondelete="SET NULL"),
        nullable=True,
    )
    # Added by migration 030 (task 3.7; plan §B4). Denormalises flag.clause_key
    # (itself not a FK); backfilled via flag_id.
    clause_key: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # Added by migration 030 (task 3.7; plan §B4, N10): which clause this
    # redline targets/replaces, independent of clause_id.
    target_clause_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("clause.id", name="fk_redline_target_clause", ondelete="SET NULL"),
        nullable=True,
    )
    # Added by migration 030 (task 3.7; plan §B4, C6). No delete rule specified
    # by the plan; left at the default (NO ACTION), like position_id/objection_id
    # below.
    playbook_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("playbook_version.id", name="fk_redline_playbook_version"),
        nullable=True,
    )
    # New columns (task 1.3; plan section 4). Nullable; the redline-from-the-
    # ladder feature (task 4.6) is what sets them.
    position_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("rule_position.id", name="fk_redline_position"),
        nullable=True,
    )
    objection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("rule_objection.id", name="fk_redline_objection"),
        nullable=True,
    )
    stance_mode: Mapped[str] = mapped_column(Text, nullable=False)
    position: Mapped[str] = mapped_column(Text, nullable=False)
    replacement_text: Mapped[str] = mapped_column(Text, nullable=False)
    tracked_changes: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    alternatives: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    explanation: Mapped[str] = mapped_column(Text, nullable=False)
    counterparty_comment: Mapped[str] = mapped_column(Text, nullable=False)
    rationale: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="proposed")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
