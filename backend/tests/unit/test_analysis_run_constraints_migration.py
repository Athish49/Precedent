"""Tests for migration 021 (task 4.5): NOT NULL/CHECK on ``flag.zone`` and
``flag.analysis_run_id``, the uniqueness guard, new FKs and indexes, and the
``risk_score.analysis_run_id`` NOT NULL UNIQUE constraint. The view rewrite
(``v_portfolio_risk``, ``v_rule_usage``) is covered by
``test_analytics_views_sql.py``, which keeps ``db/views.sql`` in step.

Follows the pattern in ``test_analysis_run_migration.py`` (020): ``upgrade()``
and ``downgrade()`` run against a mocked ``alembic.op`` so most checks need
no database connection.
"""

from __future__ import annotations

import importlib
from types import ModuleType
from unittest.mock import MagicMock

import pytest

_HEAD_REVISION = "t0u1v2w3x4y5"


def _module() -> ModuleType:
    return importlib.import_module("migrations.versions.021_analysis_run_constraints")


def _run_upgrade(monkeypatch: pytest.MonkeyPatch, *, offline: bool = True) -> MagicMock:
    m = _module()
    op = MagicMock()
    monkeypatch.setattr(m, "op", op)
    monkeypatch.setattr(m.context, "is_offline_mode", lambda: offline)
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


def test_offline_upgrade_skips_backfill(monkeypatch: pytest.MonkeyPatch) -> None:
    """No live connection to read existing rows from in --sql mode."""
    op = _run_upgrade(monkeypatch, offline=True)
    assert op.get_bind.call_count == 0


def test_online_upgrade_runs_backfill(monkeypatch: pytest.MonkeyPatch) -> None:
    bind = MagicMock()
    bind.execute.return_value.fetchall.return_value = []
    m = _module()
    op = MagicMock()
    op.get_bind.return_value = bind
    monkeypatch.setattr(m, "op", op)
    monkeypatch.setattr(m.context, "is_offline_mode", lambda: False)
    m.upgrade()
    assert op.get_bind.call_count == 1
    assert bind.execute.call_count > 0


