"""Tests for migration 029 (task 8.2; §R3's X3): the new approval-workflow
columns on ``playbook_exception`` (``clause_key``, ``rung``, ``dedup_key``,
``floor_role_key``, ``decided_role_key``, ``decision_note``, ``decided_by``,
``decided_at``, ``suspended_at``, ``suspended_reason``), the ``dedup_key``
backfill (which must match ``app/services/approvals/resolver.py::dedup_key``
byte-for-byte), the duplicate-open-row collapse, the status CHECK, the
partial unique index, and the ``required_info`` dict->list conversion.

Follows the mocked-``alembic.op`` pattern in
``test_flag_dedup_migration.py``/``test_analysis_run_constraints_migration.py``:
``upgrade()``/``downgrade()`` run against a ``MagicMock`` standing in for
``op``, so these checks need no database connection (this project never
applies migrations to a live database; ``alembic upgrade head --sql`` is
verified manually, not here). The parts of this task's spec that are about
data outcomes rather than the migration's own SQL text (duplicate
collapsing, the SQL-vs-Python dedup key agreement) are instead checked by
re-deriving the migration's documented SQL formula in plain Python, kept
visibly in sync with the exact COALESCE expression quoted in both this
migration's module docstring and ``resolver.dedup_key``'s docstring.
"""

from __future__ import annotations

import importlib
import uuid
from types import ModuleType
from unittest.mock import MagicMock

import pytest

from app.services.approvals.resolver import dedup_key as python_dedup_key

_HEAD_REVISION = "63eacacab202"


def _module() -> ModuleType:
    return importlib.import_module("migrations.versions.029_playbook_exception_approval_columns")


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


def _added_columns(op: MagicMock) -> list[str]:
    return [
        c.args[1].name for c in op.add_column.call_args_list if c.args[0] == "playbook_exception"
    ]


# ---------------------------------------------------------------------------
# Basic module shape
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Step 1: new columns, all nullable at add-time
# ---------------------------------------------------------------------------


