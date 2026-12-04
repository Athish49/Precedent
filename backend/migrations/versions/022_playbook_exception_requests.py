"""playbook_exception becomes the approval-request row too (task 4.6; plan
section B4's approvals item).

Before this migration, ``playbook_exception`` could only represent an
already-accepted deviation: ``rule_id``, ``rule_key``, ``agreed_text``,
``approver_role_id`` and ``approved_by`` were all NOT NULL, and
``operations.py``'s ``_create_exception_for_acceptance`` filled
``approved_by`` with the literal placeholder string ``"pending"`` because
there was nowhere else to put "this hasn't been approved yet". Task 4.6
needs the gate itself to create a ``requested`` row the moment a yellow or
red decision is made -- before anyone has accepted anything, and possibly
for a flag with no resolved rule at all (an ungoverned deviation) or no
resolved approver (routes to ``unassigned`` instead of a fabricated role).

Changes:
  - ``rule_id``, ``rule_key``, ``agreed_text``, ``approver_role_id``,
    ``approved_by`` all become nullable.
  - Adds ``flag_id`` (FK -> ``flag.id``, ON DELETE SET NULL -- an exception
    survives its originating flag being superseded by a rerun),
    ``approved_at``, ``requested_by``, ``sla_due_at``, ``required_info``
    (JSONB, default ``{}``).
  - Backfills the literal ``"pending"`` placeholder to NULL on any existing
    row (there should be none outside manual testing, since this project
    never applies migrations to a shared database, but the migration does
    not assume that).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "v2w3x4y5z6a7"
down_revision: str | None = "u1v2w3x4y5z6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column("playbook_exception", "rule_id", nullable=True)
    op.alter_column("playbook_exception", "rule_key", nullable=True)
    op.alter_column("playbook_exception", "agreed_text", nullable=True)
    op.alter_column("playbook_exception", "approver_role_id", nullable=True)
    op.alter_column("playbook_exception", "approved_by", nullable=True)

    op.add_column(
        "playbook_exception",
        sa.Column("flag_id", sa.dialects.postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_playbook_exception_flag",
        "playbook_exception",
        "flag",
        ["flag_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_playbook_exception_flag_id", "playbook_exception", ["flag_id"])
    op.add_column(
        "playbook_exception", sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("playbook_exception", sa.Column("requested_by", sa.Text(), nullable=True))
    op.add_column(
        "playbook_exception", sa.Column("sla_due_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "playbook_exception",
        sa.Column("required_info", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
    )

    # No live connection in `--sql` (offline) mode -- this UPDATE still
    # renders into the generated SQL either way, it just isn't executed
    # against anything here.
    op.execute(
        sa.text("UPDATE playbook_exception SET approved_by = NULL WHERE approved_by = 'pending'")
    )


def downgrade() -> None:
    op.drop_column("playbook_exception", "required_info")
    op.drop_column("playbook_exception", "sla_due_at")
    op.drop_column("playbook_exception", "requested_by")
    op.drop_column("playbook_exception", "approved_at")
    op.drop_constraint("fk_playbook_exception_flag", "playbook_exception", type_="foreignkey")
    op.drop_index("ix_playbook_exception_flag_id", table_name="playbook_exception")
    op.drop_column("playbook_exception", "flag_id")

    # Restore the "pending" placeholder for any row left NULL so a
    # downgrade doesn't leave NOT-NULL-bound code reading a NULL.
    op.execute(
        sa.text("UPDATE playbook_exception SET approved_by = 'pending' WHERE approved_by IS NULL")
    )
    op.alter_column("playbook_exception", "approved_by", nullable=False)
    op.alter_column("playbook_exception", "approver_role_id", nullable=False)
    op.alter_column("playbook_exception", "agreed_text", nullable=False)
    op.alter_column("playbook_exception", "rule_key", nullable=False)
    op.alter_column("playbook_exception", "rule_id", nullable=False)
