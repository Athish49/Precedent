"""redline provenance columns and corrected unique indexes (task 3.7; §B4, P1-C).

``redlining&suggestion_plan.md`` §B4 ("Data-model changes for S3"): ``redline``
carries no link back to the contract version, clause key or playbook version
it was generated against, and P1-C's original unique-index proposal (plan
§P1-C, corrected by Part B) is replaced here by the grain Part B settled on
(C5): one redline per clause (``(analysis_run_id, clause_id)``), and a
second grain for insertion redlines that have no ``clause_id``
(``(analysis_run_id, flag_id) WHERE clause_id IS NULL``).

Upgrade, in this order (the order matters):
  1. Add four new nullable columns: ``contract_version_id`` (FK
     ``contract_version.id``, ``SET NULL``), ``clause_key`` (plain UUID, no
     FK -- it denormalises ``flag.clause_key``, which is itself not a FK),
     ``target_clause_id`` (FK ``clause.id``, ``SET NULL`` -- N10's "which
     clause does this redline replace" link, independent of ``clause_id``
     which already serves that role for in-place redlines; kept separate
     per the plan so a future insertion redline can carry a target without
     overloading ``clause_id``), and ``playbook_version_id`` (FK
     ``playbook_version.id``, no explicit delete rule in the plan text, so
     left at the default (``NO ACTION``), matching this table's other
     optional lookup FKs such as ``position_id``/``objection_id``).
  2. Backfill ``contract_version_id`` from ``analysis_run.contract_version_id``
     via ``redline.analysis_run_id`` (the real current FK chain: ``redline``
     has no direct link to ``contract_version``, only to ``analysis_run``,
     which already carries ``contract_version_id`` since migration 020).
     Backfill ``clause_key`` from ``flag.clause_key`` via ``redline.flag_id``.
  3. Collapse duplicates that would violate the new unique indexes, one
     grain at a time (clause grain, then flag/insertion grain). For each
     ``(analysis_run_id, clause_id)`` group (clause grain) or
     ``(analysis_run_id, flag_id) WHERE clause_id IS NULL`` group (insertion
     grain): if more than one row in the group is "decided" (``status <>
     'proposed'`` -- the status values are fixed by
     ``ck_redline_status``: ``proposed``, ``accepted``, ``rejected``,
     ``auto_applied``, ``escalated``), the migration refuses to guess which
     decision to keep and raises instead of deleting anything. Otherwise it
     keeps the decided row if there is one, else the newest ``proposed``
     row, and deletes the rest (which are necessarily all ``proposed``,
     since at most one decided row survives the conflict check). Rows with
     ``analysis_run_id IS NULL`` are left untouched: a partial unique index
     treats NULL as distinct from NULL (unlike ``PARTITION BY``, which
     would wrongly group them), so they can never violate either index and
     are excluded from both ranking queries by an explicit
     ``analysis_run_id IS NOT NULL`` filter.
  4. Create ``uq_redline_run_clause`` on ``(analysis_run_id, clause_id)
     WHERE clause_id IS NOT NULL`` and ``uq_redline_run_flag_insertion`` on
     ``(analysis_run_id, flag_id) WHERE clause_id IS NULL``.
  5. *(Optional, per the task; applicable here because ``review_run_id``
     already exists on ``redline`` -- added nullable by migration 006 --
     with no FK, per the comment at ``app/db/models/redline.py`` before
     this migration.)* Null out any ``review_run_id`` with no matching
     ``review_run`` row, then add ``fk_redline_review_run ON DELETE SET
     NULL``.

This project never applies migrations to a shared database (working
agreement §0.5); the live DB is still at 019 per the plan's migration
table, far behind this chain. The migration is still written to behave
correctly if it is ever applied for real.

Irreversible for the collapsed rows and the nulled-out orphan
``review_run_id`` values, consistent with 027's and 029's precedent:
``downgrade()`` drops the new FK, both indexes and all four new columns,
but does not resurrect a deleted duplicate row or a nulled ``review_run_id``.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "2b4c6d8e0f1a"
down_revision: str | None = "1a2b3c4d5e6f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BACKFILL_CONTRACT_VERSION_SQL = """
UPDATE redline
SET contract_version_id = analysis_run.contract_version_id
FROM analysis_run
WHERE redline.analysis_run_id = analysis_run.id
    AND redline.contract_version_id IS NULL
    AND analysis_run.contract_version_id IS NOT NULL
"""

_BACKFILL_CLAUSE_KEY_SQL = """
UPDATE redline
SET clause_key = flag.clause_key
FROM flag
WHERE redline.flag_id = flag.id
    AND redline.clause_key IS NULL
    AND flag.clause_key IS NOT NULL
