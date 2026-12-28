"""clause.defined_terms (task 7.10; plan §U3, optional).

Adds a nullable ``defined_terms`` JSONB column to ``clause``:
``{term: [span_start, span_end]}``, the ingest-time cache of
``app.services.redline.glossary.defined_terms(clause.text)``, computed
once by ``pipeline.build_result`` and written by
``clause_repo.replace_clauses`` (analogous to ``text_sha256`` on the same
table, added by migration 016).

Design decision (the implementation doc explicitly defers "a new storage
location" to "the DP owner", delegated to this task): a single nullable
JSONB column on ``clause`` itself, following the same pattern as task
8.7's ``rule_position.parameter_values`` (migration 034) and the
``text_sha256``/match-identity columns already on this table -- all
per-row derived data computed once and cached alongside the row it
describes, rather than a new table. No existing column on ``clause`` is a
plausible fit to nest this into (``issue_keys`` is a different,
unrelated, already-repurposed JSONB column -- see its docstring in
``app/db/models/clause.py``), so a new column is the simplest option
consistent with session convention, not a default reached by not looking.

This is a plain additive column, exactly like migration 034: no backfill
(existing rows simply read NULL, meaning "not computed", distinct from
``{}`` meaning "computed, no terms found" -- see ``clause_repo
.replace_clauses``), no new index, downgrade just drops it. N2's live,
on-the-fly glossary lookup (plan §8 "Validators") is unchanged by this
migration and does not read this column.

Migration order (plan's M5 label for clause-schema migrations; task
7.10's own doc section calls for "a new migration", not a specific M-id):
this was first written
against migration 036 (``4f8a2d6c91be``), the head verified via
``alembic heads`` right before writing it. Re-checking
``migrations/versions/`` just before finalizing turned up a second,
concurrently-added file -- ``037_counterparty_pattern_actor_split.py``
(task 9.4, revision ``523dd2caf6ae``, also ``down_revision=
4f8a2d6c91be``) -- which had forked the head to two. Re-pointed this
migration's own ``down_revision`` at that file's revision id
(``523dd2caf6ae``) instead, renaming this file from ``037_...`` to
``038_...`` to keep the directory's numbering in revision order, so the
chain is 036 -> 037 (task 9.4) -> 038 (this task) with a single head
again, rather than leaving a fork for a human to resolve. This project
never applies migrations to a shared database (working agreement §0.5);
written to behave correctly if it ever is.

Revision ID: 90867b0ab18f
Revises: 523dd2caf6ae
Create Date: 2026-12-07
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "90867b0ab18f"
down_revision: str | None = "523dd2caf6ae"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "clause",
        sa.Column("defined_terms", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("clause", "defined_terms")
