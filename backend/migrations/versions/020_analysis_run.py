"""analysis_run table and provenance columns (task 4.1)

Introduces ``analysis_run`` — the run-scoped record that ``analyze()`` will
be rewired onto by task 4.3, replacing today's delete-then-insert /
interim-advisory-lock approach (task 1.12) with real history. This migration
only adds the table and nullable columns and backfills them; task 4.3 is the
one that changes application behaviour.

``analysis_run`` columns: ``id``, ``contract_id`` (FK CASCADE),
``contract_version_id`` (nullable FK to ``contract_version.id``, no action on
delete so a run's version reference survives version pruning), ``review_run_id``
(nullable FK SET NULL), ``playbook_version_ids`` jsonb, ``prompt_version``,
``model``, ``weights_version``, ``status`` (CHECK running/completed/failed),
``input_hash``, ``is_current`` bool, ``started_at``, ``completed_at``. Two
partial unique indexes enforce at most one ``running`` and one
``is_current`` run per contract at a time.

``flag`` gains nullable ``analysis_run_id`` (FK CASCADE — a deleted run takes
its own flags with it), ``contract_version_id``, ``clause_key``,
``playbook_version_id`` (FK, no action — see plan's own "RESTRICT" note;
``ON DELETE RESTRICT`` is Postgres's default for an FK with no explicit
action, so no explicit ``ondelete`` is passed here), ``clause_type``,
``approver_role_id`` (FK, no action), ``needs_review`` (bool, default
false), ``non_negotiable``, ``needs_judgment`` (both bool, default false —
additive counterparts to the in-memory ``AnalysisFlag`` dataclass fields
task 2.2 already added in ``contract_analysis/models.py``; that dataclass is
the business-logic shape evaluate_finding returns, this ``Flag`` ORM class
is the persisted row task 4.3 will map it onto), ``dedup_key``.

Also widens ``ck_flag_flag_type`` to include ``not_assessed`` (task 1.7,
emitted when Layer 2 can't get a usable extraction for a clause/rule even
after a re-ask) and ``unverified_missing`` (task 2.5, emitted when a
required clause family can't be confirmed present or absent). Both values
are already produced by application code today; without this the next
``analyze()`` call that hits either path fails its INSERT against the
existing CHECK constraint.

``risk_score`` gains nullable ``analysis_run_id`` (FK CASCADE), ``red_count``,
``yellow_count`` (both int). ``redline`` gains nullable ``analysis_run_id``
(FK CASCADE). ``review_run`` gains nullable ``analysis_run_id`` (FK SET
NULL — a run can outlive the specific review_run that triggered it) and
``contract_version_id``.

Does NOT add ``flag.clause_id`` / ``redline.clause_id`` FKs — Document
Processing's migration 016 already added both (confirmed by reading that
migration before writing this one); redoing them here would error on
``CREATE CONSTRAINT`` against an already-existing constraint name.

Backfill (skipped under ``context.is_offline_mode()``, matching migration
012's approach — an offline ``--sql`` render has no connection to read
existing rows from, and the live database has 0 rows in these tables today
so skipping changes nothing there): for every contract that has at least one
``flag`` or ``risk_score`` row, create one synthetic ``analysis_run`` with
``status='completed'``, ``is_current=true``, and backfill
``flag.analysis_run_id`` / ``risk_score.analysis_run_id`` to point at it.
Also backfills ``flag.zone`` from ``severity`` (high -> red, medium ->
yellow, low -> green) wherever ``zone IS NULL``, and de-duplicates
``risk_score`` down to the most-recently-created row per contract (the
plan's "one risk_score per contract" assumption that migration 014b will
later enforce with a unique constraint).

Revision ID: t0u1v2w3x4y5
Revises: s9t0u1v2w3x4
Create Date: 2026-11-30
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

revision: str = "t0u1v2w3x4y5"
down_revision: str | None = "s9t0u1v2w3x4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SEVERITY_TO_ZONE = {"high": "red", "medium": "yellow", "low": "green"}


def _now() -> datetime:
    return datetime.now(UTC)


def _backfill(bind: sa.engine.Connection) -> None:
    """Synthesize one completed, current ``analysis_run`` per contract that
    already has flags or a risk score, and point those rows at it. Also
    backfills ``flag.zone`` from ``severity`` where NULL, and keeps only the
    most recent ``risk_score`` row per contract (task 4.1 step 6)."""
    now = _now()

    contract_ids = {
        row[0]
        for row in bind.execute(
            sa.text(
                "SELECT DISTINCT contract_id FROM flag "
                "UNION SELECT DISTINCT contract_id FROM risk_score"
            )
        ).fetchall()
    }

    for contract_id in contract_ids:
        run_id = uuid.uuid4()
        bind.execute(
            sa.text(
                "INSERT INTO analysis_run "
                "(id, contract_id, status, is_current, started_at, completed_at) "
                "VALUES (:id, :contract_id, 'completed', true, :now, :now)"
            ),
            {"id": run_id, "contract_id": contract_id, "now": now},
        )
        bind.execute(
            sa.text("UPDATE flag SET analysis_run_id = :run_id WHERE contract_id = :contract_id"),
            {"run_id": run_id, "contract_id": contract_id},
        )
        bind.execute(
            sa.text(
                "UPDATE risk_score SET analysis_run_id = :run_id WHERE contract_id = :contract_id"
            ),
            {"run_id": run_id, "contract_id": contract_id},
        )

    for severity, zone in _SEVERITY_TO_ZONE.items():
        bind.execute(
            sa.text("UPDATE flag SET zone = :zone WHERE zone IS NULL AND severity = :severity"),
            {"zone": zone, "severity": severity},
        )

    # Keep only the most-recently-created risk_score row per contract.
    bind.execute(
        sa.text(
            "DELETE FROM risk_score WHERE id NOT IN ("
            "SELECT DISTINCT ON (contract_id) id FROM risk_score "
            "ORDER BY contract_id, created_at DESC)"
        )
    )


def upgrade() -> None:
    # Offline (`--sql`) rendering has no connection to read existing rows
    # from, so the backfill below is skipped in that mode (see the module
    # docstring). Every DDL statement still renders.
    bind = None if context.is_offline_mode() else op.get_bind()

    # ---- `analysis_run` (new table) ----------------------------------------
    op.create_table(
        "analysis_run",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("contract_id", sa.UUID(), nullable=False),
        sa.Column("contract_version_id", sa.UUID(), nullable=True),
        sa.Column("review_run_id", sa.UUID(), nullable=True),
        sa.Column("playbook_version_ids", postgresql.JSONB(), nullable=True),
        sa.Column("prompt_version", sa.Text(), nullable=True),
        sa.Column("model", sa.Text(), nullable=True),
        sa.Column("weights_version", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("input_hash", sa.Text(), nullable=True),
        sa.Column("is_current", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('running','completed','failed')", name="ck_analysis_run_status"
        ),
        sa.ForeignKeyConstraint(
            ["contract_id"], ["contract.id"], name="fk_analysis_run_contract", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["contract_version_id"],
            ["contract_version.id"],
            name="fk_analysis_run_contract_version",
        ),
        sa.ForeignKeyConstraint(
            ["review_run_id"],
            ["review_run.id"],
            name="fk_analysis_run_review_run",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_analysis_run"),
    )
    op.create_index("ix_analysis_run_contract_id", "analysis_run", ["contract_id"])
    op.create_index(
        "ux_analysis_run_one_running_per_contract",
        "analysis_run",
        ["contract_id"],
        unique=True,
        postgresql_where=sa.text("status = 'running'"),
    )
    op.create_index(
        "ux_analysis_run_one_current_per_contract",
        "analysis_run",
        ["contract_id"],
        unique=True,
        postgresql_where=sa.text("is_current"),
    )

    # ---- `flag` ---------------------------------------------------------------
    op.drop_constraint("ck_flag_flag_type", "flag", type_="check")
    op.create_check_constraint(
        "ck_flag_flag_type",
        "flag",
        "flag_type IN ("
        "'missing','prohibited','non_standard','high_risk','vague','inconsistent','deviation',"
        "'not_assessed','unverified_missing'"
        ")",
    )
    op.add_column("flag", sa.Column("analysis_run_id", sa.UUID(), nullable=True))
    op.add_column("flag", sa.Column("contract_version_id", sa.UUID(), nullable=True))
    op.add_column("flag", sa.Column("clause_key", sa.UUID(), nullable=True))
    op.add_column("flag", sa.Column("playbook_version_id", sa.UUID(), nullable=True))
    op.add_column("flag", sa.Column("clause_type", sa.Text(), nullable=True))
    op.add_column("flag", sa.Column("approver_role_id", sa.UUID(), nullable=True))
    op.add_column(
        "flag", sa.Column("needs_review", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.add_column(
        "flag",
        sa.Column("non_negotiable", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "flag", sa.Column("needs_judgment", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.add_column("flag", sa.Column("dedup_key", sa.Text(), nullable=True))
    op.create_foreign_key(
        "fk_flag_analysis_run",
        "flag",
        "analysis_run",
        ["analysis_run_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_flag_contract_version", "flag", "contract_version", ["contract_version_id"], ["id"]
    )
    op.create_foreign_key(
        "fk_flag_playbook_version", "flag", "playbook_version", ["playbook_version_id"], ["id"]
    )
    op.create_foreign_key(
        "fk_flag_approver_role", "flag", "approver_role", ["approver_role_id"], ["id"]
    )

    # ---- `risk_score` -------------------------------------------------------
    op.add_column("risk_score", sa.Column("analysis_run_id", sa.UUID(), nullable=True))
    op.add_column("risk_score", sa.Column("red_count", sa.Integer(), nullable=True))
    op.add_column("risk_score", sa.Column("yellow_count", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_risk_score_analysis_run",
        "risk_score",
        "analysis_run",
        ["analysis_run_id"],
        ["id"],
        ondelete="CASCADE",
    )

    # ---- `redline` ------------------------------------------------------------
    op.add_column("redline", sa.Column("analysis_run_id", sa.UUID(), nullable=True))
    op.create_foreign_key(
        "fk_redline_analysis_run",
        "redline",
        "analysis_run",
        ["analysis_run_id"],
        ["id"],
        ondelete="CASCADE",
    )

    # ---- `review_run` -----------------------------------------------------------
    op.add_column("review_run", sa.Column("analysis_run_id", sa.UUID(), nullable=True))
    op.add_column("review_run", sa.Column("contract_version_id", sa.UUID(), nullable=True))
    op.create_foreign_key(
        "fk_review_run_analysis_run",
        "review_run",
        "analysis_run",
        ["analysis_run_id"],
        ["id"],
        ondelete="SET NULL",
    )

    if bind is not None:
        _backfill(bind)


def downgrade() -> None:
    op.drop_constraint("fk_review_run_analysis_run", "review_run", type_="foreignkey")
    op.drop_column("review_run", "contract_version_id")
    op.drop_column("review_run", "analysis_run_id")

    op.drop_constraint("fk_redline_analysis_run", "redline", type_="foreignkey")
    op.drop_column("redline", "analysis_run_id")

    op.drop_constraint("fk_risk_score_analysis_run", "risk_score", type_="foreignkey")
    op.drop_column("risk_score", "yellow_count")
    op.drop_column("risk_score", "red_count")
    op.drop_column("risk_score", "analysis_run_id")

    op.drop_constraint("fk_flag_approver_role", "flag", type_="foreignkey")
    op.drop_constraint("fk_flag_playbook_version", "flag", type_="foreignkey")
    op.drop_constraint("fk_flag_contract_version", "flag", type_="foreignkey")
    op.drop_constraint("fk_flag_analysis_run", "flag", type_="foreignkey")
    op.drop_column("flag", "dedup_key")
    op.drop_column("flag", "needs_judgment")
    op.drop_column("flag", "non_negotiable")
    op.drop_column("flag", "needs_review")
    op.drop_column("flag", "approver_role_id")
    op.drop_column("flag", "clause_type")
    op.drop_column("flag", "playbook_version_id")
    op.drop_column("flag", "clause_key")
    op.drop_column("flag", "contract_version_id")
    op.drop_column("flag", "analysis_run_id")
    op.drop_constraint("ck_flag_flag_type", "flag", type_="check")
    op.create_check_constraint(
        "ck_flag_flag_type",
        "flag",
        "flag_type IN ("
        "'missing','prohibited','non_standard','high_risk','vague','inconsistent','deviation'"
        ")",
    )

    op.drop_index("ux_analysis_run_one_current_per_contract", table_name="analysis_run")
    op.drop_index("ux_analysis_run_one_running_per_contract", table_name="analysis_run")
    op.drop_index("ix_analysis_run_contract_id", table_name="analysis_run")
    op.drop_table("analysis_run")
