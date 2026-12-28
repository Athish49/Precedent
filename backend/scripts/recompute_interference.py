#!/usr/bin/env python3
"""Recompute ``interference_detected`` for existing ``redline`` rows with the
fixed, offset-rebasing ``render()`` (task 2.1), and compare against the old
(pre-fix) value already stored in ``redline.rationale`` and against the
Nov 18 verification baseline of 77/111 (plan `redlining&suggestion_plan.md`
P1-A "Then measure, without the LLM").

This is read-only, by construction:

* The DSN is taken **only** from the command line (``sys.argv``), never from
  ``Settings``/``.env``. This module imports nothing from ``app.core.config``
  or ``app.db.session``.
* The transaction is put into ``SET TRANSACTION READ ONLY`` before any other
  statement, and the connection is always rolled back, never committed.
* The SQL is hand-written with an explicit column list restricted to the
  columns that exist as of migration 019 (``redline.clause_id``,
  ``redline.flag_id``, ``redline.replacement_text``, ``redline.rationale``,
  ``flag.char_start``/``char_end``, ``flag.clause_id``, ``clause.char_start``,
  ``clause.text``), not the ORM models, which include later columns.

Usage (from ``backend/``)::

    uv run python -m scripts.recompute_interference "<dsn>" --schema precedent

The owner runs this; this script is written and unit-tested here but never
executed against any database (live or otherwise) by the implementing agent.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field

from app.core.namespace import redact_connection_details
from app.schemas.analysis import FlagDTO
from app.services.redline.render import render

# The project's default Postgres schema (see app/core/config.py's
# `project_namespace`/`db_schema` default). Hardcoded here, not read from
# Settings, because this script must never read .env for anything.
DEFAULT_SCHEMA = "precedent"

BASELINE_TOTAL = 111
BASELINE_TRUE = 77

_PLACEHOLDER_UUID = uuid.UUID("00000000-0000-0000-0000-000000000000")


@dataclass
class Row:
    """One ``redline`` joined to its ``flag`` and ``clause``, as read from the DB.

    All of the flag/clause fields are optional because ``redline.flag_id`` has
    no FK and ``redline.clause_id`` is SET NULL on clause delete, so dangling
    references are possible and must show up as unanchored, not crash.
    """

    redline_id: str
    contract_id: str
    clause_id: str | None
    flag_id: str | None
    replacement_text: str
    rationale: dict | str | None
    flag_char_start: int | None
    flag_char_end: int | None
    flag_clause_id: str | None
    clause_char_start: int | None
    clause_text: str | None


@dataclass
class ContractStats:
    total: int = 0
    old_true: int = 0
    old_unknown: int = 0
    new_true: int = 0
    unanchored: int = 0
    # Rows the pre-fix code recorded as interfering that this run could not
    # measure at all (vs. genuinely cleared by the fix) -- see fail-safe
    # note on the headline rate in `format_report`.
    old_true_now_unanchored: int = 0


@dataclass
class Report:
    total: int = 0
    old_true: int = 0
    old_unknown: int = 0
    new_true: int = 0
    unanchored: int = 0
    old_true_now_unanchored: int = 0
    by_contract: dict[str, ContractStats] = field(default_factory=dict)


def _old_interference_value(rationale: dict | str | None) -> bool | None:
    """The interference flag `app/services/redline/persist.py` stored at write time.

    Returns None ("unknown") when the key is absent or not a bool, rather
    than guessing False -- a missing value must never silently count as "no
    interference" and inflate the comparison against the 77/111 baseline.
    """
    if isinstance(rationale, str):
        try:
            rationale = json.loads(rationale)
        except (TypeError, ValueError):
            return None
    if not isinstance(rationale, dict):
        return None
    value = rationale.get("interference_detected")
    return value if isinstance(value, bool) else None


def _is_anchorable(row: Row) -> bool:
    """Whether this row has everything needed to call the real `render()`.

    A row is unanchored before `render()` even runs when the clause or flag
    is missing, any required field is missing, or the flag belongs to a
    different clause than the redline does (rebasing against the wrong
    clause's `char_start` would silently skew the number).
    """
    if row.clause_id is None or row.flag_id is None:
        return False
    if row.clause_text is None or row.clause_char_start is None:
        return False
    if row.flag_char_start is None or row.flag_char_end is None:
        return False
    if row.flag_clause_id is not None and str(row.flag_clause_id) != str(row.clause_id):
        return False
    return True


def _build_flag(row: Row) -> FlagDTO:
    """A minimal FlagDTO: `render()` only reads `char_start`/`char_end`."""
    return FlagDTO(
        id=_PLACEHOLDER_UUID,
        contract_id=row.contract_id,
        clause_id=row.clause_id,
        flag_type="deviation",
        severity="low",
        source="deterministic",
        char_start=row.flag_char_start,
        char_end=row.flag_char_end,
        detail={},
        matched_rule_id=None,
        created_at=dt.datetime.now(dt.UTC),
    )


def recompute(rows: Sequence[Row]) -> Report:
    """Pure: recompute interference for *rows* with the fixed `render()`.

    Compares the stored (pre-fix) `rationale["interference_detected"]`
    against a fresh call to `app.services.redline.render.render`, which
    rebases the flag span onto the clause before diffing (task 2.1). No
    database access; `render()`'s own logic is not reimplemented here.
    """
    report = Report()

    for row in rows:
        stats = report.by_contract.setdefault(row.contract_id, ContractStats())
        report.total += 1
        stats.total += 1

        old_value = _old_interference_value(row.rationale)
        if old_value is None:
            report.old_unknown += 1
            stats.old_unknown += 1
        elif old_value:
            report.old_true += 1
            stats.old_true += 1

        if not _is_anchorable(row):
            report.unanchored += 1
            stats.unanchored += 1
            if old_value:
                report.old_true_now_unanchored += 1
                stats.old_true_now_unanchored += 1
            continue

        result = render(
            row.clause_text,
            row.replacement_text,
            _build_flag(row),
            clause_char_start=row.clause_char_start,
        )
        if result.unanchored:
            report.unanchored += 1
            stats.unanchored += 1
            if old_value:
                report.old_true_now_unanchored += 1
                stats.old_true_now_unanchored += 1
        elif result.interference_detected:
            report.new_true += 1
            stats.new_true += 1

    return report


def format_report(report: Report) -> str:
    anchored = report.total - report.unanchored
    lines = [
        f"total redlines considered: {report.total}",
        f"old interference_detected=True (stored, pre-fix): {report.old_true}",
        f"old interference_detected unknown (missing/non-bool key): {report.old_unknown}",
        f"new interference_detected=True (fixed render, task 2.1): {report.new_true}",
        f"unanchored (could not be rebased onto a clause): {report.unanchored}",
        "  of which previously stored as True (cannot tell 'fixed' from "
        f"'now unmeasurable'): {report.old_true_now_unanchored}",
    ]
    if report.total:
        lower = report.new_true / report.total
        upper = (report.new_true + report.unanchored) / report.total
        lines.append(f"new rate, lower bound (unanchored counted as False): {lower:.1%}")
        lines.append(f"new rate, upper bound (unanchored counted as True): {upper:.1%}")
        if report.unanchored:
            lines.append(
                "  -> unanchored rows are unmeasured, not confirmed clear; treat the "
                "true rate as this range, not the lower bound alone"
            )
    if anchored:
        lines.append(
            f"new rate over anchored rows only: {report.new_true}/{anchored} "
            f"({report.new_true / anchored:.1%})"
        )
    lines.append(
        f"Nov 18 baseline (indicative, pre-S2-overhaul, LLM-measured): "
        f"{BASELINE_TRUE}/{BASELINE_TOTAL} ({BASELINE_TRUE / BASELINE_TOTAL:.1%}). "
        "If these are the same underlying redlines, also compare new_true directly "
        "against old_true above rather than against this fixed 77/111 figure."
    )
    lines.append("")
    lines.append("by contract:")
    for contract_id, stats in sorted(report.by_contract.items()):
        lines.append(
            f"  {contract_id}: total={stats.total} old_true={stats.old_true} "
            f"old_unknown={stats.old_unknown} new_true={stats.new_true} "
            f"unanchored={stats.unanchored} old_true_now_unanchored="
            f"{stats.old_true_now_unanchored}"
        )
    return "\n".join(lines)


# ── CLI / DB access. `_read_rows`/`_build_query`/`_rows_from_db_tuples` are
# exercised in tests with a fake connection; `main` itself (the only thing
# that opens a real connection) is not run anywhere by this agent. ─────────


def _normalize_dsn(dsn: str) -> str:
    """Strip a SQLAlchemy driver suffix (``+psycopg``/``+asyncpg``) from the scheme.

    The owner will likely paste the app's `DATABASE_URL`, which may be in
    either form; plain `psycopg` (sync) wants a bare `postgresql://` scheme.
    """
    for suffix in ("+psycopg", "+asyncpg"):
        prefix = f"postgresql{suffix}://"
        if dsn.startswith(prefix):
            return "postgresql://" + dsn[len(prefix) :]
    return dsn


_SCHEMA_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")


def _rows_from_db_tuples(db_rows) -> list[Row]:
    """Pure: map the SELECT's fixed column order onto `Row`."""
    return [
        Row(
            redline_id=str(db_row[0]),
            contract_id=str(db_row[1]),
            clause_id=str(db_row[2]) if db_row[2] is not None else None,
            flag_id=str(db_row[3]) if db_row[3] is not None else None,
            replacement_text=db_row[4],
            rationale=db_row[5],
            flag_char_start=db_row[6],
            flag_char_end=db_row[7],
            flag_clause_id=str(db_row[8]) if db_row[8] is not None else None,
            clause_char_start=db_row[9],
            clause_text=db_row[10],
        )
        for db_row in db_rows
    ]


def _build_query(schema: str) -> str:
    """The read-only SELECT, with the schema identifier validated first.

    *schema* is checked against the same pattern `app/core/config.py` uses
    for `db_schema`/`project_namespace` before being interpolated, since
    psycopg's parameter binding does not cover identifiers (table/schema
    names). Column list is restricted to what exists at migration 019 per
    this task's spec; tables are schema-qualified because the database is
    shared across projects (see `backend/scripts/check_partition.py`).
    """
    if not _SCHEMA_PATTERN.match(schema):
        raise ValueError(f"invalid schema name: {schema!r}")
    return (
        "SELECT "
        "r.id, r.contract_id, r.clause_id, r.flag_id, "
        "r.replacement_text, r.rationale, "
        "f.char_start, f.char_end, f.clause_id, "
        "c.char_start, c.text "
        f"FROM {schema}.redline r "
        f"LEFT JOIN {schema}.flag f ON f.id = r.flag_id "
        f"LEFT JOIN {schema}.clause c ON c.id = r.clause_id"
    )


def _read_rows(conn, schema: str) -> list[Row]:
    """Read all redline/flag/clause rows inside a READ ONLY transaction.

    Confirms the transaction is read-only before any other statement, and
    always rolls back -- this connection is never used to write. Takes a
    plain DB-API-style connection/cursor so it can be exercised in tests
    with a fake, without ever opening a real connection.
    """
    with conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("SHOW transaction_read_only")
        (value,) = cur.fetchone()
        if str(value).lower() != "on":
            raise RuntimeError("database did not confirm read-only transaction")
        cur.execute(_build_query(schema))
        db_rows = cur.fetchall()
    conn.rollback()
    return _rows_from_db_tuples(db_rows)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.recompute_interference",
        description=(
            "Recompute redline interference_detected with the fixed render() "
            "and compare against the stored value and the 77/111 baseline. "
            "Read-only: opens SET TRANSACTION READ ONLY and never writes."
        ),
    )
    parser.add_argument(
        "dsn",
        help=(
            "Postgres DSN, taken only from this argument -- never from .env or "
            "Settings. Quote it (it may contain '?'/'&')."
        ),
    )
    parser.add_argument(
        "--schema",
        default=DEFAULT_SCHEMA,
        help=f"Postgres schema holding redline/flag/clause (default: {DEFAULT_SCHEMA}).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:  # pragma: no cover - needs a real DB
    args = build_parser().parse_args(argv)

    import psycopg  # noqa: PLC0415

    dsn = _normalize_dsn(args.dsn)
    try:
        with psycopg.connect(dsn, autocommit=False) as conn:
            rows = _read_rows(conn, args.schema)
    except Exception as exc:
        # Redact before printing: a driver error can quote the DSN/host/user.
        detail = redact_connection_details(str(exc), dsn).splitlines()[0]
        print(f"recompute_interference could not run: {type(exc).__name__}: {detail}"[:300])
        return 1

    report = recompute(rows)
    print(format_report(report))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
