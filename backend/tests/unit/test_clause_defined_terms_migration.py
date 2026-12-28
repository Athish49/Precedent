"""Tests for migration 038 (task 7.10): ``clause.defined_terms``.

Follows the pattern in ``test_clause_family_presence_patterns_migration.py``:
``upgrade()``/``downgrade()`` run against a mocked ``alembic.op`` so these
need no database connection, plus an offline-SQL check and an ORM-agreement
check.
"""

from __future__ import annotations

import importlib
from types import ModuleType
from unittest.mock import MagicMock

import pytest

# This task's migration chains onto whichever revision was the real head
# at the time it was written: task 9.4's concurrently-added
# 037_counterparty_pattern_actor_split.py (523dd2caf6ae), not 036
# (4f8a2d6c91be) -- see this migration's own docstring for the fork it
# found and re-chained around.
_DOWN_REVISION = "523dd2caf6ae"


def _module() -> ModuleType:
    return importlib.import_module("migrations.versions.038_clause_defined_terms")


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


def test_module_imports() -> None:
    _module()


def test_revision_chains_onto_current_head() -> None:
    m = _module()
    assert m.down_revision == _DOWN_REVISION
    assert m.revision != _DOWN_REVISION
    assert m.revision != m.down_revision
    assert m.branch_labels is None
    assert m.depends_on is None


def test_upgrade_and_downgrade_are_callable() -> None:
    m = _module()
    assert callable(m.upgrade)
    assert callable(m.downgrade)


def test_upgrade_adds_nullable_jsonb_column(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    calls = [c for c in op.add_column.call_args_list if c.args[0] == "clause"]
    assert len(calls) == 1
    column = calls[0].args[1]
    assert column.name == "defined_terms"
    assert column.nullable is True


def test_downgrade_drops_the_column(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_downgrade(monkeypatch)
    op.drop_column.assert_called_once_with("clause", "defined_terms")


def test_offline_sql_contains_add_column(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real `alembic upgrade head --sql` output (working agreement
    item 3) contains the column DDL -- run once, here, against the
    actual rendered SQL rather than mocks. See the sibling migration
    test's docstring for why ``logging.config.fileConfig`` is stubbed.
    """
    import io
    from contextlib import redirect_stdout

    from alembic import command
    from alembic.config import Config

    monkeypatch.setattr("logging.config.fileConfig", lambda *a, **k: None)

    cfg = Config("alembic.ini")
    buf = io.StringIO()
    with redirect_stdout(buf):
        command.upgrade(cfg, f"{_DOWN_REVISION}:90867b0ab18f", sql=True)
    sql = buf.getvalue()

    assert "ADD COLUMN defined_terms JSONB" in sql


def test_orm_model_has_nullable_defined_terms_column() -> None:
    from app.db.models.clause import Clause

    column = Clause.__table__.columns["defined_terms"]
    assert column.nullable is True
