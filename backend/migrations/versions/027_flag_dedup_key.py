"""flag.dedup_key backfill and uq_flag_run_dedup_key (task 1.1; plan X0).

Replaces migration 021's ``uq_flag_run_clause_rule_redline``
(``021_analysis_run_constraints.py``), which 021 now creates as a plain,
non-unique index -- see that migration's own docstring for why: real
production data has many flags sharing ``(analysis_run_id, clause_key,
rule_key, red_line_id)`` that are genuinely different findings, not
duplicates, specifically every Layer 2 free-text finding (``flag_type IN
('high_risk','vague',...)`` with no attached playbook rule), which always
has ``rule_key IS NULL AND red_line_id IS NULL`` and an unbackfilled
``clause_key`` (always the placeholder ``'contract'``) -- nothing in that
tuple distinguishes two such findings on the same clause, let alone on the
same contract, from each other.

This migration's own first design (now corrected) deleted whichever rows
in each ``(analysis_run_id, dedup_key)`` group did not have the worst
zone, on the theory that Layer 1's old regex-duplicate bug was the only
thing that could produce a collision. Verified directly against real
production data before this correction: every single multi-row group
under that key (43 groups, 232 rows, across the one live database this
has ever been checked against) turned out to be *distinct* findings with
different ``detail->>'explanation'`` text, frequently on entirely
different clauses of the same contract (since ``clause_key`` collapses to
one placeholder for every legacy row) -- deleting them would have been a
silent, irreversible loss of real contract-review findings, not a
cleanup. The original design is kept here, commented out in history only
through version control, as a record of what NOT to do: never treat
"shares a dedup key" as "is the same finding" for a flag shape this
coarse a key cannot actually distinguish.

**Corrected design: never delete a flag row.** A collision under this
migration's key no longer implies duplication; it only implies two rows
cannot both sit under ``uq_flag_run_dedup_key``'s eventual value as the
exact string this migration backfills. So instead of ranking and deleting,
every row past the first (ordered by ``id``, arbitrary but deterministic)
in a colliding group gets its own ``id`` appended to its ``dedup_key``,
making it unique by construction with no change to the row itself, its
content, or anything that references it (no repoint needed, since nothing
is deleted). The first (kept-as-is) row in each group keeps the exact
formula below unmodified; this preserves the ONE real scenario this
column is still useful for, two literal duplicate occurrences of the
same red line/rule match on the same clause (Layer 1's old behaviour,
before ``layer1_structural.py`` started collapsing its own matches) --
those still share one ``dedup_key`` going forward from the surviving
row, while every additional row is preserved under a disambiguated key
rather than destroyed.

``dedup_key`` is ``flag_type|clause_key|rule_key|red_line_id`` with each
missing part replaced by a fixed placeholder (``'contract'``/``'-'``),
mirroring ``app/services/contract_analysis/flag_dedup.py::dedup_key``'s
historical formula for the first row in each group; a disambiguated row's
key additionally ends in ``|<its own id>``. Migrations must not import
application code, so this SQL re-implements the formula by hand; keep the
two in sync by hand if either changes. (``flag_dedup.dedup_key`` itself was
separately corrected, in the same investigation, to append a hash of the
explanation text for the no-rule/no-red-line case going forward -- so a
*future* analysis run never reproduces this collision in the first place;
see that module's own docstring. This migration's disambiguation-by-id is
only for historical rows already in that shape.)

Upgrade, in this order:
  1. Backfill ``dedup_key`` for every existing row (idempotent: only rows
     still NULL are touched).
  2. Disambiguate every row past the first in each ``(analysis_run_id,
     dedup_key)`` group by appending its own ``id`` to its ``dedup_key``.
     Idempotent: a key that already ends in its own id is unaffected by
     re-running this (the group it was in no longer collides).
  3. Drop ``uq_flag_run_clause_rule_redline``, set ``dedup_key`` NOT NULL,
     and add ``uq_flag_run_dedup_key (analysis_run_id, dedup_key)`` -- by
     construction, after step 2, no two rows in the same run can still
     share a ``dedup_key``.

``downgrade()`` drops the new constraint, relaxes ``dedup_key`` back to
nullable, and restores ``uq_flag_run_clause_rule_redline`` as the same
plain, non-unique index 021 now creates (NOT unique, matching 021's own
correction -- recreating it as unique here would silently reintroduce the
exact failure this migration exists to avoid). It does not strip a
disambiguated row's appended ``|<id>`` suffix; that is harmless cosmetic
drift in an internal bookkeeping column, not data loss, and the old index
never reads ``dedup_key`` at all.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "8c3e1c380f2c"
down_revision: str | None = "a7b8c9d0e1f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Same sentinel migration 021 used for its COALESCE-based index -- kept so
# downgrade() recreates byte-for-byte the same index 021 created.
_NULL_SENTINEL = "00000000-0000-0000-0000-000000000000"

# Mirrors flag_dedup.dedup_key exactly: flag_type|clause_key|rule_key|red_line_id,
# with 'contract'/'-' standing in for a NULL clause_key/rule_key/red_line_id.
_BACKFILL_DEDUP_KEY_SQL = """
UPDATE flag
SET dedup_key = flag_type || '|' ||
    COALESCE(clause_key::text, 'contract') || '|' ||
    COALESCE(rule_key, '-') || '|' ||
    COALESCE(red_line_id::text, '-')
WHERE dedup_key IS NULL
"""

# Disambiguates every row past the first (by id, arbitrary but
# deterministic) in each (analysis_run_id, dedup_key) group by appending
# its own id to its own dedup_key -- never deletes, never repoints
# anything, since no row this touches is removed. Idempotent: a row whose
# key already ends in its own id no longer collides with anything, so a
# second run leaves it alone (rn = 1 within its now-singleton group).
_DISAMBIGUATE_COLLIDING_KEYS_SQL = """
WITH ranked AS (
    SELECT id, ROW_NUMBER() OVER (
        PARTITION BY analysis_run_id, dedup_key ORDER BY id
    ) AS rn
    FROM flag
)
UPDATE flag
SET dedup_key = flag.dedup_key || '|' || flag.id::text
FROM ranked
WHERE ranked.id = flag.id AND ranked.rn > 1
"""


def upgrade() -> None:
    op.execute(_BACKFILL_DEDUP_KEY_SQL)
    op.execute(_DISAMBIGUATE_COLLIDING_KEYS_SQL)

    op.drop_index("uq_flag_run_clause_rule_redline", table_name="flag")
    op.alter_column("flag", "dedup_key", existing_type=sa.Text(), nullable=False)
    op.create_unique_constraint("uq_flag_run_dedup_key", "flag", ["analysis_run_id", "dedup_key"])


def downgrade() -> None:
    op.drop_constraint("uq_flag_run_dedup_key", "flag", type_="unique")
    op.alter_column("flag", "dedup_key", existing_type=sa.Text(), nullable=True)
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
