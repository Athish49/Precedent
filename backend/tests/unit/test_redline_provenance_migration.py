"""Tests for migration 030 (task 3.7; plan §B4, P1-C corrected, C5):
``redline`` provenance columns (``contract_version_id``, ``clause_key``,
``target_clause_id``, ``playbook_version_id``), the duplicate-collapse
ahead of the two corrected unique indexes, and the optional
``fk_redline_review_run`` FK.

Follows the mocked-``alembic.op`` pattern in
``test_flag_dedup_migration.py`` (027): ``upgrade()``/``downgrade()`` run
against a ``MagicMock`` standing in for ``op``, so these checks need no
database connection. Real offline-SQL generation (``alembic upgrade head
--sql``) was verified manually (see this task's report); this file checks
the migration's own call sequence and content, plus that the ORM model
agrees with the migration's final schema.
"""

from __future__ import annotations

import importlib
from types import ModuleType
from unittest.mock import MagicMock

import pytest

_HEAD_REVISION = "1a2b3c4d5e6f"


def _module() -> ModuleType:
    return importlib.import_module("migrations.versions.030_redline_provenance")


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


def _executed_sql(op: MagicMock) -> list[str]:
    return [c.args[0] for c in op.execute.call_args_list]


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


def test_upgrade_adds_the_four_new_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    added = {c.args[1].name for c in op.add_column.call_args_list if c.args[0] == "redline"}
    assert added == {
        "contract_version_id",
        "clause_key",
        "target_clause_id",
        "playbook_version_id",
    }
    for c in op.add_column.call_args_list:
        if c.args[0] == "redline":
            assert c.args[1].nullable is True


def test_upgrade_adds_the_three_fks_on_the_new_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    calls = {c.args[0]: c for c in op.create_foreign_key.call_args_list}

    assert calls["fk_redline_contract_version"].args[1:] == (
        "redline",
        "contract_version",
        ["contract_version_id"],
        ["id"],
    )
    assert calls["fk_redline_contract_version"].kwargs.get("ondelete") == "SET NULL"

    assert calls["fk_redline_target_clause"].args[1:] == (
        "redline",
        "clause",
        ["target_clause_id"],
        ["id"],
    )
    assert calls["fk_redline_target_clause"].kwargs.get("ondelete") == "SET NULL"

    assert calls["fk_redline_playbook_version"].args[1:] == (
        "redline",
        "playbook_version",
        ["playbook_version_id"],
        ["id"],
    )
    # No delete rule specified by the plan for this one.
    assert "ondelete" not in calls["fk_redline_playbook_version"].kwargs

    # clause_key denormalises flag.clause_key (itself not a FK) -- no FK for it.
    assert "fk_redline_clause_key" not in calls


def test_upgrade_backfills_contract_version_id_via_analysis_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = _run_upgrade(monkeypatch)
    sql = _executed_sql(op)
    backfill = [s for s in sql if "SET contract_version_id" in s]
    assert len(backfill) == 1
    assert "FROM analysis_run" in backfill[0]
    assert "redline.analysis_run_id = analysis_run.id" in backfill[0]
    assert "redline.contract_version_id IS NULL" in backfill[0]


def test_upgrade_backfills_clause_key_from_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    sql = _executed_sql(op)
    backfill = [s for s in sql if "SET clause_key" in s]
    assert len(backfill) == 1
    assert "FROM flag" in backfill[0]
    assert "redline.flag_id = flag.id" in backfill[0]
    assert "redline.clause_key IS NULL" in backfill[0]


def test_upgrade_collapses_both_grains_with_a_decided_conflict_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = _run_upgrade(monkeypatch)
    sql = _executed_sql(op)
    collapses = [s for s in sql if "decided_conflict_count" in s]
    assert len(collapses) == 2

    clause_grain = [s for s in collapses if "PARTITION BY analysis_run_id, clause_id" in s]
    flag_grain = [s for s in collapses if "PARTITION BY analysis_run_id, flag_id" in s]
    assert len(clause_grain) == 1
    assert len(flag_grain) == 1

    assert "clause_id IS NOT NULL" in clause_grain[0]
    assert "clause_id IS NULL" in flag_grain[0]

    for s in collapses:
        # NULL analysis_run_id rows are excluded from both ranking queries.
        assert s.count("analysis_run_id IS NOT NULL") == 2
        assert "status <> 'proposed'" in s
        assert "HAVING count(*) > 1" in s
        assert "RAISE EXCEPTION" in s
        assert "ORDER BY (status <> 'proposed') DESC, created_at DESC, id DESC" in s
        # Only ever deletes a row that is still proposed.
        assert "WHERE redline.id = ranked.id AND ranked.rn > 1 AND redline.status = 'proposed'" in s


