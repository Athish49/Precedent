"""``org_profile`` table (task 1.2; plan R4 fix item 1 / U8).

Own-org identity has only ever lived in the ``OWN_ORG_NAMES`` env var
(``core/config.py:137``), read at ingest time (``ingest.py:267``).
``party.normalized_name`` is globally unique (``db/models/contract.py``), so
an alias such as "Halcyon" cannot be stored as its own ``party`` row without
colliding with the real counterparty names it is meant to match against.
This migration adds a dedicated single-row settings table instead:
``org_profile``, holding the org's legal name(s) and separate aliases as
Postgres text arrays, with a CHECK constraint pinning the single row's id to
``1`` (``ck_org_profile_single_row``) so the table can never grow a second
row by accident.

No data backfill: this is a brand-new table with nothing in it yet. The
application (``app.main`` lifespan, task 1.2) seeds the row from
``OWN_ORG_NAMES`` once, on first startup after this migration, if the row is
still absent and the env var is non-empty — that seeding is idempotent
application logic, not part of this migration.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "63eacacab202"
down_revision: str | None = "8c3e1c380f2c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "org_profile",
        sa.Column("id", sa.SmallInteger(), nullable=False, autoincrement=False),
        sa.Column(
            "legal_names",
            ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column(
            "aliases",
            ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_org_profile"),
        sa.CheckConstraint("id = 1", name="ck_org_profile_single_row"),
    )


def downgrade() -> None:
    op.drop_table("org_profile")
