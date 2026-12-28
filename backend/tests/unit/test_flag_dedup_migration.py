"""Tests for migration 027 (task 1.1; plan X0): dedup_key backfill, the
colliding-key disambiguation (never deletes a flag row -- see this
migration's own docstring for why the original delete-based design was
wrong against real production data), and the uq_flag_run_dedup_key
unique constraint that replaces uq_flag_run_clause_rule_redline (which
021 now creates as a plain, non-unique index for the same reason).

Follows the mocked-``alembic.op`` pattern in
``test_analysis_run_constraints_migration.py``: ``upgrade()``/``downgrade()``
run against a ``MagicMock`` standing in for ``op``, so these checks need no
database connection. Real offline-SQL generation (``alembic upgrade head
--sql``) is verified manually, not here (see this task's report); this file
checks the migration's own call sequence and content.
"""

from __future__ import annotations

import importlib
from types import ModuleType
from unittest.mock import MagicMock

import pytest

_HEAD_REVISION = "a7b8c9d0e1f2"


def _module() -> ModuleType:
    return importlib.import_module("migrations.versions.027_flag_dedup_key")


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
    assert m.branch_labels is None
    assert m.depends_on is None


def test_upgrade_and_downgrade_are_callable() -> None:
    m = _module()
    assert callable(m.upgrade)
    assert callable(m.downgrade)


def _executed_sql(op: MagicMock) -> list[str]:
    return [c.args[0] for c in op.execute.call_args_list]


def test_upgrade_backfills_dedup_key_with_the_same_formula(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = _run_upgrade(monkeypatch)
    sql = _executed_sql(op)
    backfill = [s for s in sql if "SET dedup_key" in s and "flag_type || '|'" in s]
    assert len(backfill) == 1
    assert "flag_type || '|'" in backfill[0]
    assert "COALESCE(clause_key::text, 'contract')" in backfill[0]
    assert "COALESCE(rule_key, '-')" in backfill[0]
    assert "COALESCE(red_line_id::text, '-')" in backfill[0]
    assert "WHERE dedup_key IS NULL" in backfill[0]


def test_upgrade_never_deletes_or_repoints_any_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """The original design ranked colliding rows and deleted the losers
    (repointing redline.flag_id/playbook_exception.flag_id first) -- found,
    against real production data, to delete genuinely distinct findings
    whenever rule_key and red_line_id were both NULL (every Layer 2
    free-text finding). The corrected migration must never delete a flag
    row or repoint anything, since nothing is removed."""
    op = _run_upgrade(monkeypatch)
    sql = _executed_sql(op)
    assert not any("DELETE FROM flag" in s for s in sql)
    assert not any("UPDATE redline" in s for s in sql)
    assert not any("UPDATE playbook_exception" in s for s in sql)
    assert not any("flag_dedup_losers" in s for s in sql)


def test_upgrade_disambiguates_colliding_keys_by_appending_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = _run_upgrade(monkeypatch)
    sql = _executed_sql(op)
    disambiguation = [s for s in sql if "ROW_NUMBER()" in s and "dedup_key = flag.dedup_key" in s]
    assert len(disambiguation) == 1
    assert "PARTITION BY analysis_run_id, dedup_key" in disambiguation[0]
    assert "ORDER BY id" in disambiguation[0]
    assert "ranked.rn > 1" in disambiguation[0]
    assert "flag.dedup_key || '|' || flag.id::text" in disambiguation[0]


def test_upgrade_drops_old_index_and_adds_new_constraint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = _run_upgrade(monkeypatch)

    drop_calls = [
        c for c in op.drop_index.call_args_list if c.args[0] == "uq_flag_run_clause_rule_redline"
    ]
    assert len(drop_calls) == 1
    assert drop_calls[0].kwargs.get("table_name") == "flag"

    alter_calls = [
        c
        for c in op.alter_column.call_args_list
        if c.args[0] == "flag" and c.args[1] == "dedup_key"
    ]
    assert len(alter_calls) == 1
    assert alter_calls[0].kwargs.get("nullable") is False

    unique_calls = [
        c
        for c in op.create_unique_constraint.call_args_list
        if c.args[0] == "uq_flag_run_dedup_key"
    ]
    assert len(unique_calls) == 1
    assert unique_calls[0].args[1:] == ("flag", ["analysis_run_id", "dedup_key"])


def test_downgrade_restores_old_coalesce_index(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_downgrade(monkeypatch)

    drop_constraint_calls = [
        c for c in op.drop_constraint.call_args_list if c.args[0] == "uq_flag_run_dedup_key"
    ]
    assert len(drop_constraint_calls) == 1
    assert drop_constraint_calls[0].kwargs.get("type_") == "unique"

    alter_calls = [
        c
        for c in op.alter_column.call_args_list
        if c.args[0] == "flag" and c.args[1] == "dedup_key"
    ]
    assert len(alter_calls) == 1
    assert alter_calls[0].kwargs.get("nullable") is True

    index_calls = [
        c for c in op.create_index.call_args_list if c.args[0] == "uq_flag_run_clause_rule_redline"
    ]
    assert len(index_calls) == 1
    # Must stay non-unique on downgrade too -- recreating it as unique here
    # would silently reintroduce the exact failure this migration exists to
    # avoid (see this migration's own docstring and 021's correction).
    assert index_calls[0].kwargs.get("unique") is False
    cols = index_calls[0].args[2]
    assert cols[0] == "analysis_run_id"
    assert all("COALESCE" in str(col) for col in cols[1:])


def test_orm_model_matches_this_migration() -> None:
    """flag.dedup_key is NOT NULL and uq_flag_run_dedup_key replaces
    uq_flag_run_clause_rule_redline -- assert the ORM agrees."""
    from app.db.models.analysis import Flag

    assert Flag.__table__.columns["dedup_key"].nullable is False

    unique_constraints = [
        c for c in Flag.__table__.constraints if c.__class__.__name__ == "UniqueConstraint"
    ]
    names_and_columns = {c.name: tuple(c.columns.keys()) for c in unique_constraints}
    assert names_and_columns.get("uq_flag_run_dedup_key") == ("analysis_run_id", "dedup_key")
