"""Tests for migration 020 (task 4.1): the ``analysis_run`` table and
provenance columns on ``flag``/``risk_score``/``redline``/``review_run``.

Follows the pattern in ``test_doc_proc_schema_b_migration.py``: ``upgrade()``
and ``downgrade()`` are run against a mocked ``alembic.op`` so most checks
need no database connection.
"""

from __future__ import annotations

import importlib
from types import ModuleType
from unittest.mock import MagicMock

import pytest

from app.db.base import Base

_HEAD_REVISION = "s9t0u1v2w3x4"


def _module() -> ModuleType:
    return importlib.import_module("migrations.versions.020_analysis_run")


def _run_upgrade(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    m = _module()
    op = MagicMock()
    monkeypatch.setattr(m, "op", op)
    monkeypatch.setattr(m.context, "is_offline_mode", lambda: True)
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


def test_upgrade_creates_analysis_run_table(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    created = [call.args[0] for call in op.create_table.call_args_list]
    assert created == ["analysis_run"]
    for call in op.create_table.call_args_list:
        for arg in call.args:
            assert "precedent" not in str(arg)


def test_upgrade_adds_partial_unique_indexes(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    names = [call.args[0] for call in op.create_index.call_args_list]
    assert "ux_analysis_run_one_running_per_contract" in names
    assert "ux_analysis_run_one_current_per_contract" in names
    running_call = next(
        c
        for c in op.create_index.call_args_list
        if c.args[0] == "ux_analysis_run_one_running_per_contract"
    )
    assert running_call.kwargs["unique"] is True
    current_call = next(
        c
        for c in op.create_index.call_args_list
        if c.args[0] == "ux_analysis_run_one_current_per_contract"
    )
    assert current_call.kwargs["unique"] is True


def test_upgrade_widens_flag_type_check(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    check_calls = [
        c for c in op.create_check_constraint.call_args_list if c.args[0] == "ck_flag_flag_type"
    ]
    assert len(check_calls) == 1
    condition = check_calls[0].args[2]
    assert "not_assessed" in condition
    assert "unverified_missing" in condition


def test_upgrade_adds_flag_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    flag_columns = {
        call.args[1].name for call in op.add_column.call_args_list if call.args[0] == "flag"
    }
    assert flag_columns == {
        "analysis_run_id",
        "contract_version_id",
        "clause_key",
        "playbook_version_id",
        "clause_type",
        "approver_role_id",
        "needs_review",
        "non_negotiable",
        "needs_judgment",
        "dedup_key",
    }


def test_upgrade_does_not_touch_clause_id_fks(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    fk_names = [call.args[0] for call in op.create_foreign_key.call_args_list]
    assert "fk_flag_clause" not in fk_names
    assert "fk_redline_clause" not in fk_names


def test_upgrade_adds_risk_score_and_redline_and_review_run_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = _run_upgrade(monkeypatch)
    risk_score_columns = {
        call.args[1].name for call in op.add_column.call_args_list if call.args[0] == "risk_score"
    }
    assert risk_score_columns == {"analysis_run_id", "red_count", "yellow_count"}

    redline_columns = {
        call.args[1].name for call in op.add_column.call_args_list if call.args[0] == "redline"
    }
    assert redline_columns == {"analysis_run_id"}

    review_run_columns = {
        call.args[1].name for call in op.add_column.call_args_list if call.args[0] == "review_run"
    }
    assert review_run_columns == {"analysis_run_id", "contract_version_id"}


def test_downgrade_drops_analysis_run_table(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_downgrade(monkeypatch)
    dropped = [call.args[0] for call in op.drop_table.call_args_list]
    assert dropped == ["analysis_run"]


def test_downgrade_restores_original_flag_type_check(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_downgrade(monkeypatch)
    check_calls = [
        c for c in op.create_check_constraint.call_args_list if c.args[0] == "ck_flag_flag_type"
    ]
    assert len(check_calls) == 1
    condition = check_calls[0].args[2]
    assert "not_assessed" not in condition
    assert "unverified_missing" not in condition


def test_orm_models_have_the_new_columns() -> None:
    import app.db.models  # noqa: F401

    schema = Base.metadata.schema
    flag_cols = set(Base.metadata.tables[f"{schema}.flag"].columns.keys())
    assert {
        "analysis_run_id",
        "contract_version_id",
        "clause_key",
        "playbook_version_id",
        "clause_type",
        "approver_role_id",
        "needs_review",
        "non_negotiable",
        "needs_judgment",
        "dedup_key",
    }.issubset(flag_cols)

    risk_score_cols = set(Base.metadata.tables[f"{schema}.risk_score"].columns.keys())
    assert {"analysis_run_id", "red_count", "yellow_count"}.issubset(risk_score_cols)

    redline_cols = set(Base.metadata.tables[f"{schema}.redline"].columns.keys())
    assert "analysis_run_id" in redline_cols

    review_run_cols = set(Base.metadata.tables[f"{schema}.review_run"].columns.keys())
    assert {"analysis_run_id", "contract_version_id"}.issubset(review_run_cols)

    assert f"{schema}.analysis_run" in Base.metadata.tables
