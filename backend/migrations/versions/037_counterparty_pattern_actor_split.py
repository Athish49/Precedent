"""Split ``counterparty_pattern`` by actor; add ``reviewer_pattern`` (task
9.4; plan P1-F step 2, N14 negotiation memory, R2 memory side, D3).

Owner confirmation gate (plan §9.4): this task is built and verified
offline only, exactly like every other migration this session (working
agreement §0.5 -- never applied to a real database, verified solely via
``alembic upgrade head --sql``). The literal "memory goes empty" risk the
plan warns about is a DEPLOYMENT-SEQUENCING concern, not a build-time one:
it only materialises if this migration is ever applied to a live database
before task 9.3's trigger (``response_runner.py``) has actually written at
least one real ``actor='counterparty'`` row there. Building it now in the
working tree carries none of that risk -- nothing here has been applied to
any shared database, and this migration is written to behave correctly
whenever it eventually is. See this task's final report for the full
caveat restated for the owner.

Migration 036 (task 9.3, revision ``4f8a2d6c91be``) left
``counterparty_pattern`` filtered to ``WHERE actor = 'reviewer'`` --
deliberately temporary (its own docstring: "task 9.4 (blocked) is expected
to add a second, counterparty-only view"). This migration finishes that
split:

  * ``counterparty_pattern`` now filters ``WHERE actor = 'counterparty'``
    -- the view's name finally means what it always implied: counterparty
    response history, not our own reviewer's accept/reject log. Column
    set and formulas (``decided_count``, ``accept_rate``, ``last_closed_text``
    with its ``created_at DESC, id DESC`` tie-break) are byte-for-byte
    unchanged from 032/036 -- only the actor predicate flips.
  * ``reviewer_pattern`` is new and carries what 036's filter used to
    provide under the ``counterparty_pattern`` name: the 4.1 numbers
    (``WHERE actor = 'reviewer'``), now under their own name so a caller
    can query both sides of a negotiation without the name implying the
    wrong population. Named ``reviewer_pattern`` (not e.g.
    ``our_pattern`` or ``accept_pattern``) to mirror the ``actor`` column's
    own vocabulary (``'reviewer'``/``'counterparty'``) directly -- the same
    naming convention ``counterparty_pattern`` itself already set.

Both views share the same ``(counterparty_id, clause_type)`` grain as
032/036; neither view's column list changes, so each needs its own DROP +
CREATE (Postgres refuses ``CREATE OR REPLACE VIEW`` across a column-list
change, and ``reviewer_pattern`` does not exist yet at all).

Migration order (task 9.4 / M11): this follows migration 036
(``4f8a2d6c91be``), the current head verified via ``alembic heads`` before
writing this one. This project never applies migrations to a shared
database (working agreement §0.5); written to behave correctly if it ever
is.

Revision ID: 523dd2caf6ae
Revises: 4f8a2d6c91be
Create Date: 2026-12-07
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from app.core.config import get_settings

revision: str = "523dd2caf6ae"
down_revision: str | None = "4f8a2d6c91be"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SCHEMA = get_settings().db_schema

_DROP_COUNTERPARTY_VIEW_SQL = f"DROP VIEW IF EXISTS {_SCHEMA}.counterparty_pattern"
_DROP_REVIEWER_VIEW_SQL = f"DROP VIEW IF EXISTS {_SCHEMA}.reviewer_pattern"

# counterparty_pattern, finally filtered to the counterparty's own
# responses. Same shape as 032/036's view, actor predicate flipped.
_NEW_COUNTERPARTY_VIEW_SQL = f"""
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
WHERE actor = 'counterparty'
GROUP BY counterparty_id, clause_type
"""

# reviewer_pattern -- byte-for-byte 036's (reviewer-only) counterparty_pattern
# view, carried over under its own name.
_NEW_REVIEWER_VIEW_SQL = f"""
CREATE VIEW {_SCHEMA}.reviewer_pattern AS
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

# migration 036's view, restored verbatim on downgrade (counterparty_pattern
# reviewer-only, pre-split; reviewer_pattern did not exist).
_OLD_COUNTERPARTY_VIEW_SQL = f"""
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


def upgrade() -> None:
    # Views depend on the table only, not on each other, but
    # counterparty_pattern's column set is unchanged while its predicate
    # changes, so it still needs DROP + CREATE (CREATE OR REPLACE VIEW
    # cannot change a view's WHERE clause safely across column-identical
    # definitions in every Postgres version this project targets -- same
    # reasoning as 032/036, kept uniform here).
    op.execute(_DROP_COUNTERPARTY_VIEW_SQL)
    op.execute(_NEW_COUNTERPARTY_VIEW_SQL)
    op.execute(_NEW_REVIEWER_VIEW_SQL)


def downgrade() -> None:
    op.execute(_DROP_REVIEWER_VIEW_SQL)
    op.execute(_DROP_COUNTERPARTY_VIEW_SQL)
    op.execute(_OLD_COUNTERPARTY_VIEW_SQL)