"""


# Collapses duplicates for one grain at a time. `partition_cols` must be a
# literal SQL fragment naming the PARTITION BY columns (e.g.
# "analysis_run_id, clause_id"); `extra_where` is a literal SQL fragment
# ANDed onto the base filter (clause_id IS NOT NULL / clause_id IS NULL),
# always alongside `analysis_run_id IS NOT NULL` so NULL-grouped rows,
# which a partial unique index never treats as colliding, are left alone.
def _collapse_duplicates_sql(*, grain: str, partition_cols: str, extra_where: str) -> str:
    return f"""
DO $$
DECLARE
    decided_conflict_count integer;
    deleted_count integer;
BEGIN
    SELECT count(*) INTO decided_conflict_count
    FROM (
        SELECT {partition_cols}
        FROM redline
        WHERE analysis_run_id IS NOT NULL AND {extra_where} AND status <> 'proposed'
        GROUP BY {partition_cols}
        HAVING count(*) > 1
    ) conflicts;

    IF decided_conflict_count > 0 THEN
        RAISE EXCEPTION
            'redline M4 ({grain} grain): % group(s) have more than one decided '
            '(non-proposed) redline row; refusing to delete a decision -- resolve '
            'manually before re-running this migration',
            decided_conflict_count;
    END IF;

    WITH ranked AS (
        SELECT id,
            ROW_NUMBER() OVER (
                PARTITION BY {partition_cols}
                ORDER BY (status <> 'proposed') DESC, created_at DESC, id DESC
            ) AS rn
        FROM redline
        WHERE analysis_run_id IS NOT NULL AND {extra_where}
    )
    DELETE FROM redline
    USING ranked
    WHERE redline.id = ranked.id AND ranked.rn > 1 AND redline.status = 'proposed';
    GET DIAGNOSTICS deleted_count = ROW_COUNT;

    RAISE NOTICE
        'redline M4 ({grain} grain): deleted % duplicate proposed row(s)',
        deleted_count;
END $$;
"""


_COLLAPSE_CLAUSE_GRAIN_SQL = _collapse_duplicates_sql(
    grain="clause",
    partition_cols="analysis_run_id, clause_id",
    extra_where="clause_id IS NOT NULL",
)

_COLLAPSE_FLAG_INSERTION_GRAIN_SQL = _collapse_duplicates_sql(
    grain="flag insertion",
    partition_cols="analysis_run_id, flag_id",
    extra_where="clause_id IS NULL",
)

_NULL_ORPHAN_REVIEW_RUN_SQL = """
UPDATE redline
SET review_run_id = NULL
WHERE review_run_id IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM review_run WHERE review_run.id = redline.review_run_id)
"""


def upgrade() -> None:
    op.add_column("redline", sa.Column("contract_version_id", UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        "fk_redline_contract_version",
        "redline",
        "contract_version",
        ["contract_version_id"],
        ["id"],
        ondelete="SET NULL",
    )

    op.add_column("redline", sa.Column("clause_key", UUID(as_uuid=True), nullable=True))

    op.add_column("redline", sa.Column("target_clause_id", UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        "fk_redline_target_clause",
        "redline",
        "clause",
        ["target_clause_id"],
        ["id"],
        ondelete="SET NULL",
    )

    op.add_column("redline", sa.Column("playbook_version_id", UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        "fk_redline_playbook_version",
        "redline",
        "playbook_version",
        ["playbook_version_id"],
        ["id"],
    )

    op.execute(_BACKFILL_CONTRACT_VERSION_SQL)
    op.execute(_BACKFILL_CLAUSE_KEY_SQL)

    op.execute(_COLLAPSE_CLAUSE_GRAIN_SQL)
    op.execute(_COLLAPSE_FLAG_INSERTION_GRAIN_SQL)

    op.create_index(
        "uq_redline_run_clause",
        "redline",
        ["analysis_run_id", "clause_id"],
        unique=True,
        postgresql_where=sa.text("clause_id IS NOT NULL"),
    )
    op.create_index(
        "uq_redline_run_flag_insertion",
        "redline",
        ["analysis_run_id", "flag_id"],
        unique=True,
        postgresql_where=sa.text("clause_id IS NULL"),
    )

    op.execute(_NULL_ORPHAN_REVIEW_RUN_SQL)
    op.create_foreign_key(
        "fk_redline_review_run",
        "redline",
        "review_run",
        ["review_run_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint("fk_redline_review_run", "redline", type_="foreignkey")

    op.drop_index("uq_redline_run_flag_insertion", table_name="redline")
    op.drop_index("uq_redline_run_clause", table_name="redline")

    op.drop_constraint("fk_redline_playbook_version", "redline", type_="foreignkey")
    op.drop_column("redline", "playbook_version_id")
    op.drop_constraint("fk_redline_target_clause", "redline", type_="foreignkey")
    op.drop_column("redline", "target_clause_id")
    op.drop_column("redline", "clause_key")
    op.drop_constraint("fk_redline_contract_version", "redline", type_="foreignkey")
    op.drop_column("redline", "contract_version_id")
