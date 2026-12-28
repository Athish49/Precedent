"""clause match provenance columns and corrected clause_key index (task 7.8;
plan §R2 "hook and schema", X2).

Adds the three columns the stable-identity matcher (task 7.7's
``app/services/document_processing/clause_matching.py::match_clauses``) and
its ingest hook (task 7.8's ``run_ingest``) need to record on each
``clause`` row:

  * ``match_method text NOT NULL DEFAULT 'new'`` -- how this row's
    ``clause_key`` was decided. The CHECK constraint lists the matcher's
    *actual* method strings, not the plan's §R2 prose list: the matcher
    (already landed, task 7.7) writes ``"type_fuzzy"``/``"any_fuzzy"`` for
    the two level-1 fuzzy passes and a bare ``"fuzzy"``/``"local"`` for the
    two children passes, where the plan text names
    ``fuzzy_type``/``fuzzy_any``/``fuzzy_local`` and never mentions a plain
    ``fuzzy`` at all. Writing the CHECK to the plan's literal spelling
    would make every level-1 fuzzy match and every children's 85-threshold
    fuzzy match (a method the matcher emits for real, on real data) violate
    the constraint and fail every such ingest -- so this migration (and
    the matching list in ``app/db/models/clause.py``) uses the matcher's
    real strings instead: ``new``, ``hash``, ``norm_hash``, ``title``,
    ``type_fuzzy``, ``any_fuzzy``, ``fuzzy``, ``local``, ``orphan``.
  * ``match_score real NULL`` -- the matcher's score for that method (0.0
    for ``"new"``; NULL only for a row written without a ``matches`` map
    at all, e.g. an older caller/test double).
  * ``split_from_key uuid NULL`` -- set instead of a match when an
    unmatched new clause looks like a fragment split out of a longer
    previous clause (the matcher's split-annotation pass). A plain UUID,
    not a FK: the previous clause's row no longer exists once
    ``replace_clauses`` deletes this version's old rows.

Also replaces the non-unique ``ix_clause_contract_clause_key`` index (on
``contract_id, clause_key``; added by migration 016) with a UNIQUE index on
``(contract_version_id, clause_key)``: a ``clause_key`` is only meant to be
unique *within one version* -- two versions of the same contract legitimately
carry the same key for what is logically the same clause (that is the whole
point of the matcher) -- so the old grain (unique per contract) was wrong
even before it was non-unique.

This project never applies migrations to a shared database (working
agreement §0.5); the real current head this migration builds on is
``2b4c6d8e0f1a`` (migration 030, verified via ``alembic heads`` before
writing this one). Written to behave correctly if it is ever applied for
real.

Irreversible in the sense that ``downgrade()`` drops the three new columns
and the unique index outright (no data to resurrect -- they are new
columns, not edits to existing ones) and recreates the old non-unique
index, consistent with this migration chain's precedent (e.g. 027, 029, 030).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "3f5a7c9e1b2d"
down_revision: str | None = "2b4c6d8e0f1a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Mirrors `app/db/models/clause.py::_MATCH_METHODS` exactly -- see that
# module's comment and this migration's own docstring above for why these
# are the matcher's real method strings, not the plan's prose spelling.
_MATCH_METHODS = (
    "new",
    "hash",
    "norm_hash",
    "title",
    "type_fuzzy",
    "any_fuzzy",
    "fuzzy",
    "local",
    "orphan",
)

_MATCH_METHOD_CHECK_SQL = "match_method IN (" + ", ".join(f"'{m}'" for m in _MATCH_METHODS) + ")"


def upgrade() -> None:
    op.add_column(
        "clause",
        sa.Column("match_method", sa.Text(), nullable=False, server_default="new"),
    )
    op.add_column("clause", sa.Column("match_score", sa.Float(), nullable=True))
    op.add_column("clause", sa.Column("split_from_key", UUID(as_uuid=True), nullable=True))
    op.create_check_constraint("ck_clause_match_method", "clause", _MATCH_METHOD_CHECK_SQL)

    op.drop_index("ix_clause_contract_clause_key", table_name="clause")
    op.create_index(
        "uq_clause_version_clause_key",
        "clause",
        ["contract_version_id", "clause_key"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_clause_version_clause_key", table_name="clause")
    op.create_index("ix_clause_contract_clause_key", "clause", ["contract_id", "clause_key"])

    op.drop_constraint("ck_clause_match_method", "clause", type_="check")
    op.drop_column("clause", "split_from_key")
    op.drop_column("clause", "match_score")
    op.drop_column("clause", "match_method")
