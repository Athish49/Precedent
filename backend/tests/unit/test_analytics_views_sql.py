"""Tests for the hand-written view SQL in migrations 004, 009 and 018
(T-084; doc_proc task 3.6).

The views live in the project schema. The schema name comes from settings and
is written into every statement; nothing relies on the search path.

Migration 009 created the five analytics views against the original, untyped
``contract_metadata`` columns. Migration 018 (doc_proc task 3.6)
``CREATE OR REPLACE``s the same views to read the typed projection columns
added by migration 017 instead. ``db/views.sql`` is kept in step with 018,
the current state of the views, not 009.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

import pytest

from app.core.config import get_settings

_BACKEND = Path(__file__).resolve().parents[2]
_VIEWS_SQL = _BACKEND / "db" / "views.sql"

_TABLES = (
    "alert",
    "analysis_run",
    "contract",
    "contract_metadata",
    "decision_event",
    "flag",
    "obligation",
    "party",
    "redline",
    "risk_score",
    "rule_position",
)
# A bare table name directly after FROM / JOIN, i.e. not schema-qualified.
_UNQUALIFIED_TABLE = re.compile(rf"\b(?:FROM|JOIN)\s+(?:{'|'.join(_TABLES)})\b")


def _m009() -> ModuleType:
    return importlib.import_module("migrations.versions.009_analytics_views")


def _m004() -> ModuleType:
    return importlib.import_module("migrations.versions.004_nms_tables")


def _m018() -> ModuleType:
    return importlib.import_module("migrations.versions.018_doc_proc_analytics_views")


def _m021() -> ModuleType:
    return importlib.import_module("migrations.versions.021_analysis_run_constraints")


def _normalise(sql: str) -> str:
    return " ".join(sql.split()).rstrip(";").strip()


def _executed(module: ModuleType, direction: str, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Run upgrade/downgrade against a mocked ``op`` and return the raw SQL."""
    op = MagicMock()
    monkeypatch.setattr(module, "op", op)
    getattr(module, direction)()
    return [call.args[0] for call in op.execute.call_args_list]


def test_revision() -> None:
    m = _m009()
    assert m.revision == "i9j0k1l2m3n4"
    assert m.down_revision == "h8i9j0k1l2m3"


def test_revision_004_unchanged() -> None:
    m = _m004()
    assert m.revision == "d4e5f6a7b8c9"
    assert m.down_revision == "c3d4e5f6a7b8"


def test_upgrade_and_downgrade_are_callable() -> None:
    m = _m009()
    assert callable(m.upgrade)
    assert callable(m.downgrade)


def test_branch_labels_and_depends_on_are_none() -> None:
    m = _m009()
    assert m.branch_labels is None
    assert m.depends_on is None


def test_009_upgrade_creates_views_in_the_project_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    m = _m009()
    schema = get_settings().db_schema
    statements = _executed(m, "upgrade", monkeypatch)

    assert len(statements) == len(m.VIEW_NAMES) == 5
    for sql, view in zip(statements, m.VIEW_NAMES, strict=True):
        assert _normalise(sql).startswith(f"CREATE OR REPLACE VIEW {schema}.{view} AS")
        assert not _UNQUALIFIED_TABLE.search(sql), sql
        assert f"{schema}." in sql
        assert "public" not in sql


def test_009_downgrade_drops_views_in_the_project_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    m = _m009()
    schema = get_settings().db_schema
    statements = _executed(m, "downgrade", monkeypatch)
    assert statements == [
        f"DROP VIEW IF EXISTS {schema}.{view}" for view in reversed(m.VIEW_NAMES)
    ]


def test_009_follows_the_schema_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_SCHEMA", "other_ns")
    get_settings.cache_clear()
    m = _m009()
    statements = _executed(m, "upgrade", monkeypatch) + _executed(m, "downgrade", monkeypatch)
    assert len(statements) == 10
    for sql in statements:
        assert "other_ns.v_" in sql
        assert not _UNQUALIFIED_TABLE.search(sql), sql


