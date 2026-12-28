"""Tests for migration 032 (task 4.1; plan P1-F step 1) — the fixed
``counterparty_pattern`` view.

Note on coverage: like ``test_nms_repo.py``, there is no Postgres-backed
integration fixture in this repo to run the view's SQL against a real
database. These tests verify the SQL text by construction (regex/substring
assertions on the migration module's SQL constants) plus an offline
``alembic upgrade head --sql`` smoke check that the chain compiles.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
from pathlib import Path

import pytest

MODULE_PATH = (
    Path(__file__).resolve().parents[2]
    / "migrations"
    / "versions"
    / "032_counterparty_pattern_decided_count.py"
)

_spec = importlib.util.spec_from_file_location("migration_032", MODULE_PATH)
assert _spec is not None and _spec.loader is not None
migration_032 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migration_032)


# ---------------------------------------------------------------------------
# New view SQL — decided_count denominator, accepted/countered-only
# last_closed_text, deterministic ordering.
# ---------------------------------------------------------------------------


def test_new_view_decided_count_excludes_pending() -> None:
    """decided_count only counts accepted/rejected/countered — pending events
    never enter the denominator."""
    sql = migration_032._NEW_VIEW_SQL
    assert "decided_count" in sql
    match = re.search(
        r"FILTER \(WHERE outcome IN \('accepted','rejected','countered'\)\) AS decided_count",
        sql,
    )
    assert match is not None
    assert "pending" not in sql.lower()


def test_new_view_accept_rate_denominator_is_decided_count_not_count_star() -> None:
    """accept_rate divides by decided events, not by count(*) (the Wave-3 bug)."""
    sql = migration_032._NEW_VIEW_SQL
    assert (
        "NULLIF(count(*) FILTER (WHERE outcome IN ('accepted','rejected','countered')), 0)" in sql
    )
    # The old, wrong form (`NULLIF(count(*),0)` with no FILTER) must be gone.
    assert "NULLIF(count(*),0)" not in sql


def test_new_view_last_closed_text_excludes_rejected() -> None:
    """last_closed_text is drawn only from accepted/countered events."""
    sql = migration_032._NEW_VIEW_SQL
    assert "FILTER (WHERE outcome IN ('accepted','countered') AND final_text IS NOT NULL)" in sql
    assert "'rejected'" not in sql.split("last_closed_text")[0].split("array_agg")[-1]


def test_new_view_orders_tiebreak_by_id_desc() -> None:
    """Ties on created_at break deterministically via id DESC."""
    sql = migration_032._NEW_VIEW_SQL
    assert "ORDER BY created_at DESC, id DESC" in sql


def test_new_view_keeps_counterparty_clause_type_grain() -> None:
    sql = migration_032._NEW_VIEW_SQL
    assert "GROUP BY counterparty_id, clause_type" in sql


def test_old_view_sql_preserved_for_downgrade() -> None:
    """Downgrade must restore migration 004's exact original view so a
    rollback is a true rollback."""
    sql = migration_032._OLD_VIEW_SQL
    assert "NULLIF(count(*),0)" in sql
    assert "decided_count" not in sql


def test_upgrade_drops_then_recreates_view() -> None:
    """upgrade() must DROP the old view before CREATE (CREATE OR REPLACE
    cannot change/remove a view's output columns in PostgreSQL)."""
    import inspect

    src = inspect.getsource(migration_032.upgrade)
    assert "_DROP_VIEW_SQL" in src
    assert "_NEW_VIEW_SQL" in src
    assert src.index("_DROP_VIEW_SQL") < src.index("_NEW_VIEW_SQL")


def test_downgrade_restores_old_view() -> None:
    import inspect

    src = inspect.getsource(migration_032.downgrade)
    assert "_OLD_VIEW_SQL" in src


def test_revision_chain_follows_real_head() -> None:
    """Verified via `alembic heads` before writing this migration (working
    agreement §0.5) — down_revision must be migration 031's real head."""
    assert migration_032.down_revision == "3f5a7c9e1b2d"


# ---------------------------------------------------------------------------
# Offline SQL smoke check — the chain must still compile end to end.
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    subprocess.run(["which", "uv"], capture_output=True).returncode != 0,
    reason="uv not available in this environment",
)
def test_alembic_offline_sql_generates() -> None:
    """`alembic upgrade head --sql` must succeed without touching a real DB
    (working agreement §0.5 verification path)."""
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
