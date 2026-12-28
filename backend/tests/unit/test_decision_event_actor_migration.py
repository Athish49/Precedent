"""Tests for migration 036 (task 9.3) — ``decision_event.actor``,
``response_detail``/``redline_id``/``response_version_id``, the new
idempotency index, and the reviewer-only ``counterparty_pattern`` filter.

Same no-DB verification style as ``test_counterparty_view_migration.py``
(migration 032): the SQL text is checked by construction, plus an offline
``alembic upgrade head --sql`` smoke check.
"""

from __future__ import annotations

import importlib.util
import inspect
import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

MODULE_PATH = (
    Path(__file__).resolve().parents[2]
    / "migrations"
    / "versions"
    / "036_decision_event_actor_and_response.py"
)

_spec = importlib.util.spec_from_file_location("migration_036", MODULE_PATH)
assert _spec is not None and _spec.loader is not None
migration_036 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migration_036)


def _run_upgrade(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    op = MagicMock()
    monkeypatch.setattr(migration_036, "op", op)
    migration_036.upgrade()
    return op


def _run_downgrade(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    op = MagicMock()
    monkeypatch.setattr(migration_036, "op", op)
    migration_036.downgrade()
    return op


# ---------------------------------------------------------------------------
# New view SQL — reviewer-only filter, otherwise byte-for-byte 032.
# ---------------------------------------------------------------------------


def test_new_view_filters_actor_reviewer() -> None:
    sql = migration_036._NEW_VIEW_SQL
    assert "WHERE actor = 'reviewer'" in sql


def test_new_view_otherwise_matches_migration_032_shape() -> None:
    """Same decided_count/accept_rate/last_closed_text formulas as 032 — this
    migration only adds the actor filter, not a new semantics change."""
    sql = migration_036._NEW_VIEW_SQL
    assert "decided_count" in sql
    assert (
        "NULLIF(count(*) FILTER (WHERE outcome IN ('accepted','rejected','countered')), 0)" in sql
    )
    assert "ORDER BY created_at DESC, id DESC" in sql
    assert "GROUP BY counterparty_id, clause_type" in sql


def test_old_view_sql_has_no_actor_filter() -> None:
    """Downgrade must restore migration 032's exact view (pre-`actor`)."""
    sql = migration_036._OLD_VIEW_SQL
    assert "actor" not in sql


def test_upgrade_drops_then_recreates_view() -> None:
    src = inspect.getsource(migration_036.upgrade)
    assert "_DROP_VIEW_SQL" in src
    assert "_NEW_VIEW_SQL" in src
    assert src.index("_DROP_VIEW_SQL") < src.index("_NEW_VIEW_SQL")


def test_downgrade_restores_old_view() -> None:
    src = inspect.getsource(migration_036.downgrade)
    assert "_OLD_VIEW_SQL" in src


# ---------------------------------------------------------------------------
# upgrade()/downgrade() call sequence
# ---------------------------------------------------------------------------


def test_upgrade_adds_all_four_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    added = {c.args[1].name for c in op.add_column.call_args_list}
    assert added == {"actor", "response_detail", "redline_id", "response_version_id"}


def test_upgrade_creates_actor_check_constraint(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    op.create_check_constraint.assert_called_once()
    args = op.create_check_constraint.call_args.args
    assert args[0] == "ck_decision_event_actor"
    assert "reviewer" in args[2] and "counterparty" in args[2]


def test_upgrade_creates_both_foreign_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    fk_names = {c.args[0] for c in op.create_foreign_key.call_args_list}
    assert fk_names == {"fk_decision_event_redline", "fk_decision_event_response_version"}


def test_upgrade_creates_partial_unique_index(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    op.create_index.assert_called_once()
    call = op.create_index.call_args
    assert call.args[0] == "uq_decision_event_redline_response_version"
    assert call.kwargs.get("unique") is True
    assert "redline_id IS NOT NULL" in str(call.kwargs.get("postgresql_where"))


def test_downgrade_drops_in_reverse_order(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_downgrade(monkeypatch)
    dropped_columns = [c.args[1] for c in op.drop_column.call_args_list]
    assert dropped_columns == [
        "response_version_id",
        "redline_id",
        "response_detail",
        "actor",
    ]


# ---------------------------------------------------------------------------
# Revision chain
# ---------------------------------------------------------------------------


def test_revision_chain_follows_task_95_head() -> None:
    """Migration order (task 9.5: M10 follows M9/035) — verified via
    `alembic heads` before writing this migration."""
    assert migration_036.down_revision == "70e211929313"
    assert migration_036.revision == "4f8a2d6c91be"
    assert migration_036.branch_labels is None
    assert migration_036.depends_on is None


# ---------------------------------------------------------------------------
# Offline SQL smoke check
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    subprocess.run(["which", "uv"], capture_output=True).returncode != 0,
    reason="uv not available in this environment",
)
def test_alembic_offline_sql_generates() -> None:
    backend_dir = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        ["uv", "run", "alembic", "upgrade", "head", "--sql"],
        cwd=backend_dir,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "DATABASE_URL": "postgresql://dead:dead@127.0.0.1:1/dead",
        },
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "counterparty_pattern" in result.stdout
    assert "WHERE actor = 'reviewer'" in result.stdout


@pytest.mark.skipif(
    subprocess.run(["which", "uv"], capture_output=True).returncode != 0,
    reason="uv not available in this environment",
)
def test_alembic_single_head() -> None:
    backend_dir = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        ["uv", "run", "alembic", "heads"],
        cwd=backend_dir,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "DATABASE_URL": "postgresql://dead:dead@127.0.0.1:1/dead",
        },
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, f"expected a single head, got: {lines}"
