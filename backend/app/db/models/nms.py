from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class DecisionEvent(Base):
    """Append-only log of negotiation decisions.

    Patterns are computed at read time via the ``counterparty_pattern`` SQL view
    (not a maintained table).  Do not UPDATE rows — append new events instead
    (the view uses ORDER BY created_at DESC to pick the latest final_text).

    ``actor`` (migration 036; task 9.3 / N14 part 2) distinguishes *our*
    reviewer's accept/reject decisions (``record_decision`` in
    ``app/services/redline/operations.py``, which never sets it -- it keeps
    the column's ``'reviewer'`` default) from the counterparty's own
    response to a redline we sent, detected after the fact by
    ``app/services/redline/response_detection.py`` and stored by
    ``app/services/redline/response_runner.py``. ``counterparty_pattern``
    (this migration) is filtered to ``actor='reviewer'`` so the reviewer-
    facing "accept rate" stat never mixes the two populations; task 9.4
    (blocked) is expected to add a second, counterparty-only view.
    """

    __tablename__ = "decision_event"
    __table_args__ = (
        # Widened by migration 039 (P3 "'Modified' outcome", owner-approved)
        # to add 'modified': a reviewer's accept-with-edit, recorded
        # distinctly from a clean 'accepted' so counterparty_pattern/
        # reviewer_pattern can count it as decided without counting it as
        # a clean accept. redline.status stays 'accepted' either way (see
        # that migration's docstring).
        CheckConstraint(
            "outcome IN ('pending','accepted','rejected','countered','modified')",
            name="ck_decision_event_outcome",
        ),
        CheckConstraint(
            "actor IN ('reviewer','counterparty')",
            name="ck_decision_event_actor",
        ),
        Index("ix_decision_event_counterparty_clause", "counterparty_id", "clause_type"),
        Index("ix_decision_event_contract_id", "contract_id"),
        # Idempotency for the N14 trigger (task 9.3): re-running the
        # post-ingest hook for the same (redline, response version) pair
        # must never create a second counterparty event. Partial -- the
        # reviewer-side rows this table already carries never set
        # redline_id, so they are untouched by this constraint.
        Index(
            "uq_decision_event_redline_response_version",
            "redline_id",
            "response_version_id",
            unique=True,
            postgresql_where=text("redline_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    contract_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contract.id", name="fk_decision_event_contract", ondelete="CASCADE"),
        nullable=False,
    )
    # Nullable (task 4.6): a redline can be generated before a counterparty
    # is known (e.g. drafting from a template). Writing a zero/nil UUID
    # placeholder here was the bug task 1.3's agent flagged; the column is
    # widened to actually allow NULL (migration 013) instead.
    counterparty_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("party.id", name="fk_decision_event_party"),
        nullable=True,
    )
    clause_type: Mapped[str] = mapped_column(Text, nullable=False)
    position_offered: Mapped[str] = mapped_column(Text, nullable=False)
    recommended_stance: Mapped[str] = mapped_column(Text, nullable=False)
    outcome: Mapped[str | None] = mapped_column(Text, nullable=True)
    final_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    # New columns (task 1.3; plan section 4). Nullable; populated by the
    # reviewer-side writers (`persist.py` at generation time, and
    # `record_decision` in `operations.py` at decision time) for a
    # rule-governed redline -- the ungoverned/free-form case still leaves
    # all four NULL, as before this task. The counterparty-side writer
    # (`response_runner.py`, task 9.3) sets `rule_key`, `position_id` and
    # `playbook_version_id` but does not set `rule_id`.
    rule_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("playbook_rule.id", name="fk_decision_event_rule"),
        nullable=True,
    )
    rule_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    position_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("rule_position.id", name="fk_decision_event_position"),
        nullable=True,
    )
    playbook_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("playbook_version.id", name="fk_decision_event_playbook_version"),
        nullable=True,
    )
    # New columns (migration 036; task 9.3). ``actor`` defaults to
    # 'reviewer' at the DB level (every existing/ordinary row), so nothing
    # written before this task changes meaning. ``redline_id`` and
    # ``response_version_id`` are only ever set together, by
    # ``response_runner.py``, and back the idempotency index above.
    # ``response_detail`` carries the classifier's fine-grained ``detail``
    # dict (task 9.2's ``classify()``) for a counterparty event; NULL for
    # every reviewer-side row.
    actor: Mapped[str] = mapped_column(Text, nullable=False, server_default="reviewer")
    response_detail: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    redline_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("redline.id", name="fk_decision_event_redline", ondelete="SET NULL"),
        nullable=True,
    )
    response_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "contract_version.id", name="fk_decision_event_response_version", ondelete="SET NULL"
        ),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
