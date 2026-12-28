"""Add the ``modified`` decision_event outcome (P3 "'Modified' outcome",
owner-approved).

A reviewer who edits a redline's text before accepting it was previously
indistinguishable, in ``decision_event``, from one who accepted it
verbatim -- ``record_decision`` (``app/services/redline/operations.py``)
only ever wrote ``outcome='accepted'`` there, even though
``DecisionRequest.final_text`` was already accepted on the wire and
recorded on the event row (never actually applied to
``redline.replacement_text`` though -- that part is this task's own
service-layer fix, not a schema change).

``redline.status`` deliberately stays ``'accepted'`` for a modified
decision (``ck_redline_status`` is untouched here) so every existing
``status == 'accepted'`` consumer (``response_runner.py``,
``v_tabular_review``'s ``accepted_redlines`` count, the gate) keeps
working unchanged. Only ``decision_event.outcome`` gains the new value,
so the negotiation-memory views can tell "accepted, edited" apart from "a
clean reviewer accept" -- this migration widens ``ck_decision_event_outcome``
and recreates ``counterparty_pattern``/``reviewer_pattern`` (each needs a
DROP + CREATE: Postgres refuses ``CREATE OR REPLACE VIEW`` across a
``FILTER`` clause change, same reasoning as 032/036/037) so that:

* ``decided_count`` and ``last_closed_text`` now also count/consider a
  ``'modified'`` row -- it is a closed negotiation outcome with real final
  text, not a pending one.
* ``accept_rate``'s numerator is left exactly as it was
  (``outcome='accepted'`` only) -- a modified acceptance is deliberately
  NOT counted as a clean accept in "our team accepted N of M" (plan's own
  instruction: "count modified as decided but not as a clean accept").

Migration order (M12): follows migration 038 (``90867b0ab18f``), the
current head verified via ``alembic heads`` before writing this one. This
project never applies migrations to a shared database (working agreement
§0.5); written to behave correctly if it ever is -- the live DB remains at
migration 019.

Revision ID: a1c7e3f9b204
Revises: 90867b0ab18f
Create Date: 2026-12-24
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from app.core.config import get_settings

revision: str = "a1c7e3f9b204"
down_revision: str | None = "90867b0ab18f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SCHEMA = get_settings().db_schema

_DROP_COUNTERPARTY_VIEW_SQL = f"DROP VIEW IF EXISTS {_SCHEMA}.counterparty_pattern"
_DROP_REVIEWER_VIEW_SQL = f"DROP VIEW IF EXISTS {_SCHEMA}.reviewer_pattern"

# Both views, 037's definitions with 'modified' added to decided_count's
# and last_closed_text's FILTERs only -- accept_rate's numerator keeps
# counting 'accepted' alone.
_NEW_COUNTERPARTY_VIEW_SQL = f"""
CREATE VIEW {_SCHEMA}.counterparty_pattern AS
SELECT counterparty_id, clause_type,
       count(*) FILTER (
           WHERE outcome IN ('accepted','rejected','countered','modified')
       ) AS decided_count,
       count(*) FILTER (WHERE outcome='accepted')::float
           / NULLIF(
               count(*) FILTER (
                   WHERE outcome IN ('accepted','rejected','countered','modified')
               ), 0
           )
           AS accept_rate,
       (array_agg(final_text ORDER BY created_at DESC, id DESC)
           FILTER (
               WHERE outcome IN ('accepted','countered','modified') AND final_text IS NOT NULL
           ))[1]
           AS last_closed_text
FROM {_SCHEMA}.decision_event
WHERE actor = 'counterparty'
GROUP BY counterparty_id, clause_type
"""

_NEW_REVIEWER_VIEW_SQL = f"""
CREATE VIEW {_SCHEMA}.reviewer_pattern AS
SELECT counterparty_id, clause_type,
       count(*) FILTER (
           WHERE outcome IN ('accepted','rejected','countered','modified')
       ) AS decided_count,
       count(*) FILTER (WHERE outcome='accepted')::float
           / NULLIF(
               count(*) FILTER (
                   WHERE outcome IN ('accepted','rejected','countered','modified')
               ), 0
           )
           AS accept_rate,
       (array_agg(final_text ORDER BY created_at DESC, id DESC)
           FILTER (
               WHERE outcome IN ('accepted','countered','modified') AND final_text IS NOT NULL
           ))[1]
           AS last_closed_text
FROM {_SCHEMA}.decision_event
WHERE actor = 'reviewer'
GROUP BY counterparty_id, clause_type
"""

# 037's definitions verbatim, restored on downgrade.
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
WHERE actor = 'counterparty'
GROUP BY counterparty_id, clause_type
"""

_OLD_REVIEWER_VIEW_SQL = f"""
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


def upgrade() -> None:
    op.execute(_DROP_REVIEWER_VIEW_SQL)
    op.execute(_DROP_COUNTERPARTY_VIEW_SQL)
    op.drop_constraint("ck_decision_event_outcome", "decision_event", type_="check")
    op.create_check_constraint(
        "ck_decision_event_outcome",
        "decision_event",
        "outcome IN ('pending','accepted','rejected','countered','modified')",
    )
    op.execute(_NEW_COUNTERPARTY_VIEW_SQL)
    op.execute(_NEW_REVIEWER_VIEW_SQL)


def downgrade() -> None:
    op.execute(_DROP_REVIEWER_VIEW_SQL)
    op.execute(_DROP_COUNTERPARTY_VIEW_SQL)
    op.drop_constraint("ck_decision_event_outcome", "decision_event", type_="check")
    op.create_check_constraint(
        "ck_decision_event_outcome",
        "decision_event",
        "outcome IN ('pending','accepted','rejected','countered')",
    )
    op.execute(_OLD_COUNTERPARTY_VIEW_SQL)
    op.execute(_OLD_REVIEWER_VIEW_SQL)