def test_004_view_sql_is_schema_qualified() -> None:
    m = _m004()
    # Module-level SQL: built from the settings in force when the migration
    # module was first imported.
    schema = m._SCHEMA
    assert schema != "public"
    assert _normalise(m._VIEW_SQL).startswith(f"CREATE VIEW {schema}.counterparty_pattern AS")
    assert f"FROM {schema}.decision_event" in m._VIEW_SQL
    assert not _UNQUALIFIED_TABLE.search(m._VIEW_SQL)
    assert m._DROP_VIEW_SQL == f"DROP VIEW IF EXISTS {schema}.counterparty_pattern"


def test_018_revision() -> None:
    m = _m018()
    assert m.revision == "r8s9t0u1v2w3"
    assert m.down_revision == "q7r8s9t0u1v2"


def test_018_upgrade_and_downgrade_are_callable() -> None:
    m = _m018()
    assert callable(m.upgrade)
    assert callable(m.downgrade)


def test_018_branch_labels_and_depends_on_are_none() -> None:
    m = _m018()
    assert m.branch_labels is None
    assert m.depends_on is None


def test_018_upgrade_creates_views_in_the_project_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """018 drops then creates each view (not CREATE OR REPLACE): Postgres
    rejects CREATE OR REPLACE VIEW whenever it renames/retypes a column,
    which four of these five views do. Each view therefore produces two
    statements, in order: DROP VIEW IF EXISTS, then CREATE VIEW."""
    m = _m018()
    schema = get_settings().db_schema
    statements = _executed(m, "upgrade", monkeypatch)

    assert len(statements) == len(m.VIEW_NAMES) * 2 == 10
    for i, view in enumerate(m.VIEW_NAMES):
        drop_sql, create_sql = statements[2 * i], statements[2 * i + 1]
        assert _normalise(drop_sql) == f"DROP VIEW IF EXISTS {schema}.{view}"
        assert _normalise(create_sql).startswith(f"CREATE VIEW {schema}.{view} AS")
        assert not _UNQUALIFIED_TABLE.search(create_sql), create_sql
        assert f"{schema}." in create_sql
        assert "public" not in create_sql


def test_018_upgrade_reads_typed_metadata_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    """The point of 018: no more financial_fields / liability_cap (JSON) /
    notice_period_days / payment_terms — only the typed projection columns.
    """
    m = _m018()
    statements = _executed(m, "upgrade", monkeypatch)
    combined = "\n".join(statements)
    assert "financial_fields" not in combined
    assert "milestone_dates" not in combined
    assert "cm.liability_cap," not in combined
    assert "cm.notice_period_days" not in combined
    assert "cm.payment_terms," not in combined
    assert "cm.renewal_notice_days" in combined
    assert "cm.liability_cap_amount" in combined
    assert "cm.payment_terms_days" in combined
    assert "cm.total_value_amount" in combined


