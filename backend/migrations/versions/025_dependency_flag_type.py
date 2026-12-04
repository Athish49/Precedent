"""ck_flag_flag_type widens to include 'dependency' (S2 task 6.3 / N9).

The dependency post-pass (``app/services/contract_analysis/dependencies.py``)
raises a new ``flag_type="dependency"`` row for a violated "requires" or a
triggered "conflicts_with" relation -- ``'dependency'`` was not in the
check constraint's allowed value list, so persisting one would fail.
Purely additive: every previously-allowed value stays allowed.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "y5z6a7b8c9d0"
down_revision: str | None = "x4y5z6a7b8c9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_VALUES = (
    "'missing','prohibited','non_standard','high_risk','vague','inconsistent','deviation',"
    "'not_assessed','unverified_missing'"
)
_NEW_VALUES = f"{_OLD_VALUES},'dependency'"


def upgrade() -> None:
    op.drop_constraint("ck_flag_flag_type", "flag", type_="check")
    op.create_check_constraint("ck_flag_flag_type", "flag", f"flag_type IN ({_NEW_VALUES})")


def downgrade() -> None:
    op.drop_constraint("ck_flag_flag_type", "flag", type_="check")
    op.create_check_constraint("ck_flag_flag_type", "flag", f"flag_type IN ({_OLD_VALUES})")
