"""rule_position.parameter_values (task 8.7; plan U9).

Adds a nullable ``parameter_values`` JSONB column to ``rule_position``:
``{param_key: value}`` for the single parameter value a rung's ``language``
is read to grant, e.g. ``{"cure_period_days": 30}``.

Populated at seed time (``seed/playbooks/data/halcyon/**/*.yaml``, via
``seed/playbooks/load.py`` -> ``app/db/repositories/playbook_repo.create_rule_position``)
only for a rule with **exactly one** ``RuleParameter``, and only for a
position whose ``language`` ``parse_parameter_value`` (task 1.3,
``app/services/contract_analysis/parameter_values.py``) reads to exactly
one unambiguous value (no range/candidates, not flagged ``ambiguous``),
*and* whose resulting zone -- computed with
``app/services/contract_analysis.evaluator.zone_for_parameter`` against
that same parameter's ``direction``/``green_limit``/``yellow_limit`` --
matches the position's own declared ``zone`` exactly. Every other case is
left ``NULL`` rather than guessed (working agreement: a playbook gate is a
compliance control, so an unverifiable value must not be silently filled
in). Checked directly against the live seed fixtures (not a database)
before writing this migration:

  * 416 of 521 seeded positions are left ``NULL``: 128 because their rule
    has 0 or 2 parameters (not exactly 1); the rest because
    ``parse_parameter_value`` returned ``None`` for that rung's language
    (e.g. a jurisdiction/venue/method clause with no number to parse, or a
    parameter type the parser fails safe on), returned a range/ambiguous
    value, or the parsed value's computed zone did not match the rung's
    own declared zone (e.g. ``assignment.change_of_control``'s
    acceptable-variant row parses to 50 days, which is ``yellow`` under
    that rule's limits even though the row is declared ``green`` --
    exactly the kind of mismatch this column must not paper over).
  * 105 positions get a populated value, e.g.
    ``termination.for_cause_cure_period`` preferred -> ``{"cure_period_days": 30}``.

This is a plain additive column; no backfill/collapse is needed and the
downgrade simply drops it.

Revision ID: 09d1f727ee46
Revises: 451c14c1def9
Create Date: 2026-12-06
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "09d1f727ee46"
down_revision: str | None = "451c14c1def9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "rule_position",
        sa.Column("parameter_values", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("rule_position", "parameter_values")
