"""Tests for migration 037 (task 9.4; plan P1-F step 2) — the finished
actor split: ``counterparty_pattern`` now filters ``actor='counterparty'``,
and the new ``reviewer_pattern`` view carries the 4.1 numbers
(``actor='reviewer'``) under its own name.

Same no-DB verification style as ``test_counterparty_view_migration.py``
(migration 032) and ``test_decision_event_actor_migration.py`` (migration
036): SQL text checked by construction, plus an offline
``alembic upgrade head --sql`` smoke check.

DEPLOYMENT-SEQUENCING CAVEAT (restated from task 9.4's report): this
migration is verified offline only (working agreement §0.5) and has never
been applied to any real database. If it is ever applied to a live DB
before task 9.3's trigger has written at least one real
``actor='counterparty'`` row there, ``counterparty_pattern`` will
correctly, but unhelpfully, come up empty for everyone until the first
real counterparty response is detected — a deployment-ordering concern for
whoever deploys this, not a defect in the migration itself.
"""

from __future__ import annotations

import importlib.util
import inspect
import os
import subprocess
from pathlib import Path

import pytest

MODULE_PATH = (
    Path(__file__).resolve().parents[2]
    / "migrations"
    / "versions"
    / "037_counterparty_pattern_actor_split.py"
)

_spec = importlib.util.spec_from_file_location("migration_037", MODULE_PATH)
assert _spec is not None and _spec.loader is not None
migration_037 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migration_037)


# ---------------------------------------------------------------------------
# counterparty_pattern — now actor='counterparty'
# ---------------------------------------------------------------------------


def test_counterparty_view_filters_actor_counterparty() -> None:
    sql = migration_037._NEW_COUNTERPARTY_VIEW_SQL
    assert "WHERE actor = 'counterparty'" in sql
    assert "CREATE VIEW" in sql and "counterparty_pattern" in sql


def test_counterparty_view_keeps_032_column_formulas() -> None:
    sql = migration_037._NEW_COUNTERPARTY_VIEW_SQL
    assert "decided_count" in sql
    assert (
        "NULLIF(count(*) FILTER (WHERE outcome IN ('accepted','rejected','countered')), 0)" in sql
    )
    assert "ORDER BY created_at DESC, id DESC" in sql
    assert "GROUP BY counterparty_id, clause_type" in sql


# ---------------------------------------------------------------------------
# reviewer_pattern — new, actor='reviewer', carries the 4.1 numbers
# ---------------------------------------------------------------------------


def test_reviewer_view_filters_actor_reviewer() -> None:
    sql = migration_037._NEW_REVIEWER_VIEW_SQL
    assert "WHERE actor = 'reviewer'" in sql
    assert "CREATE VIEW" in sql and "reviewer_pattern" in sql


def test_reviewer_view_matches_counterparty_view_shape() -> None:
    """Same column formulas on both sides of the split — only the actor
    predicate (and view name) differs."""
    counterparty_sql = migration_037._NEW_COUNTERPARTY_VIEW_SQL
    reviewer_sql = migration_037._NEW_REVIEWER_VIEW_SQL
    counterparty_body = counterparty_sql.split("FROM")[0]
    reviewer_body = reviewer_sql.split("FROM")[0]
    # The SELECT lists (decided_count/accept_rate/last_closed_text formulas)
    # are identical once the view name is stripped out.
    assert counterparty_body.replace("counterparty_pattern", "") == reviewer_body.replace(
        "reviewer_pattern", ""
    )


def test_old_view_sql_preserved_for_downgrade() -> None:
    """Downgrade must restore migration 036's exact (reviewer-only,
    pre-split) counterparty_pattern view."""
    sql = migration_037._OLD_COUNTERPARTY_VIEW_SQL
    assert "WHERE actor = 'reviewer'" in sql
    assert "counterparty_pattern" in sql


def test_upgrade_drops_counterparty_then_creates_both_views() -> None:
    src = inspect.getsource(migration_037.upgrade)
    assert src.index("_DROP_COUNTERPARTY_VIEW_SQL") < src.index("_NEW_COUNTERPARTY_VIEW_SQL")
    assert "_NEW_REVIEWER_VIEW_SQL" in src
    # reviewer_pattern is brand new -- never dropped on upgrade.
    assert "_DROP_REVIEWER_VIEW_SQL" not in src


def test_downgrade_drops_both_then_restores_old_counterparty_view() -> None:
    src = inspect.getsource(migration_037.downgrade)
    assert "_DROP_REVIEWER_VIEW_SQL" in src
    assert src.index("_DROP_COUNTERPARTY_VIEW_SQL") < src.index("_OLD_COUNTERPARTY_VIEW_SQL")


def test_revision_chain_follows_task_93_head() -> None:
    """Verified via `alembic heads` before writing this migration (working
    agreement §0.5) — down_revision must be migration 036's real head."""
    assert migration_037.down_revision == "4f8a2d6c91be"
    assert migration_037.revision == "523dd2caf6ae"
    assert migration_037.branch_labels is None
    assert migration_037.depends_on is None


# ---------------------------------------------------------------------------
# Offline SQL smoke checks
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    subprocess.run(["which", "uv"], capture_output=True).returncode != 0,
    reason="uv not available in this environment",
)
def test_alembic_offline_sql_generates() -> None:
    """`alembic upgrade head --sql` must succeed without touching a real DB
    (working agreement §0.5 verification path). Never run against a real
    database -- see this module's deployment-sequencing caveat."""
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
    assert "CREATE VIEW" in result.stdout
    assert "reviewer_pattern" in result.stdout
    assert "WHERE actor = 'counterparty'" in result.stdout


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
