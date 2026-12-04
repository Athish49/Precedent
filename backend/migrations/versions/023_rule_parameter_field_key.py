"""rule_parameter gains field_key (S2 task 5.2 / Playbook cross-stream item
X4's parameter-binding gap).

Unblocks S2's "field-first parameter evaluation": a playbook parameter can
now name the Document Processing `contract_field.field_key` it corresponds
to, so a high-confidence extracted field value can be used directly instead
of asking the model to re-extract something already on file.

No foreign key: `field_key` is a loosely-coupled string identifier into a
Document-Processing-owned namespace that has no formal registry table to
reference, and the two streams publish on independent schedules -- a hard
FK would make a Playbook-side rename fail if Document Processing hasn't
caught up yet, for no real integrity benefit (an unmatched key is already
handled as "no field available, ask the model" at evaluation time, not as
a constraint violation).
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "w3x4y5z6a7b8"
down_revision: str | None = "v2w3x4y5z6a7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("rule_parameter", sa.Column("field_key", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("rule_parameter", "field_key")
