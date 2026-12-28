"""Unit tests for scripts/recompute_interference.py (task 2.2, P1-A).

All synthetic, in-memory `Row` data -- no database connection anywhere, not
even against a dead DSN: the task forbids running this script against any
database, including during the implementing agent's own testing.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from scripts.recompute_interference import (
    BASELINE_TOTAL,
    BASELINE_TRUE,
    Row,
    _build_query,
    _read_rows,
    build_parser,
    format_report,
    recompute,
)

_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "recompute_interference.py"

CLAUSE_TEXT = "The Supplier shall deliver the goods within thirty (30) days of order."
# Clause sits at a non-zero whole-contract offset, same as test_render.py,
# so a test that forgot to rebase would be caught.
CLAUSE_CHAR_START = 5000

CONTRACT_A = "11111111-1111-1111-1111-111111111111"
CONTRACT_B = "22222222-2222-2222-2222-222222222222"
CLAUSE_1 = "33333333-3333-3333-3333-333333333333"
FLAG_1 = "44444444-4444-4444-4444-444444444444"


def _row(**overrides) -> Row:
    base = {
        "redline_id": "r1",
        "contract_id": CONTRACT_A,
        "clause_id": CLAUSE_1,
        "flag_id": FLAG_1,
        "replacement_text": CLAUSE_TEXT,
        "rationale": {"interference_detected": True},
        "flag_char_start": CLAUSE_CHAR_START + 4,  # "Supplier" inside the clause
        "flag_char_end": CLAUSE_CHAR_START + 12,
        "flag_clause_id": CLAUSE_1,
        "clause_char_start": CLAUSE_CHAR_START,
        "clause_text": CLAUSE_TEXT,
    }
    base.update(overrides)
    return Row(**base)


def test_fix_flips_interference_from_true_to_false():
    # Edit strictly inside the flagged span ("Supplier" -> "Vendor"), but the
    # old (pre-2.1) stored value was True because it never rebased the flag's
    # whole-contract offset onto the clause.
    row = _row(
        replacement_text=CLAUSE_TEXT.replace("Supplier", "Vendor"),
        rationale={"interference_detected": True},
    )
    report = recompute([row])
    assert report.total == 1
    assert report.old_true == 1
    assert report.new_true == 0
    assert report.unanchored == 0


def test_stays_interference_detected_true():
    # Edit outside the flagged span (changes "thirty (30) days" instead of
    # "Supplier"): genuinely interferes under both old and new logic.
    row = _row(
        replacement_text=CLAUSE_TEXT.replace("thirty (30) days", "sixty (60) days"),
        rationale={"interference_detected": True},
    )
    report = recompute([row])
    assert report.old_true == 1
    assert report.new_true == 1
    assert report.unanchored == 0


def test_unanchored_when_flag_offsets_missing():
    row = _row(flag_char_start=None, flag_char_end=None)
    report = recompute([row])
    assert report.unanchored == 1
    assert report.new_true == 0


def test_unanchored_when_clause_missing():
    row = _row(clause_id=None, clause_text=None, clause_char_start=None)
    report = recompute([row])
    assert report.unanchored == 1


def test_unanchored_when_flag_belongs_to_different_clause():
    row = _row(flag_clause_id="99999999-9999-9999-9999-999999999999")
    report = recompute([row])
    assert report.unanchored == 1


def test_unanchored_when_span_out_of_clause_bounds():
    # Flag span starts before the clause's own char_start: render() itself
    # reports this as unanchored once rebased offsets go negative.
    row = _row(flag_char_start=10, flag_char_end=20)
    report = recompute([row])
    assert report.unanchored == 1
    assert report.new_true == 0


def test_old_value_missing_counts_as_unknown_not_false():
    row = _row(rationale={})
    report = recompute([row])
    assert report.old_true == 0
    assert report.old_unknown == 1


def test_old_value_from_json_string_rationale():
    row = _row(rationale='{"interference_detected": true}')
    report = recompute([row])
    assert report.old_true == 1
    assert report.old_unknown == 0


def test_by_contract_aggregation():
    rows = [
        _row(
            redline_id="r1",
            contract_id=CONTRACT_A,
            replacement_text=CLAUSE_TEXT.replace("thirty (30) days", "sixty (60) days"),
            rationale={"interference_detected": True},
        ),
        _row(
            redline_id="r2",
            contract_id=CONTRACT_B,
            replacement_text=CLAUSE_TEXT.replace("Supplier", "Vendor"),
            rationale={"interference_detected": True},
        ),
    ]
    report = recompute(rows)
    assert report.total == 2
    assert set(report.by_contract) == {CONTRACT_A, CONTRACT_B}
    assert report.by_contract[CONTRACT_A].new_true == 1
    assert report.by_contract[CONTRACT_B].new_true == 0
    assert report.by_contract[CONTRACT_B].old_true == 1


def test_format_report_includes_baseline_and_counts():
    report = recompute([_row()])
    text = format_report(report)
    assert f"{BASELINE_TRUE}/{BASELINE_TOTAL}" in text
    assert "total redlines considered: 1" in text
    assert "by contract:" in text


def test_old_true_now_unanchored_distinguishes_fixed_from_unmeasured():
    # Previously stored True, but the row can no longer be anchored at all
    # (clause gone) -- must not be silently counted as "fixed".
    row = _row(clause_id=None, clause_text=None, clause_char_start=None)
    report = recompute([row])
    assert report.unanchored == 1
    assert report.old_true_now_unanchored == 1


def test_build_query_rejects_invalid_schema_identifier():
    with pytest.raises(ValueError):
        _build_query("precedent; DROP TABLE redline")


def test_build_query_qualifies_tables_with_schema():
    query = _build_query("myschema")
    assert "myschema.redline" in query
    assert "myschema.flag" in query
    assert "myschema.clause" in query


class _FakeCursor:
    def __init__(self, select_rows):
        self.select_rows = select_rows
        self.statements: list[str] = []
        self._last = None

    def execute(self, sql):
        self.statements.append(sql)
        if sql.strip().upper().startswith("SHOW"):
            self._last = [("on",)]
        elif sql.strip().upper().startswith("SELECT"):
            self._last = self.select_rows
        else:
            self._last = None

    def fetchone(self):
        return self._last[0]

    def fetchall(self):
        return self._last

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class _FakeConnection:
    def __init__(self, select_rows):
        self.cursor_obj = _FakeCursor(select_rows)
        self.rolled_back = False

    def cursor(self):
        return self.cursor_obj

    def rollback(self):
        self.rolled_back = True


def test_read_rows_sets_read_only_first_and_rolls_back():
    db_row = (
        "r1",
        CONTRACT_A,
        CLAUSE_1,
        FLAG_1,
        CLAUSE_TEXT,
        {"interference_detected": True},
        CLAUSE_CHAR_START + 4,
        CLAUSE_CHAR_START + 12,
        CLAUSE_1,
        CLAUSE_CHAR_START,
        CLAUSE_TEXT,
    )
    conn = _FakeConnection([db_row])
    rows = _read_rows(conn, "precedent")

    statements = conn.cursor_obj.statements
    assert statements[0] == "SET TRANSACTION READ ONLY"
    assert statements[1] == "SHOW transaction_read_only"
    assert conn.rolled_back is True
    assert not any(
        verb in stmt.upper() for stmt in statements for verb in ("INSERT", "UPDATE", "DELETE")
    )
    assert len(rows) == 1
    assert rows[0].redline_id == "r1"
    assert rows[0].clause_char_start == CLAUSE_CHAR_START


def test_read_rows_raises_if_not_confirmed_read_only():
    class _NotReadOnlyCursor(_FakeCursor):
        def fetchone(self):
            return ("off",)

    class _NotReadOnlyConnection(_FakeConnection):
        def __init__(self):
            super().__init__([])
            self.cursor_obj = _NotReadOnlyCursor([])

    with pytest.raises(RuntimeError):
        _read_rows(_NotReadOnlyConnection(), "precedent")


def test_cli_takes_dsn_only_from_argv_not_env(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://should-not-be-used/db")
    args = build_parser().parse_args(["postgresql://example.invalid/db"])
    assert args.dsn == "postgresql://example.invalid/db"
    assert args.schema == "precedent"


def test_cli_accepts_schema_override():
    args = build_parser().parse_args(["postgresql://example.invalid/db", "--schema", "other"])
    assert args.schema == "other"


def test_script_never_reads_settings_or_env_for_its_dsn():
    """Static check: no path in this module can source the DSN from .env/Settings."""
    source = _SCRIPT_PATH.read_text()
    tree = ast.parse(source)
    forbidden_names = {"get_settings", "environ", "getenv"}
    forbidden_modules = {"app.core.config", "app.db.session"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in forbidden_modules:
            raise AssertionError(f"must not import from {node.module}")
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name not in forbidden_modules
        if isinstance(node, ast.Name) and node.id in forbidden_names:
            raise AssertionError(f"must not reference {node.id}")
        if isinstance(node, ast.Attribute) and node.attr in forbidden_names:
            raise AssertionError(f"must not reference .{node.attr}")


def test_script_never_executes_a_write_statement():
    """Static check: no INSERT/UPDATE/DELETE literal anywhere in the SQL text."""
    source = _SCRIPT_PATH.read_text().upper()
    for verb in ("INSERT INTO", "UPDATE ", "DELETE FROM", "DROP ", ".COMMIT("):
        assert verb not in source, f"found forbidden SQL verb: {verb!r}"