def test_upgrade_creates_the_two_corrected_unique_indexes(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    calls = {c.args[0]: c for c in op.create_index.call_args_list}

    clause_idx = calls["uq_redline_run_clause"]
    assert clause_idx.args[1:] == ("redline", ["analysis_run_id", "clause_id"])
    assert clause_idx.kwargs.get("unique") is True
    assert "clause_id IS NOT NULL" in str(clause_idx.kwargs.get("postgresql_where"))

    flag_idx = calls["uq_redline_run_flag_insertion"]
    assert flag_idx.args[1:] == ("redline", ["analysis_run_id", "flag_id"])
    assert flag_idx.kwargs.get("unique") is True
    assert "clause_id IS NULL" in str(flag_idx.kwargs.get("postgresql_where"))


def test_upgrade_nulls_orphan_review_run_id_then_adds_the_fk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = _run_upgrade(monkeypatch)
    sql = _executed_sql(op)
    null_calls = [s for s in sql if "SET review_run_id = NULL" in s]
    assert len(null_calls) == 1
    assert "NOT EXISTS" in null_calls[0]
    assert "review_run.id = redline.review_run_id" in null_calls[0]

    fk_calls = [
        c for c in op.create_foreign_key.call_args_list if c.args[0] == "fk_redline_review_run"
    ]
    assert len(fk_calls) == 1
    assert fk_calls[0].args[1:] == ("redline", "review_run", ["review_run_id"], ["id"])
    assert fk_calls[0].kwargs.get("ondelete") == "SET NULL"

    # The null-out statement runs before the FK is added, among op's recorded
    # calls in source order.
    all_calls = list(op.mock_calls)
    null_at = next(
        i
        for i, c in enumerate(all_calls)
        if c[0] == "execute" and "review_run_id = NULL" in c.args[0]
    )
    fk_at = next(
        i
        for i, c in enumerate(all_calls)
        if c[0] == "create_foreign_key" and c.args[0] == "fk_redline_review_run"
    )
    assert null_at < fk_at


def test_downgrade_drops_fk_indexes_and_columns_in_safe_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = _run_downgrade(monkeypatch)

    method_order = [c[0] for c in op.method_calls]
    assert method_order[0] == "drop_constraint"
    assert op.method_calls[0].args[0] == "fk_redline_review_run"

    drop_index_names = [c.args[0] for c in op.drop_index.call_args_list]
    assert drop_index_names == ["uq_redline_run_flag_insertion", "uq_redline_run_clause"]

    drop_constraint_names = [c.args[0] for c in op.drop_constraint.call_args_list]
    assert drop_constraint_names == [
        "fk_redline_review_run",
        "fk_redline_playbook_version",
        "fk_redline_target_clause",
        "fk_redline_contract_version",
    ]

    drop_column_names = [c.args[1] for c in op.drop_column.call_args_list]
    assert drop_column_names == [
        "playbook_version_id",
        "target_clause_id",
        "clause_key",
        "contract_version_id",
    ]


def test_orm_model_matches_this_migration() -> None:
    """New nullable columns, the two corrected unique indexes and the
    review_run FK -- assert the ORM agrees with migration 030."""
    from app.db.models.redline import Redline

    cols = Redline.__table__.columns
    for name in ("contract_version_id", "clause_key", "target_clause_id", "playbook_version_id"):
        assert cols[name].nullable is True

    fks = {fk.name: fk for fk in Redline.__table__.foreign_keys}
    assert fks["fk_redline_contract_version"].column.table.name == "contract_version"
    assert fks["fk_redline_contract_version"].ondelete == "SET NULL"
    assert fks["fk_redline_target_clause"].column.table.name == "clause"
    assert fks["fk_redline_target_clause"].ondelete == "SET NULL"
    assert fks["fk_redline_playbook_version"].column.table.name == "playbook_version"
    assert fks["fk_redline_review_run"].column.table.name == "review_run"
    assert fks["fk_redline_review_run"].ondelete == "SET NULL"
    assert "fk_redline_clause_key" not in fks

    indexes = {idx.name: idx for idx in Redline.__table__.indexes}
    clause_idx = indexes["uq_redline_run_clause"]
    assert clause_idx.unique is True
    assert tuple(clause_idx.columns.keys()) == ("analysis_run_id", "clause_id")

    flag_idx = indexes["uq_redline_run_flag_insertion"]
    assert flag_idx.unique is True
    assert tuple(flag_idx.columns.keys()) == ("analysis_run_id", "flag_id")
