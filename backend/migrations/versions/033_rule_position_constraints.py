"""rule_position CHECKs and partial unique indexes (task 8.6; plan U7).

``rule_position`` has had no CHECK or unique constraints since migration
011 created it: ``zone`` and ``kind`` are plain ``Text`` columns, and
nothing stops two ``preferred`` rows (ambiguous "the" preferred language)
or two rows sharing a ``(rule_id, rung)`` ladder slot (ambiguous ordering
for ``operations.py``'s fallback walk) from existing for the same rule.

Adds:
  * ``ck_rule_position_kind`` — ``kind IN ('preferred', 'fallback',
    'acceptable_variant')``, the vocabulary ``RulePositionCreate``/
    ``RulePositionInput`` (``app/schemas/playbook.py``) already document
    and the seed playbook data (``seed/playbooks/data/halcyon/**/*.yaml``,
    checked against all 130 seeded rules before writing this migration)
    already uses exclusively.
  * ``ck_rule_position_zone`` — ``zone IN ('green', 'yellow', 'red')``,
    the same vocabulary ``flag.zone`` uses (migration 021's
    ``ck_flag_zone``), also already the only values present in seed data.
  * ``ux_rule_position_one_preferred_per_rule`` — partial unique on
    ``rule_id`` where ``kind = 'preferred'``: at most one preferred
    position per rule.
  * ``ux_rule_position_one_per_rung`` — partial unique on
    ``(rule_id, rung)`` where ``rung IS NOT NULL``: at most one row per
    ladder rung per rule (acceptable-variant rows, which carry no rung,
    are untouched).

Checked before writing this migration (working agreement §0.5 / task 8.6's
instruction): every seeded rule's ``positions`` list was parsed directly
from the YAML fixtures (not a live database) and has exactly one
``preferred`` kind, no ``kind``/``zone`` value outside the vocabularies
above, and no duplicate non-null ``rung`` within a rule. Neither unique
index needs a violator-collapsing backfill.

The write-time checks U7 also asks for (a ``yellow`` rung needs an
``approver_role_id``; a non-negotiable rule may carry no ``fallback``
positions) are judgment calls that depend on the *rule*'s ``negotiable``
flag, not a property of one row in isolation, so they are application-level
checks (``app/services/playbook/versions.py``, ``service.py``) rather than
a CHECK constraint here — a CHECK cannot see another table's column.

Revision ID: 451c14c1def9
Revises: 7d2f4a9c6e1b
Create Date: 2026-12-06
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "451c14c1def9"
down_revision: str | None = "7d2f4a9c6e1b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_check_constraint(
        "ck_rule_position_kind",
        "rule_position",
        "kind IN ('preferred', 'fallback', 'acceptable_variant')",
    )
    op.create_check_constraint(
        "ck_rule_position_zone",
        "rule_position",
        "zone IN ('green', 'yellow', 'red')",
    )
    op.create_index(
        "ux_rule_position_one_preferred_per_rule",
        "rule_position",
        ["rule_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'preferred'"),
    )
    op.create_index(
        "ux_rule_position_one_per_rung",
        "rule_position",
        ["rule_id", "rung"],
        unique=True,
        postgresql_where=sa.text("rung IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ux_rule_position_one_per_rung", table_name="rule_position")
    op.drop_index("ux_rule_position_one_preferred_per_rule", table_name="rule_position")
    op.drop_constraint("ck_rule_position_zone", "rule_position", type_="check")
    op.drop_constraint("ck_rule_position_kind", "rule_position", type_="check")
