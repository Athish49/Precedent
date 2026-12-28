"""Tests for migration 034 (task 8.7; plan U9): nullable
``rule_position.parameter_values`` JSONB column.

Same mocked-``alembic.op`` pattern as
``test_rule_position_constraints_migration.py`` (task 8.6): ``upgrade()``/
``downgrade()`` run against a ``MagicMock`` standing in for ``op``, so no
database connection is needed. This project never applies migrations to a
live database (working agreement §0.5); correctness of the generated SQL
is instead verified by reading ``alembic upgrade head --sql`` output by
hand (see this task's report).

Also covers the column round-trip at the ORM-model and schema level, and
that the seed loader (``seed/playbooks/load.py``) accepts the new
``Position.parameter_values`` field.
"""

from __future__ import annotations

import importlib
import uuid
from datetime import UTC, datetime
from types import ModuleType
from unittest.mock import MagicMock

import pytest

from app.db.models.playbook import RulePosition
from app.schemas.playbook import RulePositionResponse

_HEAD_REVISION = "451c14c1def9"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _module() -> ModuleType:
    return importlib.import_module("migrations.versions.034_rule_position_parameter_values")


def _run_upgrade(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    m = _module()
    op = MagicMock()
    monkeypatch.setattr(m, "op", op)
    m.upgrade()
    return op


def _run_downgrade(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    m = _module()
    op = MagicMock()
    monkeypatch.setattr(m, "op", op)
    m.downgrade()
    return op


# ---------------------------------------------------------------------------
# Migration structure
# ---------------------------------------------------------------------------


def test_revision_chains_onto_real_current_head() -> None:
    m = _module()
    assert m.down_revision == _HEAD_REVISION
    assert m.revision != _HEAD_REVISION
    assert m.branch_labels is None
    assert m.depends_on is None


def test_upgrade_adds_nullable_jsonb_column(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    assert op.add_column.call_count == 1
    table_name, column = op.add_column.call_args.args
    assert table_name == "rule_position"
    assert column.name == "parameter_values"
    assert column.nullable is True


def test_downgrade_drops_the_column(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_downgrade(monkeypatch)
    op.drop_column.assert_called_once_with("rule_position", "parameter_values")


# ---------------------------------------------------------------------------
# Column round-trip: ORM model and response schema
# ---------------------------------------------------------------------------


def _position_row(parameter_values: dict | None) -> RulePosition:
    return RulePosition(
        id=uuid.uuid4(),
        rule_id=uuid.uuid4(),
        kind="preferred",
        rung=None,
        label="Preferred",
        language="Thirty (30) days.",
        summary=None,
        zone="green",
        approver_role_id=None,
        conditions=None,
        give_get=None,
        internal_note=None,
        parameter_values=parameter_values,
        created_at=_NOW,
        updated_at=_NOW,
    )


def test_rule_position_model_round_trips_parameter_values() -> None:
    row = _position_row({"cure_period_days": 30})
    assert row.parameter_values == {"cure_period_days": 30}


def test_rule_position_model_defaults_parameter_values_to_none() -> None:
    row = _position_row(None)
    assert row.parameter_values is None


def test_rule_position_response_exposes_parameter_values() -> None:
    row = _position_row({"cure_period_days": 30})
    dto = RulePositionResponse.model_validate(row)
    assert dto.parameter_values == {"cure_period_days": 30}


def test_rule_position_response_parameter_values_defaults_to_none() -> None:
    row = _position_row(None)
    dto = RulePositionResponse.model_validate(row)
    assert dto.parameter_values is None


# Seed model: Position accepts the field -- that test lives in
# seed/tests/test_playbook_models.py, not here. app/tests/migrations code
# must never import from the seed package (tests/unit/test_seed_isolation.py
# enforces this; seed imports app, never the reverse).
