"""Tests for migration 033 (task 8.6; plan U7): CHECK constraints and
partial unique indexes on ``rule_position``.

Same mocked-``alembic.op`` pattern as
``test_playbook_structure_migration.py`` / ``test_exception_migration.py``:
``upgrade()``/``downgrade()`` run against a ``MagicMock`` standing in for
``op``, so no database connection is needed. This project never applies
migrations to a live database (working agreement §0.5); correctness of the
generated SQL is instead verified by reading ``alembic upgrade head --sql``
output by hand (see this task's report).
"""

from __future__ import annotations

import importlib
from types import ModuleType
from unittest.mock import MagicMock

import pytest

_HEAD_REVISION = "7d2f4a9c6e1b"


def _module() -> ModuleType:
    return importlib.import_module("migrations.versions.033_rule_position_constraints")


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


def test_revision_chains_onto_real_current_head() -> None:
    m = _module()
    assert m.down_revision == _HEAD_REVISION
    assert m.revision != _HEAD_REVISION
    assert m.branch_labels is None
    assert m.depends_on is None


def test_upgrade_adds_kind_and_zone_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    calls = {c.args[0]: c.args[2] for c in op.create_check_constraint.call_args_list}
    assert calls["ck_rule_position_kind"] == (
        "kind IN ('preferred', 'fallback', 'acceptable_variant')"
    )
    assert calls["ck_rule_position_zone"] == "zone IN ('green', 'yellow', 'red')"
    for c in op.create_check_constraint.call_args_list:
        assert c.args[1] == "rule_position"


def test_upgrade_adds_both_partial_unique_indexes(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_upgrade(monkeypatch)
    by_name = {c.args[0]: c for c in op.create_index.call_args_list}

    preferred = by_name["ux_rule_position_one_preferred_per_rule"]
    assert preferred.args[1] == "rule_position"
    assert preferred.args[2] == ["rule_id"]
    assert preferred.kwargs["unique"] is True
    assert str(preferred.kwargs["postgresql_where"]) == "kind = 'preferred'"

    rung = by_name["ux_rule_position_one_per_rung"]
    assert rung.args[1] == "rule_position"
    assert rung.args[2] == ["rule_id", "rung"]
    assert rung.kwargs["unique"] is True
    assert str(rung.kwargs["postgresql_where"]) == "rung IS NOT NULL"


def test_downgrade_reverses_in_opposite_order(monkeypatch: pytest.MonkeyPatch) -> None:
    op = _run_downgrade(monkeypatch)
    dropped_indexes = [c.args[0] for c in op.drop_index.call_args_list]
    dropped_checks = [c.args[0] for c in op.drop_constraint.call_args_list]
    assert dropped_indexes == [
        "ux_rule_position_one_per_rung",
        "ux_rule_position_one_preferred_per_rule",
    ]
    assert dropped_checks == ["ck_rule_position_zone", "ck_rule_position_kind"]
    for c in op.drop_constraint.call_args_list:
        assert c.args[1] == "rule_position"
        assert c.kwargs["type_"] == "check"