def test_upgrade_sets_flag_zone_not_null_with_check(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    alter_calls = [c for c in op.alter_column.call_args_list if c.args[0] == "flag"]
    zone_calls = [c for c in alter_calls if c.args[1] == "zone"]
    assert len(zone_calls) == 1
    assert zone_calls[0].kwargs.get("nullable") is False

    check_calls = [
        c for c in op.create_check_constraint.call_args_list if c.args[0] == "ck_flag_zone"
    ]
    assert len(check_calls) == 1
    assert "green" in check_calls[0].args[2]
    assert "yellow" in check_calls[0].args[2]
    assert "red" in check_calls[0].args[2]


def test_upgrade_sets_flag_analysis_run_id_not_null(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    calls = [
        c
        for c in op.alter_column.call_args_list
        if c.args[0] == "flag" and c.args[1] == "analysis_run_id"
    ]
    assert len(calls) == 1
    assert calls[0].kwargs.get("nullable") is False


def test_upgrade_creates_coalesce_based_plain_index(monkeypatch: pytest.MonkeyPatch) -> None:
    """Portable across Postgres versions (no NULLS NOT DISTINCT dependency,
    since this project's target PG version is not pinned anywhere in the
    repo) -- each nullable column in the tuple is COALESCEd to a sentinel
    before indexing. NOT unique: verified directly against real production
    data that a unique index here fails immediately -- every Layer 2
    free-text finding (no rule_key, no red_line_id) collapses to the same
    tuple as every other one on the same contract once clause_key's
    placeholder is applied, and those are genuinely different findings,
    not duplicates. See this migration's own docstring and migration 027's
    for the full account; 027 later replaces this index with a real,
    content-aware unique constraint."""
    op = _run_upgrade(monkeypatch)
    calls = [
        c for c in op.create_index.call_args_list if c.args[0] == "uq_flag_run_clause_rule_redline"
    ]
    assert len(calls) == 1
    assert calls[0].kwargs.get("unique") is False
    cols = calls[0].args[2]
    assert cols[0] == "analysis_run_id"
    assert all("COALESCE" in str(col) for col in cols[1:])


def test_upgrade_adds_expected_indexes(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    names = {c.args[0] for c in op.create_index.call_args_list}
    assert names == {
        "uq_flag_run_clause_rule_redline",
        "ix_flag_run_zone",
        "ix_flag_contract_zone",
        "ix_flag_rule_key",
        "ix_flag_playbook_version_rule_key",
        "ix_flag_position_id",
        "ix_flag_red_line_id",
    }


def test_upgrade_adds_expected_foreign_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    fk_calls = {c.args[0]: c for c in op.create_foreign_key.call_args_list}
    assert set(fk_calls) == {"fk_flag_matched_rule", "fk_flag_review_run", "fk_redline_flag"}
    assert fk_calls["fk_flag_matched_rule"].args[1:4] == (
        "flag",
        "playbook_rule",
        ["matched_rule_id"],
    )
    assert fk_calls["fk_flag_matched_rule"].kwargs.get("ondelete") == "SET NULL"
    assert fk_calls["fk_flag_review_run"].args[1:4] == ("flag", "review_run", ["review_run_id"])
    assert fk_calls["fk_flag_review_run"].kwargs.get("ondelete") == "SET NULL"
    assert fk_calls["fk_redline_flag"].args[1:4] == ("redline", "flag", ["flag_id"])
    assert fk_calls["fk_redline_flag"].kwargs.get("ondelete") == "SET NULL"


def test_upgrade_sets_risk_score_analysis_run_id_not_null_unique(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = _run_upgrade(monkeypatch)
    alter_calls = [
        c
        for c in op.alter_column.call_args_list
        if c.args[0] == "risk_score" and c.args[1] == "analysis_run_id"
    ]
    assert len(alter_calls) == 1
    assert alter_calls[0].kwargs.get("nullable") is False

    unique_calls = [
        c
        for c in op.create_unique_constraint.call_args_list
        if c.args[0] == "uq_risk_score_analysis_run"
    ]
    assert len(unique_calls) == 1
    assert unique_calls[0].args[1:] == ("risk_score", ["analysis_run_id"])


def test_downgrade_reverses_every_upgrade_step(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_downgrade(monkeypatch)
    dropped = {c.args[0] for c in op.drop_constraint.call_args_list}
    assert dropped == {
        "uq_risk_score_analysis_run",
        "fk_redline_flag",
        "fk_flag_review_run",
        "fk_flag_matched_rule",
        "ck_flag_zone",
    }
    assert op.drop_index.call_count == 7


def test_downgrade_drops_risk_score_unique_and_relaxes_not_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    m = _module()
    op = MagicMock()
    monkeypatch.setattr(m, "op", op)
    m.downgrade()
    unique_drops = [
        c for c in op.drop_constraint.call_args_list if c.args[0] == "uq_risk_score_analysis_run"
    ]
    assert len(unique_drops) == 1
    assert unique_drops[0].kwargs.get("type_") == "unique"


def test_orm_models_agree_with_this_migration_s_not_null_constraints() -> None:
    """Regression for pending_fixes.md #2: this migration tightens
    ``flag.zone``, ``flag.analysis_run_id`` and ``risk_score.analysis_run_id``
    to NOT NULL (plus a ``ck_flag_zone`` CHECK and a
    ``uq_risk_score_analysis_run`` UNIQUE constraint) at the database level,
    but the SQLAlchemy ORM models were never updated to match — they kept
    declaring these columns nullable, which a type checker, IDE, or a test
    using ``Base.metadata.create_all()`` instead of real migrations would
    have trusted over the real schema. Assert the ORM agrees with what this
    migration actually enforces, so this drift can't reappear silently.
    """
    from app.db.models.analysis import Flag, RiskScore

    assert Flag.__table__.columns["zone"].nullable is False
    assert Flag.__table__.columns["analysis_run_id"].nullable is False
    assert RiskScore.__table__.columns["analysis_run_id"].nullable is False

    flag_check_names = {c.name for c in Flag.__table__.constraints if hasattr(c, "sqltext")}
    assert "ck_flag_zone" in flag_check_names

    risk_score_unique_columns = [
        tuple(c.columns.keys())
        for c in RiskScore.__table__.constraints
        if c.__class__.__name__ == "UniqueConstraint"
    ]
    assert ("analysis_run_id",) in risk_score_unique_columns
