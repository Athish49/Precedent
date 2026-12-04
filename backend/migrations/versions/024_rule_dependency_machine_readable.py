"""rule_dependency gains trigger/requirement (S2 task 6.3 / Playbook
cross-stream item X4's "machine-readable rule_dependency" gap).

`rule_dependency` has always carried `relation` (free text: "requires",
"conflicts_with", "trade_against" per playbook_plan.md section 3.9) and
`note` (human prose). Neither is machine-evaluable, so S2's dependency
post-pass (task 6.3, over task 2.7's per-rule `RuleAssessment` list) had
nothing to run against and stayed blocked.

Both new columns are nullable JSONB and additive only -- every existing row
keeps working exactly as before (relation-string-only, no automated
evaluation), since a row with neither column set is defined to fall back to
that status quo.

Shape, by convention (no formal cross-stream spec exists yet; documented
here for the consuming code, see `app/db/models/playbook.py::RuleDependency`
and S2's `contract_analysis/dependencies.py`):

- `trigger`: condition on the OWNING rule's own `RuleAssessment` that makes
  this dependency "active" (i.e. rule A "conceded"). e.g.
  `{"zone_in": ["green", "yellow"]}`. Absent/null trigger means "any
  addressed, non-red zone counts as conceded" -- a consumer-side default,
  not a DB constraint.
- `requirement`: what must be true of the RELATED rule (named by
  `related_rule_key`), shaped per `relation`:
  - "requires": `{"zone_not_in": ["red"], "addressed": true}` -- related
    rule must be addressed and not red, else the dependency is violated.
  - "conflicts_with": `{"zone_in": ["green", "yellow"]}` -- if the related
    rule ALSO meets this (also "conceded"), that is the conflict.
  - "trade_against": `{"give_get_key": "give_get"}` -- a best-effort
    pointer into the related rule's own `params`/`detail` for the traded
    value; advisory only, no dedicated `give_get` column exists anywhere
    in this schema today.
  Absent/null requirement means "this relation cannot be automatically
  evaluated yet" -- the consumer should skip it, not guess.

No foreign key or CHECK constraint on either column's internal shape: this
is a cross-stream convention pending a real spec from the Playbook stream's
authoring UI, not a database-enforced contract.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "x4y5z6a7b8c9"
down_revision: str | None = "w3x4y5z6a7b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("rule_dependency", sa.Column("trigger", JSONB(), nullable=True))
    op.add_column("rule_dependency", sa.Column("requirement", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("rule_dependency", "requirement")
    op.drop_column("rule_dependency", "trigger")