def test_018_downgrade_restores_the_old_columns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Downgrade puts the views back onto the old untyped columns, which
    still exist (task 5.2 drops them)."""
    m = _m018()
    statements = _executed(m, "downgrade", monkeypatch)
    combined = "\n".join(statements)
    assert "cm.financial_fields" in combined
    assert "cm.notice_period_days" in combined
    assert "cm.liability_cap" in combined
    assert "cm.payment_terms" in combined


def test_018_follows_the_schema_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_SCHEMA", "other_ns")
    get_settings.cache_clear()
    m = _m018()
    statements = _executed(m, "upgrade", monkeypatch) + _executed(m, "downgrade", monkeypatch)
    assert len(statements) == 20
    for sql in statements:
        assert "other_ns.v_" in sql
        assert not _UNQUALIFIED_TABLE.search(sql), sql


def test_021_revision() -> None:
    m = _m021()
    assert m.revision == "u1v2w3x4y5z6"
    assert m.down_revision == "t0u1v2w3x4y5"


def test_021_upgrade_and_downgrade_are_callable() -> None:
    m = _m021()
    assert callable(m.upgrade)
    assert callable(m.downgrade)


def test_021_branch_labels_and_depends_on_are_none() -> None:
    m = _m021()
    assert m.branch_labels is None
    assert m.depends_on is None


def test_021_upgrade_rewrites_portfolio_risk_and_adds_rule_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """021's view statements are produced by ``_upgrade_views()``, called
    unconditionally (offline or online) at the end of ``upgrade()`` --
    only the row-level backfill is skipped offline."""
    m = _m021()
    monkeypatch.setattr(m.context, "is_offline_mode", lambda: True)
    schema = get_settings().db_schema
    statements = _executed(m, "upgrade", monkeypatch)

    assert len(statements) == 4
    drop_pr, create_pr, drop_ru, create_ru = statements
    assert _normalise(drop_pr) == f"DROP VIEW IF EXISTS {schema}.v_portfolio_risk"
    assert _normalise(create_pr).startswith(f"CREATE VIEW {schema}.v_portfolio_risk AS")
    assert "analysis_run" in create_pr
    assert "max_zone" in create_pr
    assert "red_count" in create_pr
    # The old ad-hoc 3/2/1 weighting is gone, replaced with scoring's real
    # geometric 9/3/1 scale (P2-M).
    assert "WHEN 'high' THEN 9" in create_pr
    assert "WHEN 'high' THEN 3" not in create_pr

    assert _normalise(drop_ru) == f"DROP VIEW IF EXISTS {schema}.v_rule_usage"
    assert _normalise(create_ru).startswith(f"CREATE VIEW {schema}.v_rule_usage AS")
    assert not _UNQUALIFIED_TABLE.search(create_pr), create_pr
    assert not _UNQUALIFIED_TABLE.search(create_ru), create_ru


def test_021_downgrade_restores_018_portfolio_risk_and_drops_rule_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    m = _m021()
    schema = get_settings().db_schema
    statements = _executed(m, "downgrade", monkeypatch)

    drop_ru, drop_pr, create_pr = statements[0], statements[1], statements[2]
    assert _normalise(drop_ru) == f"DROP VIEW IF EXISTS {schema}.v_rule_usage"
    assert _normalise(drop_pr) == f"DROP VIEW IF EXISTS {schema}.v_portfolio_risk"
    # Restores 018's exact definition: old 3/2/1 weighting, no analysis_run.
    assert "WHEN 'high' THEN 3" in create_pr
    assert "analysis_run" not in create_pr
    assert "max_zone" not in create_pr


def test_views_sql_reference_file_matches_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    """``db/views.sql`` is the readable copy of each view's current
    definition. ``v_contract_intelligence``, ``v_contract_value``,
    ``v_tabular_review`` and ``v_renewal_dashboard`` still come from
    migration 018; ``v_portfolio_risk`` was rewritten, and ``v_rule_usage``
    was added, by migration 021 (task 4.5)."""
    m018 = _m018()
    m021 = _m021()
    schema = get_settings().db_schema

    def squash(sql: str) -> str:
        # Layout differs between the two copies; compare ignoring whitespace.
        return "".join(sql.split()).rstrip(";")

    statements_018 = [squash(sql) for sql in _executed(m018, "upgrade", monkeypatch)]
    # m021's upgrade() checks context.is_offline_mode() before backfilling
    # (it must skip the backfill offline, same pattern as migration 020).
    monkeypatch.setattr(m021.context, "is_offline_mode", lambda: True)
    statements_021 = [squash(sql) for sql in _executed(m021, "upgrade", monkeypatch)]
    # m018 pairs are (drop, create) per view, in VIEW_NAMES order:
    # contract_intelligence, portfolio_risk, contract_value, tabular_review,
    # renewal_dashboard. Only portfolio_risk (pair index 1) is superseded.
    # m021's _upgrade_views() emits exactly 4 op.execute calls, in order:
    # drop/create v_portfolio_risk, drop/create v_rule_usage.
    from_migration = (
        statements_018[0:2]  # v_contract_intelligence
        + statements_021[0:2]  # v_portfolio_risk (021's version)
        + statements_018[4:6]  # v_contract_value
        + statements_018[6:8]  # v_tabular_review
        + statements_018[8:10]  # v_renewal_dashboard
        + statements_021[2:4]  # v_rule_usage (new)
    )

    text = _VIEWS_SQL.read_text(encoding="utf-8")
    # The file never names the schema; it uses the psql variable :"schema".
    assert f"{schema}." not in text
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))
    from_file = [
        squash(stmt.replace(':"schema"', schema)) for stmt in code.split(";") if stmt.strip()
    ]
    assert from_file == from_migration
