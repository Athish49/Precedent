"""Tests for migration 035 (task 9.5): ``clause_family.presence_patterns``.

Follows the pattern in ``test_analysis_run_constraints_migration.py``:
``upgrade()``/``downgrade()`` run against a mocked ``alembic.op`` so these
need no database connection, plus an offline-SQL check and an ORM-agreement
check.
"""

from __future__ import annotations

import importlib
import json
from types import ModuleType
from unittest.mock import MagicMock

import pytest

_HEAD_REVISION = "09d1f727ee46"


def _module() -> ModuleType:
    return importlib.import_module("migrations.versions.035_clause_family_presence_patterns")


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
    assert m.down_revision == _HEAD_REVISION
    assert m.revision != _HEAD_REVISION
    assert m.revision != m.down_revision
    assert m.branch_labels is None
    assert m.depends_on is None


def test_upgrade_and_downgrade_are_callable() -> None:
    m = _module()
    assert callable(m.upgrade)
    assert callable(m.downgrade)


def test_upgrade_adds_nullable_jsonb_column(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    calls = [c for c in op.add_column.call_args_list if c.args[0] == "clause_family"]
    assert len(calls) == 1
    column = calls[0].args[1]
    assert column.name == "presence_patterns"
    assert column.nullable is True


def test_upgrade_seeds_patterns_for_the_seven_named_families(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    m = _module()
    expected_keys = {
        "assignment",
        "amendment",
        "notices",
        "entire_agreement",
        "force_majeure",
        "breach_notification",
        "subprocessors",
    }
    assert set(m._PRESENCE_PATTERNS) == expected_keys
    for patterns in m._PRESENCE_PATTERNS.values():
        assert isinstance(patterns, list)
        assert patterns  # non-empty

    op = _run_upgrade(monkeypatch)
    executed_keys = set()
    for call in op.execute.call_args_list:
        stmt = call.args[0]
        params = stmt._bindparams
        key = params["key"].value
        patterns = json.loads(params["patterns"].value)
        assert patterns == m._PRESENCE_PATTERNS[key]
        executed_keys.add(key)
    assert executed_keys == expected_keys


def test_downgrade_drops_the_column(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_downgrade(monkeypatch)
    op.drop_column.assert_called_once_with("clause_family", "presence_patterns")


def test_offline_sql_contains_add_column_and_every_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real `alembic upgrade head --sql` output (working agreement
    item 3) contains the column DDL and one UPDATE per seeded family --
    run once, here, against the actual rendered SQL rather than mocks.

    ``migrations/env.py`` calls ``logging.config.fileConfig`` on every
    Alembic ``Config`` run, which (with its default
    ``disable_existing_loggers=True``) permanently disables every logger
    not explicitly listed in ``alembic.ini``'s ``[loggers]`` section --
    including application loggers like ``app.core.llm.gateway``'s -- for
    the rest of the pytest process. Stub it out here so this offline-SQL
    check can't silently break unrelated ``caplog``-based tests elsewhere
    in the suite depending on run order.
    """
    import io
    from contextlib import redirect_stdout

    from alembic import command
    from alembic.config import Config

    monkeypatch.setattr("logging.config.fileConfig", lambda *a, **k: None)

    cfg = Config("alembic.ini")
    buf = io.StringIO()
    with redirect_stdout(buf):
        command.upgrade(cfg, "09d1f727ee46:70e211929313", sql=True)
    sql = buf.getvalue()

    assert "ADD COLUMN presence_patterns JSONB" in sql
    m = _module()
    for key in m._PRESENCE_PATTERNS:
        assert f"WHERE key = '{key}'" in sql


def test_orm_model_has_nullable_presence_patterns_column() -> None:
    from app.db.models.taxonomy import ClauseFamily

    column = ClauseFamily.__table__.columns["presence_patterns"]
    assert column.nullable is True
