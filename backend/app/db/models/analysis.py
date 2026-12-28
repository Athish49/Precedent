from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class AnalysisRun(Base):
    """One run of ``analyze()`` for a contract (task 4.1; plan section B4).

    Replaces the earlier delete-then-insert-on-rerun approach: a contract's
    ``flag``/``risk_score``/``redline`` rows are now scoped to the run that
    produced them, so history survives a rerun instead of being overwritten.
    At most one ``running`` and one ``is_current`` row exist per contract at
    any time (enforced by the two partial unique indexes below).
    """

    __tablename__ = "analysis_run"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running','completed','failed')", name="ck_analysis_run_status"
        ),
        Index("ix_analysis_run_contract_id", "contract_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    contract_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contract.id", name="fk_analysis_run_contract", ondelete="CASCADE"),
        nullable=False,
    )
    contract_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contract_version.id", name="fk_analysis_run_contract_version"),
        nullable=True,
    )
    review_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("review_run.id", name="fk_analysis_run_review_run", ondelete="SET NULL"),
        nullable=True,
    )
    playbook_version_ids: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    weights_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    input_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # pending_fixes.md #3: everything a fresh run computed that isn't a
    # Flag/RiskScore row of its own -- today, just the serialised
    # RuleAssessmentDTO list -- so a cache-hit rerun can return the exact
    # same AnalysisResult shape as the fresh run it's standing in for,
    # instead of silently omitting `assessments`/`needs_review_reasons`.
    detail: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Flag(Base):
    __tablename__ = "flag"
    __table_args__ = (
        CheckConstraint(
            "flag_type IN ("
            "'missing','prohibited','non_standard','high_risk','vague','inconsistent','deviation',"
            "'not_assessed','unverified_missing','dependency'"
            ")",
            name="ck_flag_flag_type",
        ),
        CheckConstraint("severity IN ('low','medium','high')", name="ck_flag_severity"),
        CheckConstraint("source IN ('deterministic','llm')", name="ck_flag_source"),
        CheckConstraint("zone IN ('green','yellow','red')", name="ck_flag_zone"),
        Index("ix_flag_contract_id", "contract_id"),
        Index("ix_flag_clause_id", "clause_id"),
        # Replaces migration 021's COALESCE-based
        # `uq_flag_run_clause_rule_redline` (migration M1 / task 1.1; plan
        # X0): that index's COALESCE sentinels made two NULL rule_keys (or
        # two NULL red_line_ids, etc.) collide with each other even when
        # they were genuinely different findings, and it had no way to
        # keep more than one match of the same red line on the same clause.
        # `dedup_key` is computed in Python (`flag_dedup.dedup_key`) before
        # every insert, so this index is a plain, portable unique index.
        UniqueConstraint("analysis_run_id", "dedup_key", name="uq_flag_run_dedup_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    contract_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contract.id", name="fk_flag_contract", ondelete="CASCADE"),
        nullable=False,
    )
    # FK added by migration 016 (doc_proc task 1.1); SET NULL on clause delete.
    clause_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("clause.id", name="fk_flag_clause", ondelete="SET NULL"),
        nullable=True,
    )
    # review_run_id has no FK: review_run now exists (task 1.3 added the
    # table), but a FK here is deferred to a later constraint-tightening
    # pass (plan section B4's 014b), not part of this nullable-columns task.
    review_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    flag_type: Mapped[str] = mapped_column(Text, nullable=False)
    severity: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    char_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    char_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    detail: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    matched_rule_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # Added by migration 012 (task 1.3; plan section 4); populated on every
    # ``analyze()`` call since task 1.11 (Layer 1) / 1.5-1.7 (Layer 2) landed.
    rule_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    position_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("rule_position.id", name="fk_flag_rule_position"),
        nullable=True,
    )
    red_line_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("red_line.id", name="fk_flag_red_line"),
        nullable=True,
    )
    zone: Mapped[str] = mapped_column(Text, nullable=False)
    parameter_values: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # Added by migration 020 (task 4.1; plan section B4); tightened to
    # NOT NULL with a CHECK on zone by migration 021 (task 4.5) once
    # ``analyze()`` was rewired onto the run table (task 4.3) and every
    # flag is guaranteed to carry a real run and a real zone.
    analysis_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("analysis_run.id", name="fk_flag_analysis_run", ondelete="CASCADE"),
        nullable=False,
    )
    contract_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contract_version.id", name="fk_flag_contract_version"),
        nullable=True,
    )
    clause_key: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    playbook_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("playbook_version.id", name="fk_flag_playbook_version"),
        nullable=True,
    )
    clause_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    approver_role_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("approver_role.id", name="fk_flag_approver_role"),
        nullable=True,
    )
    needs_review: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    non_negotiable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    needs_judgment: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Nullable until migration 021; backfilled and tightened to NOT NULL by
    # migration M1 (task 1.1; plan X0) alongside `uq_flag_run_dedup_key`
    # above. Written by `flag_dedup.dedup_key` on every insert.
    dedup_key: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class RiskScore(Base):
    __tablename__ = "risk_score"
    __table_args__ = (
        CheckConstraint(
            "max_clause_severity IN ('low','medium','high')",
            name="ck_risk_score_max_severity",
        ),
        UniqueConstraint("analysis_run_id", name="uq_risk_score_analysis_run"),
        Index("ix_risk_score_contract_id", "contract_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    contract_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contract.id", name="fk_risk_score_contract", ondelete="CASCADE"),
        nullable=False,
    )
    clause_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    score: Mapped[float] = mapped_column(Float, nullable=False)
    max_clause_severity: Mapped[str | None] = mapped_column(Text, nullable=True)
    weights_version: Mapped[str] = mapped_column(Text, nullable=False)
    # Added by migration 012 (task 1.3; plan section 4); set by
    # ``max_zone_for_flags()`` on every ``analyze()`` call since task 1.2.
    max_zone: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Added by migration 020 (task 4.1; plan section B4); tightened to
    # NOT NULL UNIQUE by migration 021 (task 4.5) — one risk_score row per
    # analysis_run, not per contract.
    analysis_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("analysis_run.id", name="fk_risk_score_analysis_run", ondelete="CASCADE"),
        nullable=False,
    )
    red_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    yellow_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
