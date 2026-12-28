"""playbook_exception approval-workflow columns and dedup key (task 8.2; R3).

``redlining&suggestion_plan.md`` §R3 ("X3 — No way to approve or reject an
approval request"): ``playbook_exception`` carries no ``clause_key``/``rung``
denormalisation, no dedup key to stop the same deviation producing a second
open row, no decision-note/decided-by/decided-role audit trail, and no way
to "suspend" rather than withdraw an approval on a green residual risk
(D8 -- the ``suspended_at``/``suspended_reason`` columns here are consumed by
a later task, 6.3; this migration only adds the columns). Task 3.13 defines
the dedup-key formula in Python
(``app/services/approvals/resolver.py::dedup_key``); this migration
reproduces it exactly in SQL to backfill existing rows, and a test in
``tests/unit/test_exception_migration.py`` asserts the two agree on
identical fixtures.

Upgrade, in this order (the order matters):
  1. Add every new column, all nullable at first: ``clause_key``, ``rung``,
     ``dedup_key``, ``floor_role_key``, ``decided_role_key``,
     ``decision_note``, ``decided_by``, ``decided_at``, ``suspended_at``,
     ``suspended_reason``.
  2. Backfill ``clause_key`` from the linked ``flag.clause_key`` (via
     ``flag_id``) and ``rung`` from the linked ``rule_position.rung`` (via
     ``position_id``), **before** anything downstream reads them. A row with
     no ``flag_id`` -- today's accept-created rows never set it
     (``operations.py``'s ``_create_exception_for_acceptance``), and a
     forced reprocess nulls it via the ``flag_id`` FK's ``ON DELETE SET
     NULL`` -- keeps ``clause_key`` NULL.
  3. Backfill ``dedup_key`` with the exact formula ``resolver.dedup_key``
     computes in Python, read back through a correlated subquery against
     ``flag`` for the red-line id (``playbook_exception`` itself has no
     ``red_line_id`` column):

         COALESCE(rule_key, 'rl:'||flag.red_line_id, 'flag:'||flag_id, 'exc:'||id)
         || '|' ||
         COALESCE(clause_key::text, CASE WHEN flag_id IS NULL THEN 'exc:'||id ELSE 'contract' END)

     Every row gets a non-NULL key (the final ``exc:'||id`` fallback on both
     sides is unique per row), so the column is then set NOT NULL.
  4. Collapse duplicate *open* rows (``status`` in ``requested``,
     ``unassigned``, ``approved``) sharing a ``(contract_id, dedup_key)``:
     keep the newest, mark the rest ``withdrawn``. Because step 2 ran first,
     two flags on the same rule but different clauses now get different
     keys (their ``clause_key`` differs) and are not wrongly collapsed
     together, and a flagless (``flag_id IS NULL``) row's key always ends in
     its own ``exc:<id>``, so it is never collapsed with any other row.
     Logs both counts via ``RAISE NOTICE`` for the owner to see when this is
     actually applied.
  5. Backfill ``decided_by``/``decided_at`` from ``approved_by``/
     ``approved_at``; map any status value outside the new fixed set to
     ``withdrawn`` (logged) before adding
     ``ck_playbook_exception_status``; add the partial unique index
     ``uq_playbook_exception_contract_dedup_open`` on
     ``(contract_id, dedup_key) WHERE status IN ('requested', 'unassigned',
     'approved')``; convert ``required_info`` to a JSON list (every writer
     today either supplies a list -- the escalation matrix's seeded
     ``required_info:`` is a YAML list of strings, per
     ``seed/playbooks/data/halcyon/authority.yaml`` -- or the empty object
     ``{}`` from an override path that supplies none; only the latter shape
     needs converting).

This project never applies migrations to a shared database (see this
project's working agreement), so none of the above has run against real
data; the migration is still written to behave correctly if it ever does.

Irreversible for the collapsed/mapped rows, consistent with migration
027's precedent: ``downgrade()`` drops the new index, constraint and
columns, but does not resurrect a row this migration's step 4 or 5 changed.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision: str = "1a2b3c4d5e6f"
down_revision: str | None = "63eacacab202"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STATUS_VALUES = ("requested", "unassigned", "approved", "rejected", "expired", "withdrawn")
_OPEN_STATUS_VALUES = ("requested", "unassigned", "approved")

_BACKFILL_CLAUSE_KEY_SQL = """
UPDATE playbook_exception
SET clause_key = flag.clause_key
FROM flag
WHERE playbook_exception.flag_id = flag.id
    AND playbook_exception.clause_key IS NULL
"""

_BACKFILL_RUNG_SQL = """
UPDATE playbook_exception
SET rung = rule_position.rung
FROM rule_position
WHERE playbook_exception.position_id = rule_position.id
    AND playbook_exception.rung IS NULL
"""

# Mirrors app/services/approvals/resolver.py::dedup_key exactly. That module
# has no red_line_id column of its own -- the red line comes from the
# linked flag, read back here with a correlated subquery rather than a join
# so a flagless row (no match) still falls through the COALESCE correctly
# instead of risking a cross join against unrelated flag rows.
_BACKFILL_DEDUP_KEY_SQL = """
UPDATE playbook_exception
SET dedup_key = COALESCE(
        rule_key,
        'rl:' || (SELECT red_line_id::text FROM flag WHERE flag.id = playbook_exception.flag_id),
        'flag:' || flag_id::text,
        'exc:' || id::text
    ) || '|' || COALESCE(
        clause_key::text,
        CASE WHEN flag_id IS NULL THEN 'exc:' || id::text ELSE 'contract' END
    )
