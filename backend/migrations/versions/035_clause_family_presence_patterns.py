"""clause_family.presence_patterns (task 9.5; plan R5).

Adds a nullable ``presence_patterns`` JSONB column to ``clause_family``:
a list of regex patterns that would plausibly appear in the first sentence
of an untitled run-in child belonging to that family (e.g. a numbered
"17.1 Neither Party may assign ..." paragraph sitting, with no heading of
its own, under a parent that itself typed to ``other``/``miscellaneous``
like "GENERAL PROVISIONS"). ``document_processing.clause_typing.type_clause``
reads this to retype such a run-in child instead of letting it blindly
inherit the parent's ``other``/``miscellaneous`` type -- see that module's
"Run-in orphan matching" section.

Seeded (by key, not inserted as new rows -- these 7 keys already exist from
migration 010) for the families the plan names as actually showing up as
run-in children in practice: ``assignment``, ``amendment``, ``notices``,
``entire_agreement``, ``force_majeure``, ``breach_notification``,
``subprocessors``. Every other family is left ``NULL`` (no patterns
seeded), not an empty list, which is also what a brand-new family row gets
by default. Patterns are plain ``re.search`` strings (case-insensitive, the
same engine clause_typing already uses, not a new regex dialect) chosen
from how each family's rules/red-lines actually phrase it in
``seed/playbooks/data/halcyon/playbooks/**`` and from the real run-in
language in ``seed/contracts/data/halcyon/source/01_saas_msa_own_clean.md``
section 17 and ``tests/fixtures/ingest/msa_runin_docx``'s section 14.

This is a plain additive column; the downgrade drops it.

Revision ID: 70e211929313
Revises: 09d1f727ee46
Create Date: 2026-12-06
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "70e211929313"
down_revision: str | None = "09d1f727ee46"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Family key -> presence patterns (plain re.search strings, matched
# case-insensitively by clause_typing._presence_pattern_family).
_PRESENCE_PATTERNS: dict[str, list[str]] = {
    "assignment": [
        r"may not assign",
        r"shall not assign",
        r"assign this agreement",
        r"assignment of this agreement",
    ],
    "amendment": [
        r"amended only",
        r"no amendment",
        r"may be amended",
        r"written instrument signed",
    ],
    "notices": [
        r"notices? (?:shall|must) be (?:given|in writing|delivered)",
        r"all notices",
        r"notices to \w+ must be",
    ],
    "entire_agreement": [
        r"entire agreement",
        r"supersedes all prior",
    ],
    "force_majeure": [
        r"force majeure",
        r"beyond its reasonable control",
        r"act of god",
    ],
    "breach_notification": [
        r"notify \w+ of any (?:confirmed )?security (?:breach|incident)",
        r"security breach",
        r"without undue delay",
    ],
    "subprocessors": [
        r"sub-?processors?",
        r"new subprocessor",
    ],
}


def upgrade() -> None:
    op.add_column(
        "clause_family",
        sa.Column("presence_patterns", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )

    # Raw SQL with an explicit CAST, not the ORM/bulk update: migration
    # 010's clause_family_insert hit `DatatypeMismatch` online with a bare
    # JSONB bind param even though the same statement rendered fine offline
    # (see that migration's comment) -- the cast avoids the same trap here.
    update_stmt = sa.text(
        "UPDATE clause_family SET presence_patterns = CAST(:patterns AS jsonb) WHERE key = :key"
    ).bindparams(
        sa.bindparam("key", type_=sa.Text()),
        sa.bindparam("patterns", type_=sa.Text()),
    )
    for key, patterns in _PRESENCE_PATTERNS.items():
        op.execute(update_stmt.bindparams(key=key, patterns=json.dumps(patterns)))


def downgrade() -> None:
    op.drop_column("clause_family", "presence_patterns")