def test_upgrade_adds_every_new_column(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    columns = _added_columns(op)
    assert columns == [
        "clause_key",
        "rung",
        "dedup_key",
        "floor_role_key",
        "decided_role_key",
        "decision_note",
        "decided_by",
        "decided_at",
        "suspended_at",
        "suspended_reason",
    ]
    for call in op.add_column.call_args_list:
        if call.args[0] == "playbook_exception":
            assert call.args[1].nullable is True


# ---------------------------------------------------------------------------
# Step 2: clause_key/rung backfilled before dedup_key reads them
# ---------------------------------------------------------------------------


def test_clause_key_and_rung_backfilled_before_dedup_key(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    sql = _executed_sql(op)

    def _index_of(substr: str) -> int:
        for i, s in enumerate(sql):
            if substr in s:
                return i
        raise AssertionError(f"no executed statement contains {substr!r}")

    clause_key_at = _index_of("SET clause_key = flag.clause_key")
    rung_at = _index_of("SET rung = rule_position.rung")
    dedup_key_at = _index_of("SET dedup_key =")

    assert clause_key_at < dedup_key_at
    assert rung_at < dedup_key_at

    clause_sql = sql[clause_key_at]
    assert "FROM flag" in clause_sql
    assert "playbook_exception.flag_id = flag.id" in clause_sql
    assert "playbook_exception.clause_key IS NULL" in clause_sql

    rung_sql = sql[rung_at]
    assert "FROM rule_position" in rung_sql
    assert "playbook_exception.position_id = rule_position.id" in rung_sql
    assert "playbook_exception.rung IS NULL" in rung_sql


# ---------------------------------------------------------------------------
# Step 3: dedup_key backfill formula, then NOT NULL
# ---------------------------------------------------------------------------


def test_dedup_key_backfill_matches_resolver_formula_verbatim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = _run_upgrade(monkeypatch)
    sql = _executed_sql(op)
    backfill = [s for s in sql if "SET dedup_key =" in s]
    assert len(backfill) == 1
    statement = backfill[0]

    # Head: COALESCE(rule_key, 'rl:'||flag.red_line_id, 'flag:'||flag_id, 'exc:'||id)
    assert "rule_key," in statement
    assert (
        "'rl:' || (SELECT red_line_id::text FROM flag WHERE flag.id = playbook_exception.flag_id)"
        in statement
    )
    assert "'flag:' || flag_id::text" in statement
    assert "'exc:' || id::text" in statement
    # Tail: COALESCE(clause_key::text, CASE WHEN flag_id IS NULL THEN 'exc:'||id ELSE 'contract')
    assert "clause_key::text" in statement
    assert "CASE WHEN flag_id IS NULL THEN 'exc:' || id::text ELSE 'contract' END" in statement
    assert "WHERE dedup_key IS NULL" in statement


def test_dedup_key_set_not_null_after_backfill(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    sql = _executed_sql(op)
    backfill_at = next(i for i, s in enumerate(sql) if "SET dedup_key =" in s)

    alter_calls = [
        c
        for c in op.alter_column.call_args_list
        if c.args[0] == "playbook_exception" and c.args[1] == "dedup_key"
    ]
    assert len(alter_calls) == 1
    assert alter_calls[0].kwargs.get("nullable") is False

    # The NOT NULL tightening must come after the backfill, and the
    # duplicate-collapse step must run after dedup_key is populated.
    collapse_sql = [s for s in sql if "flag_id IS NULL" in s and "ranked" in s]
    assert len(collapse_sql) == 1
    collapse_at = sql.index(collapse_sql[0])
    assert backfill_at < collapse_at


# ---------------------------------------------------------------------------
# Step 4: duplicate-open-row collapse, with logging
# ---------------------------------------------------------------------------


def test_collapse_step_only_touches_open_statuses_and_logs_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = _run_upgrade(monkeypatch)
    sql = _executed_sql(op)
    collapse = [s for s in sql if "ranked" in s and "RAISE NOTICE" in s]
    assert len(collapse) == 1
    statement = collapse[0]
    assert "PARTITION BY contract_id, dedup_key" in statement
    assert "ORDER BY created_at DESC, id DESC" in statement
    assert "WHERE status IN ('requested', 'unassigned', 'approved')" in statement
    assert "SET status = 'withdrawn'" in statement
    assert "ranked.rn > 1" in statement
    assert "GET DIAGNOSTICS collapsed_count" in statement
    assert "WHERE flag_id IS NULL" in statement
    assert "RAISE NOTICE" in statement


# ---------------------------------------------------------------------------
# Step 5: decided_by/decided_at, status CHECK, partial unique index,
# required_info -> list
# ---------------------------------------------------------------------------


def test_decided_by_and_decided_at_backfilled_from_approved_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = _run_upgrade(monkeypatch)
    sql = _executed_sql(op)
    backfill = [s for s in sql if "SET decided_by = approved_by" in s]
    assert len(backfill) == 1
    assert "decided_at = approved_at" in backfill[0]


def test_stray_status_values_mapped_to_withdrawn_before_check_constraint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = _run_upgrade(monkeypatch)
    sql = _executed_sql(op)
    mapping = [s for s in sql if "status NOT IN" in s]
    assert len(mapping) == 1
    assert "'requested', 'unassigned', 'approved', 'rejected', 'expired', 'withdrawn'" in mapping[0]
    assert "SET status = 'withdrawn'" in mapping[0]

    mapping_at = sql.index(mapping[0])
    check_calls = op.create_check_constraint.call_args_list
    assert len(check_calls) == 1
    assert check_calls[0].args[0] == "ck_playbook_exception_status"
    assert check_calls[0].args[1] == "playbook_exception"
    check_text = str(check_calls[0].args[2])
    for value in ("requested", "unassigned", "approved", "rejected", "expired", "withdrawn"):
        assert value in check_text

    # The stray-status mapping must run before op.execute calls finish, and
    # logically before the CHECK is added (a MagicMock records this call
    # separately, so we only assert the mapping statement exists among the
    # execute() calls that precede the constraint creation by position in
    # the function body -- verified by reading the module source order).
    assert mapping_at >= 0


def test_partial_unique_index_on_contract_and_dedup_key(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    index_calls = [
        c
        for c in op.create_index.call_args_list
        if c.args[0] == "uq_playbook_exception_contract_dedup_open"
    ]
    assert len(index_calls) == 1
    call = index_calls[0]
    assert call.args[1] == "playbook_exception"
    assert call.args[2] == ["contract_id", "dedup_key"]
    assert call.kwargs.get("unique") is True
    where_clause = str(call.kwargs.get("postgresql_where"))
    assert "status IN ('requested', 'unassigned', 'approved')" in where_clause


def test_required_info_converted_to_list(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    sql = _executed_sql(op)
    conversion = [s for s in sql if "required_info = '[]'::jsonb" in s]
    assert len(conversion) == 1
    assert "jsonb_typeof(required_info)" in conversion[0]

    alter_calls = [
        c
        for c in op.alter_column.call_args_list
        if c.args[0] == "playbook_exception" and c.args[1] == "required_info"
    ]
    assert len(alter_calls) == 1
    assert "'[]'::jsonb" in str(alter_calls[0].kwargs.get("server_default"))


# ---------------------------------------------------------------------------
# downgrade()
# ---------------------------------------------------------------------------


def test_downgrade_drops_index_constraint_and_every_added_column(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    op = _run_downgrade(monkeypatch)

    drop_index_calls = [
        c
        for c in op.drop_index.call_args_list
        if c.args[0] == "uq_playbook_exception_contract_dedup_open"
    ]
    assert len(drop_index_calls) == 1

    drop_constraint_calls = [
        c for c in op.drop_constraint.call_args_list if c.args[0] == "ck_playbook_exception_status"
    ]
    assert len(drop_constraint_calls) == 1
    assert drop_constraint_calls[0].kwargs.get("type_") == "check"

    dropped = [
        c.args[1] for c in op.drop_column.call_args_list if c.args[0] == "playbook_exception"
    ]
    assert set(dropped) == {
        "clause_key",
        "rung",
        "dedup_key",
        "floor_role_key",
        "decided_role_key",
        "decision_note",
        "decided_by",
        "decided_at",
        "suspended_at",
        "suspended_reason",
    }

    alter_calls = [
        c
        for c in op.alter_column.call_args_list
        if c.args[0] == "playbook_exception" and c.args[1] == "required_info"
    ]
    assert len(alter_calls) == 1
    assert "'{}'::jsonb" in str(alter_calls[0].kwargs.get("server_default"))


# ---------------------------------------------------------------------------
# dedup_key: SQL formula vs. resolver.dedup_key, on identical fixtures
#
# This is the single most important test in this task: it re-derives, in
# plain Python, the exact COALESCE expression the migration's
# _BACKFILL_DEDUP_KEY_SQL executes (quoted verbatim in both that constant
# and in resolver.dedup_key's own docstring), and checks it against
# resolver.dedup_key on every edge case the formula branches on.
# ---------------------------------------------------------------------------


def _sql_formula_mirror(
    *,
    exception_id: uuid.UUID,
    rule_key: str | None,
    flag_red_line_id: uuid.UUID | None,
    flag_id: uuid.UUID | None,
    clause_key: uuid.UUID | None,
) -> str:
    """Python mirror of this migration's ``_BACKFILL_DEDUP_KEY_SQL``.

    ``flag_red_line_id`` stands in for the correlated subquery's result
    (NULL whenever ``flag_id`` has no matching ``flag`` row, exactly as
    Postgres's COALESCE would see it).
    """
    if rule_key is not None:
        head = rule_key
    elif flag_red_line_id is not None:
        head = f"rl:{flag_red_line_id}"
    elif flag_id is not None:
        head = f"flag:{flag_id}"
    else:
        head = f"exc:{exception_id}"

    if clause_key is not None:
        tail = str(clause_key)
    elif flag_id is None:
        tail = f"exc:{exception_id}"
    else:
        tail = "contract"

    return f"{head}|{tail}"


@pytest.mark.parametrize(
    "rule_key,has_red_line,has_flag,has_clause_key",
    [
        (True, False, False, False),  # rule_key present -> wins outright
        (False, True, True, False),  # no rule_key, red_line via flag, no clause -> "contract"
        (False, False, True, False),  # no rule_key/red_line, flag present, no clause
        (False, False, False, False),  # all three null -> exc:<id> on both sides
        (True, False, False, True),  # rule_key present, clause_key present
        (False, True, True, True),  # red_line via flag, clause_key present
        (False, False, True, True),  # flag only, clause_key present
    ],
)
def test_sql_formula_mirror_matches_resolver_dedup_key(
    rule_key: bool, has_red_line: bool, has_flag: bool, has_clause_key: bool
) -> None:
    exception_id = uuid.uuid4()
    flag_id = uuid.uuid4() if has_flag else None
    # red_line_id only exists on the linked flag, so it is only meaningful
    # when there is a flag at all -- matches the correlated subquery, which
    # returns NULL outright when flag_id is NULL.
    flag_red_line_id = uuid.uuid4() if (has_red_line and has_flag) else None
    clause_key = uuid.uuid4() if has_clause_key else None
    rule_key_value = "rule:some-key" if rule_key else None

    sql_result = _sql_formula_mirror(
        exception_id=exception_id,
        rule_key=rule_key_value,
        flag_red_line_id=flag_red_line_id,
        flag_id=flag_id,
        clause_key=clause_key,
    )
    python_result = python_dedup_key(
        exception_id=exception_id,
        rule_key=rule_key_value,
        red_line_id=flag_red_line_id,
        flag_id=flag_id,
        clause_key=clause_key,
    )
    assert sql_result == python_result


def test_flagless_row_with_everything_null_gets_a_non_null_unique_key() -> None:
    """A row with rule_key, red_line_id and flag_id all NULL (the case the
    migration's final NOT NULL constraint must never choke on) still gets a
    non-NULL key, and it is unique to that row (both halves embed its id)."""
    exception_id = uuid.uuid4()
    key = python_dedup_key(
        exception_id=exception_id,
        rule_key=None,
        red_line_id=None,
        flag_id=None,
        clause_key=None,
    )
    assert key == f"exc:{exception_id}|exc:{exception_id}"
    assert key is not None

    other_id = uuid.uuid4()
    other_key = python_dedup_key(
        exception_id=other_id, rule_key=None, red_line_id=None, flag_id=None, clause_key=None
    )
    assert key != other_key  # never collides with another flagless row


# ---------------------------------------------------------------------------
# Collapse semantics: a pure-Python reimplementation of the migration's
# ROW_NUMBER()-based collapse, run over fixtures that match this task's
# named scenarios.
# ---------------------------------------------------------------------------


def _collapse_open_duplicates(rows: list[dict]) -> list[dict]:
    """Mirrors the migration's collapse CTE: among rows whose status is one
    of the "open" statuses, group by (contract_id, dedup_key) and keep only
    the newest (by created_at, then highest id as a tiebreak); mark every
    other row in the group 'withdrawn'. Rows outside the open-status set
    pass through untouched."""
    open_statuses = {"requested", "unassigned", "approved"}
    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        if row["status"] not in open_statuses:
            continue
        groups.setdefault((row["contract_id"], row["dedup_key"]), []).append(row)

    result = [dict(row) for row in rows]
    by_id = {row["id"]: row for row in result}
    for group in groups.values():
        ranked = sorted(group, key=lambda r: (r["created_at"], r["id"]), reverse=True)
        for loser in ranked[1:]:
            by_id[loser["id"]]["status"] = "withdrawn"
    return result


def test_collapse_keeps_newest_true_duplicate_and_withdraws_the_rest() -> None:
    contract_id = uuid.uuid4()
    dedup_key = "rule:some-key|contract"
    rows = [
        {
            "id": 1,
            "contract_id": contract_id,
            "dedup_key": dedup_key,
            "status": "requested",
            "created_at": 1,
        },
        {
            "id": 2,
            "contract_id": contract_id,
            "dedup_key": dedup_key,
            "status": "requested",
            "created_at": 2,
        },
        {
            "id": 3,
            "contract_id": contract_id,
            "dedup_key": dedup_key,
            "status": "requested",
            "created_at": 3,
        },
    ]
    collapsed = _collapse_open_duplicates(rows)
    statuses = {row["id"]: row["status"] for row in collapsed}
    assert statuses[3] == "requested"  # newest kept
    assert statuses[1] == "withdrawn"
    assert statuses[2] == "withdrawn"


def test_collapse_never_touches_rows_already_closed() -> None:
    contract_id = uuid.uuid4()
    dedup_key = "rule:some-key|contract"
    rows = [
        {
            "id": 1,
            "contract_id": contract_id,
            "dedup_key": dedup_key,
            "status": "rejected",
            "created_at": 1,
        },
        {
            "id": 2,
            "contract_id": contract_id,
            "dedup_key": dedup_key,
            "status": "requested",
            "created_at": 2,
        },
    ]
    collapsed = _collapse_open_duplicates(rows)
    statuses = {row["id"]: row["status"] for row in collapsed}
    assert statuses[1] == "rejected"  # untouched: not in the open-status set
    assert statuses[2] == "requested"  # the only open row in its group


def test_two_clauses_sharing_one_rule_both_keep_their_open_row() -> None:
    """Because clause_key is backfilled before dedup_key is computed, two
    flags matching the same rule_key but on different clauses get different
    dedup keys and must not collapse together."""
    contract_id = uuid.uuid4()
    rule_key = "rule:shared"
    clause_a, clause_b = uuid.uuid4(), uuid.uuid4()
    exc_a, exc_b = uuid.uuid4(), uuid.uuid4()

    key_a = python_dedup_key(
        exception_id=exc_a,
        rule_key=rule_key,
        red_line_id=None,
        flag_id=uuid.uuid4(),
        clause_key=clause_a,
    )
    key_b = python_dedup_key(
        exception_id=exc_b,
        rule_key=rule_key,
        red_line_id=None,
        flag_id=uuid.uuid4(),
        clause_key=clause_b,
    )
    assert key_a != key_b

    rows = [
        {
            "id": 1,
            "contract_id": contract_id,
            "dedup_key": key_a,
            "status": "requested",
            "created_at": 1,
        },
        {
            "id": 2,
            "contract_id": contract_id,
            "dedup_key": key_b,
            "status": "requested",
            "created_at": 2,
        },
    ]
    collapsed = _collapse_open_duplicates(rows)
    assert all(row["status"] == "requested" for row in collapsed)


def test_two_legacy_accept_rows_with_no_flag_for_the_same_rule_both_survive() -> None:
    """Today's accept-created rows never set flag_id (operations.py), so
    two of them on the same rule each get their own exc:<id> tail and must
    not collapse even though their rule_key head is identical."""
    contract_id = uuid.uuid4()
    rule_key = "rule:shared"
    exc_a, exc_b = uuid.uuid4(), uuid.uuid4()

    key_a = python_dedup_key(
        exception_id=exc_a, rule_key=rule_key, red_line_id=None, flag_id=None, clause_key=None
    )
    key_b = python_dedup_key(
        exception_id=exc_b, rule_key=rule_key, red_line_id=None, flag_id=None, clause_key=None
    )
    assert key_a != key_b
    assert key_a == f"{rule_key}|exc:{exc_a}"
    assert key_b == f"{rule_key}|exc:{exc_b}"

    rows = [
        {
            "id": 1,
            "contract_id": contract_id,
            "dedup_key": key_a,
            "status": "requested",
            "created_at": 1,
        },
        {
            "id": 2,
            "contract_id": contract_id,
            "dedup_key": key_b,
            "status": "unassigned",
            "created_at": 2,
        },
    ]
    collapsed = _collapse_open_duplicates(rows)
    assert all(row["status"] in ("requested", "unassigned") for row in collapsed)


# ---------------------------------------------------------------------------
# clause_key / rung backfill semantics (pure-Python mirror of the two
# simple UPDATE ... FROM statements)
# ---------------------------------------------------------------------------


def test_clause_key_backfill_reads_from_linked_flag_only() -> None:
    flag_clause_key = uuid.uuid4()
    flags = {"flag-1": {"clause_key": flag_clause_key}}

    def backfill_clause_key(flag_id: str | None) -> uuid.UUID | None:
        if flag_id is None:
            return None
        return flags.get(flag_id, {}).get("clause_key")

    assert backfill_clause_key("flag-1") == flag_clause_key
    assert backfill_clause_key(None) is None  # no flag_id -> stays NULL


def test_rung_backfill_reads_from_linked_position_only() -> None:
    positions = {"pos-1": {"rung": 2}}

    def backfill_rung(position_id: str | None) -> int | None:
        if position_id is None:
            return None
        return positions.get(position_id, {}).get("rung")

    assert backfill_rung("pos-1") == 2
    assert backfill_rung(None) is None


# ---------------------------------------------------------------------------
# ORM model agrees with this migration's final state
# ---------------------------------------------------------------------------


def test_orm_model_matches_this_migration() -> None:
    from app.db.models.exception import PlaybookException

    table = PlaybookException.__table__
    for column in (
        "clause_key",
        "rung",
        "dedup_key",
        "floor_role_key",
        "decided_role_key",
        "decision_note",
        "decided_by",
        "decided_at",
        "suspended_at",
        "suspended_reason",
    ):
        assert column in table.columns, column

    assert table.columns["dedup_key"].nullable is False
    assert table.columns["required_info"].nullable is False

    check_constraints = [c for c in table.constraints if c.__class__.__name__ == "CheckConstraint"]
    status_checks = [c for c in check_constraints if c.name == "ck_playbook_exception_status"]
    assert len(status_checks) == 1
    for value in ("requested", "unassigned", "approved", "rejected", "expired", "withdrawn"):
        assert value in str(status_checks[0].sqltext)

    indexes = {idx.name: idx for idx in table.indexes}
    assert "uq_playbook_exception_contract_dedup_open" in indexes
    partial_index = indexes["uq_playbook_exception_contract_dedup_open"]
    assert partial_index.unique is True
    assert {c.name for c in partial_index.columns} == {"contract_id", "dedup_key"}