WHERE dedup_key IS NULL
"""

_COLLAPSE_AND_LOG_SQL = """
DO $$
DECLARE
    collapsed_count integer;
    unlinked_count integer;
BEGIN
    WITH ranked AS (
        SELECT id,
            ROW_NUMBER() OVER (
                PARTITION BY contract_id, dedup_key
                ORDER BY created_at DESC, id DESC
            ) AS rn
        FROM playbook_exception
        WHERE status IN ('requested', 'unassigned', 'approved')
    )
    UPDATE playbook_exception
    SET status = 'withdrawn'
    FROM ranked
    WHERE playbook_exception.id = ranked.id AND ranked.rn > 1;
    GET DIAGNOSTICS collapsed_count = ROW_COUNT;

    SELECT count(*) INTO unlinked_count FROM playbook_exception WHERE flag_id IS NULL;

    RAISE NOTICE
        'playbook_exception M3 backfill: collapsed % duplicate open row(s); '
        '% row(s) have no flag_id and carry a unique exc:<id> dedup key (never collapsed)',
        collapsed_count, unlinked_count;
END $$;
"""

_MAP_STRAY_STATUS_SQL = """
DO $$
DECLARE
    bad_count integer;
BEGIN
    SELECT count(*) INTO bad_count FROM playbook_exception
    WHERE status NOT IN
        ('requested', 'unassigned', 'approved', 'rejected', 'expired', 'withdrawn');
    IF bad_count > 0 THEN
        RAISE NOTICE
            'playbook_exception M3: % row(s) had a status outside the fixed set, '
            'mapped to withdrawn',
            bad_count;
        UPDATE playbook_exception
        SET status = 'withdrawn'
        WHERE status NOT IN
            ('requested', 'unassigned', 'approved', 'rejected', 'expired', 'withdrawn');
    END IF;
END $$;
"""

_BACKFILL_DECIDED_SQL = """
UPDATE playbook_exception
SET decided_by = approved_by, decided_at = approved_at
"""

_REQUIRED_INFO_TO_LIST_SQL = """
UPDATE playbook_exception
SET required_info = '[]'::jsonb
WHERE jsonb_typeof(required_info) IS DISTINCT FROM 'array'
"""


def upgrade() -> None:
    op.add_column("playbook_exception", sa.Column("clause_key", UUID(as_uuid=True), nullable=True))
    op.add_column("playbook_exception", sa.Column("rung", sa.Integer(), nullable=True))
    op.add_column("playbook_exception", sa.Column("dedup_key", sa.Text(), nullable=True))
    op.add_column("playbook_exception", sa.Column("floor_role_key", sa.Text(), nullable=True))
    op.add_column("playbook_exception", sa.Column("decided_role_key", sa.Text(), nullable=True))
    op.add_column("playbook_exception", sa.Column("decision_note", sa.Text(), nullable=True))
    op.add_column("playbook_exception", sa.Column("decided_by", sa.Text(), nullable=True))
    op.add_column(
        "playbook_exception", sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "playbook_exception", sa.Column("suspended_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("playbook_exception", sa.Column("suspended_reason", sa.Text(), nullable=True))

    op.execute(_BACKFILL_CLAUSE_KEY_SQL)
    op.execute(_BACKFILL_RUNG_SQL)

    op.execute(_BACKFILL_DEDUP_KEY_SQL)
    op.alter_column("playbook_exception", "dedup_key", existing_type=sa.Text(), nullable=False)

    op.execute(_COLLAPSE_AND_LOG_SQL)

    op.execute(_BACKFILL_DECIDED_SQL)
    op.execute(_MAP_STRAY_STATUS_SQL)
    op.create_check_constraint(
        "ck_playbook_exception_status",
        "playbook_exception",
        sa.text(
            "status IN ('requested', 'unassigned', 'approved', 'rejected', 'expired', 'withdrawn')"
        ),
    )
    op.create_index(
        "uq_playbook_exception_contract_dedup_open",
        "playbook_exception",
        ["contract_id", "dedup_key"],
        unique=True,
        postgresql_where=sa.text("status IN ('requested', 'unassigned', 'approved')"),
    )

    op.execute(_REQUIRED_INFO_TO_LIST_SQL)
    op.alter_column(
        "playbook_exception",
        "required_info",
        existing_type=JSONB(),
        server_default=sa.text("'[]'::jsonb"),
    )


def downgrade() -> None:
    op.alter_column(
        "playbook_exception",
        "required_info",
        existing_type=JSONB(),
        server_default=sa.text("'{}'::jsonb"),
    )

    op.drop_index("uq_playbook_exception_contract_dedup_open", table_name="playbook_exception")
    op.drop_constraint("ck_playbook_exception_status", "playbook_exception", type_="check")

    op.drop_column("playbook_exception", "suspended_reason")
    op.drop_column("playbook_exception", "suspended_at")
    op.drop_column("playbook_exception", "decided_at")
    op.drop_column("playbook_exception", "decided_by")
    op.drop_column("playbook_exception", "decision_note")
    op.drop_column("playbook_exception", "decided_role_key")
    op.drop_column("playbook_exception", "floor_role_key")
    op.drop_column("playbook_exception", "dedup_key")
    op.drop_column("playbook_exception", "rung")
    op.drop_column("playbook_exception", "clause_key")
