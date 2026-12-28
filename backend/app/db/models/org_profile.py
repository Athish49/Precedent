"""``org_profile``: single-row table for this org's own legal name(s) and
aliases (plan R4 fix item 1; U8).

Replaces ``Settings.own_org_names`` (an env var, ``core/config.py:137``) as
the source of truth for party-role assignment once seeded. The env setting
remains the fallback for a database with no row yet, or one whose row is
empty — see ``org_profile_repo.effective_own_names``. A single CHECK-
enforced row (``id = 1``) is simpler than a settings table keyed by name,
since this project has exactly one own-org identity, not a set of them.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import ARRAY, CheckConstraint, DateTime, SmallInteger, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class OrgProfile(Base):
    __tablename__ = "org_profile"
    __table_args__ = (CheckConstraint("id = 1", name="ck_org_profile_single_row"),)

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False, default=1)
    legal_names: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default="{}"
    )
    aliases: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default="{}"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
