"""Fix counterparty_pattern view denominator and last_closed_text (task 4.1;
plan P1-F step 1, "Negotiation-memory statistics are skewed").

The view created by migration 004 (``d4e5f6a7b8c9``) divided
``accept_rate = count(*) FILTER (WHERE outcome='accepted') / count(*)``, so
every ``pending`` event (``persist.py`` writes one per generation, and every
regeneration adds another) drags the rate toward zero even when every
*decided* event was accepted. ``last_closed_text`` took the most recent
event with ``final_text`` at all, including pending/rejected ones, and ties
on ``created_at`` (same-transaction writes) were non-deterministic.

This migration replaces the view (``DROP`` + ``CREATE``, since the column
set changes — ``decided_count`` is new) with:

  * ``decided_count`` — ``count(*) FILTER (WHERE outcome IN ('accepted',
    'rejected','countered'))``. Exposed so callers (``build_nms_context``,
    task 4.1) can gate on a minimum sample size instead of trusting a rate
    computed from one or two events.
  * ``accept_rate`` — ``accepted / NULLIF(decided_count, 0)``, i.e. accepted
    divided by *decided* events only. ``pending`` events no longer suppress
    the rate.
  * ``last_closed_text`` — the most recent ``final_text`` among
    ``accepted``/``countered`` events only (never ``rejected`` — a rejected
    clause's text was never adopted, so it should not surface as "what we
    last agreed to"), ordered ``created_at DESC, id DESC`` so a tie on
    ``created_at`` breaks deterministically instead of depending on
    PostgreSQL's unspecified tie order.

The ``(counterparty_id, clause_type)`` grain is unchanged — both the S3
prompt (``stance.build_nms_context``) and the frontend key off it.

This is step 1 of 2 (plan P1-F "Semantics"): the numbers here are *our
reviewer's* accept/reject decisions, not the counterparty's. Splitting the
view by `actor='counterparty'` is task 9.4, blocked on `decision_event.actor`
existing (added after task N14 makes counterparty-response detection real).
Do not anticipate that column here — it does not exist yet.

This project never applies migrations to a shared database (working
agreement §0.5); the real current head this migration builds on is
``3f5a7c9e1b2d`` (migration 031), verified via ``alembic heads`` before
writing this one. Written to behave correctly if it is ever applied for
real.

Revision ID: 7d2f4a9c6e1b
Revises: 3f5a7c9e1b2d
Create Date: 2026-12-06
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from app.core.config import get_settings

revision: str = "7d2f4a9c6e1b"
down_revision: str | None = "3f5a7c9e1b2d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Hand-written SQL names the project schema explicitly (taken from settings)
# instead of relying on the migration's search path — same convention as
# migration 004, which this one supersedes.
_SCHEMA = get_settings().db_schema

_DROP_VIEW_SQL = f"DROP VIEW IF EXISTS {_SCHEMA}.counterparty_pattern"

# Fixed (task 4.1 / plan P1-F step 1): decided_count added, accept_rate's
# denominator restricted to decided events, last_closed_text restricted to
# accepted/countered events with a deterministic (created_at DESC, id DESC)
# ordering.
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
GROUP BY counterparty_id, clause_type
"""

# Original (migration 004) view SQL — restored verbatim on downgrade.
_OLD_VIEW_SQL = f"""
CREATE VIEW {_SCHEMA}.counterparty_pattern AS
SELECT counterparty_id, clause_type,
       count(*) FILTER (WHERE outcome='accepted')::float / NULLIF(count(*),0) AS accept_rate,
       (array_agg(final_text ORDER BY created_at DESC)
           FILTER (WHERE final_text IS NOT NULL))[1] AS last_closed_text
FROM {_SCHEMA}.decision_event
GROUP BY counterparty_id, clause_type
"""


def upgrade() -> None:
    op.execute(_DROP_VIEW_SQL)
    op.execute(_NEW_VIEW_SQL)


def downgrade() -> None:
    op.execute(_DROP_VIEW_SQL)
    op.execute(_OLD_VIEW_SQL)
