"""analysis_run gains detail (pending_fixes.md #3).

A run-reuse (cache-hit) `analyze()` call used to return a materially less
complete `AnalysisResult` than the fresh run it was standing in for --
`assessments`/`needs_review`/`needs_review_reasons` were silently empty,
since nothing on `analysis_run` recorded them. `detail` is a nullable
JSONB scratch column for exactly that: everything a fresh run computed
that isn't a `Flag`/`RiskScore` row of its own, stored once at completion
time (`{"assessments": [...], "needs_review_reasons": [...]}`) and read
back verbatim on a later cache hit, so the two paths return identical
results instead of two different derivations of the same thing.

Nullable, no backfill: every run created before this migration (including
migration 020's synthetic backfilled rows) simply has `detail=None`, which
`service.py`'s cache-hit branch already treats as "no assessments/reasons
recorded" -- the same empty result it returned before this fix, not a
new failure mode.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a7b8c9d0e1f2"
down_revision: str | None = "y5z6a7b8c9d0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("analysis_run", sa.Column("detail", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("analysis_run", "detail")
