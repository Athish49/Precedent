"""analysis_run constraints, indexes, and view realignment (task 4.5; plan
section B4's 014b).

Migration 020 added ``analysis_run`` and the new provenance columns on
``flag``/``risk_score``/``redline``/``review_run`` as *nullable*, with a
Python-side backfill run only when applied against a live connection. By the
time this migration runs, every row should already have an
``analysis_run_id`` (task 4.3's ``analyze()`` now writes it on every call,
and 020's backfill covered historical rows) — but this migration does not
assume that: it re-backfills defensively (idempotent, a no-op if nothing is
NULL) immediately before tightening each column to NOT NULL, so it is safe
to apply even if 020's backfill was skipped (e.g. the database was created
after 020 without ever going through an un-backfilled state) or if new rows
slipped in between 020 and this migration without a run.

Adds:
  - ``flag.analysis_run_id`` NOT NULL.
  - ``flag.zone`` NOT NULL with a CHECK restricting it to the valid zone
    vocabulary (``green``/``yellow``/``red`` -- see
    ``contract_analysis/models.py::VALID_ZONES``, task 1.0). Backfilled from
    ``severity`` first (same mapping as 020's own backfill) for any flag
    that still has a NULL zone.
  - A plain (non-unique) index on ``(analysis_run_id, clause_key, rule_key,
    red_line_id)``, named ``uq_flag_run_clause_rule_redline`` for historical
    continuity with migration 027's own ``drop_index`` call by that name --
    the name is legacy, the index itself is NOT a uniqueness guard. It was
    originally written as a ``COALESCE``-based *unique* index (portable
    without assuming PG15+'s ``NULLS NOT DISTINCT``), but real production
    data was found to violate that uniqueness: Layer 2's free-text findings
    (``flag_type IN ('high_risk','vague',...)`` with no attached playbook
    rule) always have ``rule_key IS NULL AND red_line_id IS NULL``, and nothing
    in ``clause_key`` (itself unbackfilled by 020 -- every legacy row reads
    as the placeholder ``'contract'``) distinguishes two genuinely different
    findings on the same clause from each other. A unique index here would
    make this migration itself fail against real data (confirmed directly),
    and would make migration 027's later dedup step the thing silently
    deciding which of two distinct findings survives. Left as a plain index
    (still useful for the query patterns it was built for) until migration
    027 lands a real, content-aware dedup key; see that migration's own
    docstring for the full account.
  - ``risk_score.analysis_run_id`` NOT NULL UNIQUE.
  - FKs: ``flag.matched_rule_id`` -> ``playbook_rule.id`` (SET NULL, not
    previously constrained), ``flag.review_run_id`` -> ``review_run.id``
    (SET NULL, not previously constrained -- the column predates
    ``review_run`` existing and was deliberately left unconstrained),
    ``redline.flag_id`` -> ``flag.id`` (SET NULL, not previously
    constrained). ``flag.playbook_version_id`` already has an FK from
    migration 020 with Postgres's default ``NO ACTION`` behaviour, which is
    functionally equivalent to ``RESTRICT`` for an immediately-checked
    constraint (the default, since this FK is not declared ``DEFERRABLE``);
    not recreated here to avoid a needless drop/add of an identical
    constraint.
  - Indexes: ``(analysis_run_id, zone)``, ``(contract_id, zone)``,
    ``rule_key``, ``(playbook_version_id, rule_key)``, ``position_id``,
    ``red_line_id`` on ``flag``.

Rewrites ``v_portfolio_risk`` (``db/views.sql`` is the readable copy, kept in
step by ``tests/unit/test_analytics_views_sql.py``) to drive from
``contract`` with LEFT JOINs to each contract's current completed
``analysis_run`` (so a contract with no analysis yet still appears, with
NULLs/zeros, fixing P2-M's "drops flag-less contracts from averages"), adds
``max_zone`` and red/yellow counts sourced from ``flag.zone`` (not
``severity`` -- the zone is the gate's actual input), and re-weights
``weighted_flag_score`` to match ``scoring._SEVERITY_BASE``'s real
geometric scale (high=9, medium=3, low=1) instead of the view's own
ad-hoc linear 3/2/1. Adds a new ``v_rule_usage`` view (flags x
decision_event x exception by rule_key/rung/version) -- only the flag side
is populated for now, since ``decision_event``/``playbook_exception`` joins
are a different stream's data and are added as LEFT JOINs that simply
produce NULLs until that data exists, per this task's "keep existing column
names, add new ones additively" instruction.

Document Processing migration C (a later migration that drops old
``contract_metadata`` columns and recreates the views that read them) does
not exist yet as of this migration (checked: no migration after 020 in
``migrations/versions/`` besides this one) -- ``v_contract_intelligence``,
``v_contract_value``, ``v_tabular_review`` and ``v_renewal_dashboard`` are
untouched here; that migration owns them.

Downgrade reverses every statement in the opposite order and restores
migration 018's ``v_portfolio_risk`` definition exactly (018 is the last
migration to touch it before this one) and drops ``v_rule_usage``.

Revision ID: u1v2w3x4y5z6
Revises: t0u1v2w3x4y5
Create Date: 2026-11-30
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

from app.core.config import get_settings

revision: str = "u1v2w3x4y5z6"
down_revision: str | None = "t0u1v2w3x4y5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Same mapping task 020's backfill used -- kept in sync deliberately (not
# imported from there, since migrations must not import each other).
_SEVERITY_TO_ZONE = {"high": "red", "medium": "yellow", "low": "green"}

# Sentinel used only inside the COALESCE-based unique index below, chosen to
# be vanishingly unlikely to collide with a real UUID.
_NULL_SENTINEL = "00000000-0000-0000-0000-000000000000"


def _backfill_flag_columns(bind: sa.engine.Connection) -> None:
    """Idempotent: a no-op if nothing is NULL (see module docstring)."""
    for severity, zone in _SEVERITY_TO_ZONE.items():
        bind.execute(
            sa.text("UPDATE flag SET zone = :zone WHERE zone IS NULL AND severity = :severity"),
            {"zone": zone, "severity": severity},
        )
    # Any remaining NULL zone (an unrecognised severity, which the
    # ``ck_flag_severity`` CHECK should already prevent, but defensively)
    # fails safe to red rather than blocking the NOT NULL migration step.
    bind.execute(sa.text("UPDATE flag SET zone = 'red' WHERE zone IS NULL"))

    # A flag with no analysis_run_id at this point predates the run table
    # and was never covered by 020's backfill (e.g. created in a narrow
    # window between 020 being applied and this migration, with no run
    # table write in between -- defensive, should not happen in practice
    # since 4.3 always creates a run first). Attach it to a new synthetic
    # completed run so NOT NULL can still be applied without data loss.
    orphan_contract_ids = {
        row[0]
        for row in bind.execute(
            sa.text("SELECT DISTINCT contract_id FROM flag WHERE analysis_run_id IS NULL")
        ).fetchall()
    }
    for contract_id in orphan_contract_ids:
        bind.execute(
            sa.text(
                "INSERT INTO analysis_run (id, contract_id, status, is_current, started_at) "
                "SELECT gen_random_uuid(), :contract_id, 'completed', "
                "NOT EXISTS (SELECT 1 FROM analysis_run WHERE contract_id = :contract_id), "
                "now()"
            ),
            {"contract_id": contract_id},
        )
        bind.execute(
            sa.text(
                "UPDATE flag SET analysis_run_id = ("
                "SELECT id FROM analysis_run WHERE contract_id = :contract_id "
                "ORDER BY started_at DESC LIMIT 1"
                ") WHERE contract_id = :contract_id AND analysis_run_id IS NULL"
            ),
            {"contract_id": contract_id},
        )


def upgrade() -> None:
    bind = None if context.is_offline_mode() else op.get_bind()
    if bind is not None:
        _backfill_flag_columns(bind)

    op.alter_column("flag", "zone", existing_type=sa.Text(), nullable=False)
    op.create_check_constraint(
        "ck_flag_zone",
        "flag",
        "zone IN ('green', 'yellow', 'red')",
    )
    op.alter_column(
        "flag", "analysis_run_id", existing_type=sa.dialects.postgresql.UUID(), nullable=False
    )

    op.create_index(
        "uq_flag_run_clause_rule_redline",
        "flag",
        [
            "analysis_run_id",
            sa.text(f"COALESCE(clause_key, '{_NULL_SENTINEL}'::uuid)"),
            sa.text(f"COALESCE(rule_key, '{_NULL_SENTINEL}')"),
            sa.text(f"COALESCE(red_line_id, '{_NULL_SENTINEL}'::uuid)"),
        ],
        unique=False,
    )

    op.create_index("ix_flag_run_zone", "flag", ["analysis_run_id", "zone"])
    op.create_index("ix_flag_contract_zone", "flag", ["contract_id", "zone"])
    op.create_index("ix_flag_rule_key", "flag", ["rule_key"])
    op.create_index(
        "ix_flag_playbook_version_rule_key", "flag", ["playbook_version_id", "rule_key"]
    )
    op.create_index("ix_flag_position_id", "flag", ["position_id"])
    op.create_index("ix_flag_red_line_id", "flag", ["red_line_id"])

    op.create_foreign_key(
        "fk_flag_matched_rule",
        "flag",
        "playbook_rule",
        ["matched_rule_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "fk_flag_review_run",
        "flag",
        "review_run",
        ["review_run_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "fk_redline_flag",
        "redline",
        "flag",
        ["flag_id"],
        ["id"],
        ondelete="SET NULL",
    )

    op.alter_column(
        "risk_score", "analysis_run_id", existing_type=sa.dialects.postgresql.UUID(), nullable=False
    )
    op.create_unique_constraint("uq_risk_score_analysis_run", "risk_score", ["analysis_run_id"])

    _upgrade_views()


def _upgrade_views() -> None:
    s = get_settings().db_schema

    op.execute(f"DROP VIEW IF EXISTS {s}.v_portfolio_risk")
    op.execute(
        f"""
        CREATE VIEW {s}.v_portfolio_risk AS
        WITH current_run AS (
            SELECT contract_id, id AS analysis_run_id
            FROM {s}.analysis_run
            WHERE is_current AND status = 'completed'
        ),
        flag_weights AS (
            SELECT
                cr.contract_id,
                SUM(
                    CASE f.severity WHEN 'high' THEN 9 WHEN 'medium' THEN 3 ELSE 1 END
                ) AS weighted_flag_score,
                COUNT(*) FILTER (WHERE f.severity = 'high')   AS high_count,
                COUNT(*) FILTER (WHERE f.severity = 'medium') AS medium_count,
                COUNT(*) FILTER (WHERE f.severity = 'low')    AS low_count,
                COUNT(*) FILTER (WHERE f.zone = 'red')        AS red_count,
                COUNT(*) FILTER (WHERE f.zone = 'yellow')     AS yellow_count,
                COUNT(*)                                       AS total_flags
            FROM current_run cr
            LEFT JOIN {s}.flag f ON f.analysis_run_id = cr.analysis_run_id
            GROUP BY cr.contract_id
        ),
        contract_risk AS (
            SELECT
                c.id AS contract_id,
                fw.weighted_flag_score,
                fw.high_count,
                fw.medium_count,
                fw.low_count,
                fw.red_count,
                fw.yellow_count,
                fw.total_flags,
                rs.score       AS risk_score,
                rs.max_clause_severity,
                rs.max_zone
            FROM {s}.contract c
            LEFT JOIN flag_weights fw ON fw.contract_id = c.id
            LEFT JOIN current_run cr ON cr.contract_id = c.id
            LEFT JOIN {s}.risk_score rs ON rs.analysis_run_id = cr.analysis_run_id
        )
        SELECT
            COUNT(*)                         AS total_contracts,
            SUM(high_count)                  AS total_high_flags,
            SUM(medium_count)                AS total_medium_flags,
            SUM(low_count)                   AS total_low_flags,
            SUM(red_count)                   AS total_red_flags,
            SUM(yellow_count)                AS total_yellow_flags,
            SUM(total_flags)                 AS total_flags,
            ROUND(AVG(COALESCE(weighted_flag_score, 0))::numeric, 2) AS avg_weighted_flag_score,
            ROUND(AVG(risk_score)::numeric, 4)                       AS avg_risk_score,
            COUNT(*) FILTER (WHERE max_clause_severity = 'high')   AS contracts_high_severity,
            COUNT(*) FILTER (WHERE max_clause_severity = 'medium') AS contracts_medium_severity,
            COUNT(*) FILTER (WHERE max_clause_severity = 'low')    AS contracts_low_severity,
            COUNT(*) FILTER (WHERE max_zone = 'red')               AS contracts_max_zone_red,
            COUNT(*) FILTER (WHERE max_zone = 'yellow')            AS contracts_max_zone_yellow,
            COUNT(*) FILTER (WHERE max_zone = 'green')             AS contracts_max_zone_green
        FROM contract_risk
        """
    )

    op.execute(f"DROP VIEW IF EXISTS {s}.v_rule_usage")
    op.execute(
        f"""
        CREATE VIEW {s}.v_rule_usage AS
        SELECT
            f.rule_key,
            f.playbook_version_id,
            pos.rung,
            COUNT(*)                                     AS flag_count,
            COUNT(*) FILTER (WHERE f.zone = 'red')        AS red_count,
            COUNT(*) FILTER (WHERE f.zone = 'yellow')     AS yellow_count,
            COUNT(DISTINCT f.contract_id)                 AS distinct_contracts
        FROM {s}.flag f
        LEFT JOIN {s}.rule_position pos ON pos.id = f.position_id
        WHERE f.rule_key IS NOT NULL
        GROUP BY f.rule_key, f.playbook_version_id, pos.rung
        """
    )


def downgrade() -> None:
    s = get_settings().db_schema

    op.execute(f"DROP VIEW IF EXISTS {s}.v_rule_usage")
    op.execute(f"DROP VIEW IF EXISTS {s}.v_portfolio_risk")
    op.execute(
        f"""
        CREATE VIEW {s}.v_portfolio_risk AS
        WITH flag_weights AS (
            SELECT
                contract_id,
                SUM(
                    CASE severity WHEN 'high' THEN 3 WHEN 'medium' THEN 2 ELSE 1 END
                ) AS weighted_flag_score,
                COUNT(*) FILTER (WHERE severity = 'high')   AS high_count,
                COUNT(*) FILTER (WHERE severity = 'medium') AS medium_count,
                COUNT(*) FILTER (WHERE severity = 'low')    AS low_count,
                COUNT(*)                                     AS total_flags
            FROM {s}.flag
            GROUP BY contract_id
        ),
        contract_risk AS (
            SELECT
                fw.contract_id,
                fw.weighted_flag_score,
                fw.high_count,
                fw.medium_count,
                fw.low_count,
                fw.total_flags,
                rs.score          AS risk_score,
                rs.max_clause_severity
            FROM flag_weights fw
            LEFT JOIN LATERAL (
                SELECT score, max_clause_severity
                FROM {s}.risk_score
                WHERE contract_id = fw.contract_id AND clause_id IS NULL
                ORDER BY created_at DESC
                LIMIT 1
            ) rs ON true
        )
        SELECT
            COUNT(*)                         AS total_contracts,
            SUM(high_count)                  AS total_high_flags,
            SUM(medium_count)                AS total_medium_flags,
            SUM(low_count)                   AS total_low_flags,
            SUM(total_flags)                 AS total_flags,
            ROUND(AVG(weighted_flag_score)::numeric, 2) AS avg_weighted_flag_score,
            ROUND(AVG(risk_score)::numeric, 4)          AS avg_risk_score,
            COUNT(*) FILTER (WHERE max_clause_severity = 'high')   AS contracts_high_severity,
            COUNT(*) FILTER (WHERE max_clause_severity = 'medium') AS contracts_medium_severity,
            COUNT(*) FILTER (WHERE max_clause_severity = 'low')    AS contracts_low_severity
        FROM contract_risk
        """
    )

    op.drop_constraint("uq_risk_score_analysis_run", "risk_score", type_="unique")
    op.alter_column(
        "risk_score", "analysis_run_id", existing_type=sa.dialects.postgresql.UUID(), nullable=True
    )

    op.drop_constraint("fk_redline_flag", "redline", type_="foreignkey")
    op.drop_constraint("fk_flag_review_run", "flag", type_="foreignkey")
    op.drop_constraint("fk_flag_matched_rule", "flag", type_="foreignkey")

    op.drop_index("ix_flag_red_line_id", table_name="flag")
    op.drop_index("ix_flag_position_id", table_name="flag")
    op.drop_index("ix_flag_playbook_version_rule_key", table_name="flag")
    op.drop_index("ix_flag_rule_key", table_name="flag")
    op.drop_index("ix_flag_contract_zone", table_name="flag")
    op.drop_index("ix_flag_run_zone", table_name="flag")
    op.drop_index("uq_flag_run_clause_rule_redline", table_name="flag")

    op.alter_column(
        "flag", "analysis_run_id", existing_type=sa.dialects.postgresql.UUID(), nullable=True
    )
    op.drop_constraint("ck_flag_zone", "flag", type_="check")
    op.alter_column("flag", "zone", existing_type=sa.Text(), nullable=True)
