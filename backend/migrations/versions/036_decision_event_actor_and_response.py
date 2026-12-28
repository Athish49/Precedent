"""decision_event.actor, response storage, and the reviewer-only
counterparty_pattern filter (task 9.3; N14 part 2, R2, N15 close half, D10,
P1-F step 1 of 2).

Four additive columns on ``decision_event``:

  * ``actor`` -- ``'reviewer'`` (default; every row written so far, per
    migration 032's own docstring) or ``'counterparty'``. Lets this task's
    new trigger (``app/services/redline/response_runner.py``) record a
    counterparty's response without it being mistaken for one of our own
    reviewer's accept/reject decisions.
  * ``response_detail`` -- JSONB, the fine-grained ``detail`` dict from
    task 9.2's ``response_detection.classify()`` (matched/total hunk
    counts, similarity scores, cross-references rewritten, etc).
  * ``redline_id`` / ``response_version_id`` -- which redline (from the
    parent version) and which new ``contract_version`` this counterparty
    event was detected against. Both NULL on every existing/reviewer row.
    Together they back a partial unique index
    (``uq_decision_event_redline_response_version``, ``WHERE redline_id IS
    NOT NULL``) so re-running the post-ingest hook on the same version pair
    is a no-op, not a duplicate event -- the idempotency guarantee task
    9.3's spec requires.

And the ``counterparty_pattern`` view is recreated (DROP + CREATE, matching
migration 032's own style -- the column set here is unchanged from 032, but
Postgres accepts ``CREATE OR REPLACE VIEW`` only when the output column
list doesn't change, so DROP + CREATE stays the safe, uniform choice) with
``WHERE actor = 'reviewer'`` added to its ``FROM decision_event`` clause.
Byte-for-byte identical to 032's SQL otherwise. This is a *reviewer-only*
filter, not the forbidden counterparty-only filter the plan warns about
elsewhere: it keeps counterparty outcomes (which this migration's new
``actor`` column makes possible to write, for the first time) from ever
leaking into "our team accepted N of M" while task 9.4 (the view split)
is blocked on the owner's confirmation. Today every row defaults to
``actor='reviewer'``, so this filter is a no-op in practice -- it only
starts doing real work once ``response_runner.py`` writes its first
``actor='counterparty'`` row.

Migration order (task 9.5 / M9 -> M10): this follows migration 035
(``70e211929313``), the current head verified via ``alembic heads`` before
writing this one. This project never applies migrations to a shared
database (working agreement §0.5); written to behave correctly if it ever
is.

Revision ID: 4f8a2d6c91be
Revises: 70e211929313
Create Date: 2026-12-06
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.core.config import get_settings

revision: str = "4f8a2d6c91be"
down_revision: str | None = "70e211929313"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SCHEMA = get_settings().db_schema

_DROP_VIEW_SQL = f"DROP VIEW IF EXISTS {_SCHEMA}.counterparty_pattern"

# Byte-for-byte migration 032's view, plus `WHERE actor = 'reviewer'`.
_NEW_VIEW_SQL = f"""
CREATE VIEW {_SCHEMA}.counterparty_pattern AS
SELECT counterparty_id, clause_type,
       count(*) FILTER (WHERE outcome IN ('accepted','rejected','countered')) AS decided_count,
       count(*) FILTER (WHERE outcome='accepted')::float
           / NULLIF(count(*) FILTER (WHERE outcome IN ('accepted','rejected','countered')), 0)
           AS accept_rate,
       (array_agg(final_text ORDER BY created_at DESC, id DESC)
           FILTER (WHERE outcome IN ('accepted','countered') AND final_text IS NOT NULL))[1]
           AS last_closed_text
FROM {_SCHEMA}.decision_event
WHERE actor = 'reviewer'
GROUP BY counterparty_id, clause_type
"""

# migration 032's view, restored verbatim on downgrade (before `actor` existed).
_OLD_VIEW_SQL = f"""
CREATE VIEW {_SCHEMA}.counterparty_pattern AS
SELECT counterparty_id, clause_type,
       count(*) FILTER (WHERE outcome IN ('accepted','rejected','countered')) AS decided_count,
       count(*) FILTER (WHERE outcome='accepted')::float
           / NULLIF(count(*) FILTER (WHERE outcome IN ('accepted','rejected','countered')), 0)
           AS accept_rate,
       (array_agg(final_text ORDER BY created_at DESC, id DESC)
           FILTER (WHERE outcome IN ('accepted','countered') AND final_text IS NOT NULL))[1]
           AS last_closed_text
FROM {_SCHEMA}.decision_event
GROUP BY counterparty_id, clause_type
"""


def upgrade() -> None:
    # View depends on the table; drop it before altering columns, recreate after.
    op.execute(_DROP_VIEW_SQL)

    op.add_column(
        "decision_event",
        sa.Column("actor", sa.Text(), nullable=False, server_default="reviewer"),
    )
    op.add_column(
        "decision_event",
        sa.Column("response_detail", postgresql.JSONB(), nullable=True),
    )
    op.add_column(
        "decision_event",
        sa.Column("redline_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "decision_event",
        sa.Column("response_version_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_check_constraint(
        "ck_decision_event_actor",
        "decision_event",
        "actor IN ('reviewer','counterparty')",
    )
    op.create_foreign_key(
        "fk_decision_event_redline",
        "decision_event",
        "redline",
        ["redline_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "fk_decision_event_response_version",
        "decision_event",
        "contract_version",
        ["response_version_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "uq_decision_event_redline_response_version",
        "decision_event",
        ["redline_id", "response_version_id"],
        unique=True,
        postgresql_where=sa.text("redline_id IS NOT NULL"),
    )

    op.execute(_NEW_VIEW_SQL)


def downgrade() -> None:
    op.execute(_DROP_VIEW_SQL)

    op.drop_index("uq_decision_event_redline_response_version", table_name="decision_event")
    op.drop_constraint("fk_decision_event_response_version", "decision_event", type_="foreignkey")
    op.drop_constraint("fk_decision_event_redline", "decision_event", type_="foreignkey")
    op.drop_constraint("ck_decision_event_actor", "decision_event", type_="check")
    op.drop_column("decision_event", "response_version_id")
    op.drop_column("decision_event", "redline_id")
    op.drop_column("decision_event", "response_detail")
    op.drop_column("decision_event", "actor")

    op.execute(_OLD_VIEW_SQL)
