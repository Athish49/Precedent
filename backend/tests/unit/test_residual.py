"""Unit tests for app.services.redline.residual (task 6.3 / N15, R7, D8).

Covers the §R7 test list directly:

- a cap rung-1 text gives a yellow residual;
- a retained breaching value ("36 months") gives red with a warning;
- a semantic-red-line rule gives `basis="partial"`;
- (the projection-level "accepted lowers it" / "proposed doesn't" tests
  live in test_redline_projection.py, against the actual read-time
  rollup -- this file is scoped to residual.py's own pure computation.)
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from app.schemas.analysis import FlagDTO
from app.schemas.playbook import RedLineResponse
from app.services.redline import residual


def _flag(**overrides) -> FlagDTO:
    from datetime import UTC, datetime

    defaults = {
        "id": uuid.uuid4(),
        "contract_id": uuid.uuid4(),
        "clause_id": uuid.uuid4(),
        "flag_type": "deviation",
        "severity": "medium",
        "source": "deterministic",
        "char_start": 0,
        "char_end": 10,
        "detail": {},
        "matched_rule_id": None,
        "created_at": datetime.now(UTC),
        "zone": "yellow",
    }
    defaults.update(overrides)
    return FlagDTO(**defaults)


def _position(zone: str = "yellow", language: str = "Liability capped at 24 months.", **kw):
    return SimpleNamespace(
        id=uuid.uuid4(),
        rung=1,
        label="Fallback 1",
        language=language,
        zone=zone,
        parameter_values=None,
        **kw,
    )


def _red_line(
    key: str, condition_type: str, condition: dict | None = None, action: str = "escalate"
):
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    return RedLineResponse(
        id=uuid.uuid4(),
        scope="rule",
        rule_id=uuid.uuid4(),
        playbook_id=None,
        key=key,
        description=f"{key} description",
        condition_type=condition_type,
        condition=condition or {},
        action=action,
        approver_role_id=None,
        rationale=None,
        created_at=now,
        updated_at=now,
    )


def _rule(
    red_lines: list | None = None,
    parameters: list | None = None,
    positions: list | None = None,
):
    return SimpleNamespace(
        id=uuid.uuid4(),
        rule_key="liability_cap",
        playbook_version_id=uuid.uuid4(),
        red_lines=red_lines or [],
        parameters=parameters or [],
        positions=positions or [],
    )


# ---------------------------------------------------------------------------
# §R7 test 1: cap rung-1 text gives a yellow residual.
# ---------------------------------------------------------------------------


def test_cap_rung1_text_gives_yellow_residual():
    rule = _rule()
    position = _position(zone="yellow", language="Liability capped at 24 months.")
    flag = _flag(zone="yellow")

    entry = residual.compute_residual(rule, position, flag, "Liability capped at 24 months.")

    assert entry is not None
    assert entry["zone"] == "yellow"
    assert entry["basis"] == "full"
    assert entry["checks"]["declared_zone"] == "yellow"


# ---------------------------------------------------------------------------
# §R7 test 2: a retained "36 months" gives red with a warning.
# ---------------------------------------------------------------------------


def test_retained_breaching_value_gives_red_with_warning():
    rule = _rule()
    # Declared green -- a rung that, taken on its own, looks fine.
    position = _position(zone="green", language="Liability capped at 12 months.")
    flag = _flag(zone="yellow")

    # The final text still contains the original breaching value verbatim.
    final_text = "Liability capped at 12 months, except that the prior 36 months term survives."

    entry = residual.compute_residual(rule, position, flag, final_text, flagged_quote="36 months")

    assert entry is not None
    assert entry["zone"] == "red"
    assert entry["checks"]["breaching_value_retained"] is True


def test_breaching_value_absent_does_not_warn():
    rule = _rule()
    position = _position(zone="green", language="Liability capped at 12 months.")
    flag = _flag(zone="yellow")
    final_text = "Liability capped at 12 months."

    entry = residual.compute_residual(rule, position, flag, final_text, flagged_quote="36 months")

    assert entry["zone"] == "green"
    assert entry["checks"]["breaching_value_retained"] is False


# ---------------------------------------------------------------------------
# §R7 test 3: a semantic-red-line rule gives basis="partial".
# ---------------------------------------------------------------------------


def test_semantic_red_line_rule_gives_partial_basis():
    rule = _rule(red_lines=[_red_line("auto_renewal", "semantic", {"test": "Does it auto-renew?"})])
    position = _position(zone="green")
    flag = _flag(zone="green")

    entry = residual.compute_residual(rule, position, flag, "Some final text.")

    assert entry["basis"] == "partial"


def test_phrase_and_regex_only_rule_gives_full_basis():
    rule = _rule(
        red_lines=[
            _red_line("auto_renewal", "phrase", {"any": ["evergreen"]}),
            _red_line("penalty", "regex", {"pattern": r"\bpenalty\b"}),
        ]
    )
    position = _position(zone="green")
    flag = _flag(zone="green")

    entry = residual.compute_residual(rule, position, flag, "Some final text.")

    assert entry["basis"] == "full"


def test_deterministic_red_line_rescan_matches_implies_red():
    rule = _rule(red_lines=[_red_line("evergreen", "phrase", {"any": ["automatically renew"]})])
    position = _position(zone="green", language="This Agreement will not automatically renew.")
    flag = _flag(zone="green")
    final_text = "This Agreement will automatically renew each year."

    entry = residual.compute_residual(rule, position, flag, final_text)

    assert entry["zone"] == "red"
    assert entry["checks"]["red_line_rescan"] == ["evergreen"]


# ---------------------------------------------------------------------------
# No rule / no baseline zone: fail-safe "no entry" rather than invented.
# ---------------------------------------------------------------------------


def test_no_rule_returns_none():
    assert residual.compute_residual(None, _position(), _flag(), "text") is None


def test_no_position_and_no_flag_zone_returns_none():
    rule = _rule()
    flag = _flag(zone=None)
    assert residual.compute_residual(rule, None, flag, "text") is None


def test_no_position_falls_back_to_flag_zone():
    rule = _rule()
    flag = _flag(zone="red")
    entry = residual.compute_residual(rule, None, flag, "text")
    assert entry["zone"] == "red"
    assert entry["checks"]["declared_zone"] == "red"


# ---------------------------------------------------------------------------
# Rung value presence check (8.7's parameter_values, then 6.2's templates,
# then a last-resort scan of the rung's own text).
# ---------------------------------------------------------------------------


def _parameter(**overrides):
    defaults = {
        "key": "cap_months",
        "label": "Liability cap",
        "value_type": "duration_days",
        "unit": "months",
        "direction": "lower_is_better",
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def test_rung_value_from_parameter_values_column():
    parameter = _parameter()
    position = _position(language="Liability capped as set out below.")
    position.parameter_values = {"cap_months": "24"}
    rule = _rule(positions=[position])

    value = residual.rung_value(parameter, position, rule)
    assert value == "24"


def test_rung_value_falls_back_to_template_substitution():
    parameter = _parameter()
    rung0 = _position(zone="green", language="Liability capped at 12 months.")
    position = _position(zone="yellow", language="Liability capped at 24 months.")
    rule = _rule(positions=[rung0, position])
    # preferred_position picks the rung with kind "preferred" or rung==0;
    # SimpleNamespace has no `kind`/kind defaulting -- give rung0 rung 0.
    rung0.rung = 0
    rung0.kind = "preferred"
    position.kind = "fallback"

    value = residual.rung_value(parameter, position, rule)
    assert value is not None


def test_rung_value_present_in_final_text():
    parameter = _parameter()
    position = _position(language="Liability capped at 24 months.")
    position.parameter_values = {"cap_months": "24"}
    rule = _rule(parameters=[parameter])
    flag = _flag(parameter_values={"cap_months": "24"})

    entry = residual.compute_residual(
        rule, position, flag, "Liability capped at 24 months, per the schedule."
    )
    assert entry["checks"]["rung_value_present"] is True


def test_rung_value_absent_in_final_text_gives_red():
    parameter = _parameter()
    position = _position(language="Liability capped at 24 months.")
    position.parameter_values = {"cap_months": "24"}
    position.zone = "green"
    rule = _rule(parameters=[parameter])
    flag = _flag(parameter_values={"cap_months": "24"}, zone="green")

    # Final text never actually carries the promised 24-month figure.
    entry = residual.compute_residual(rule, position, flag, "Liability capped as mutually agreed.")
    assert entry["checks"]["rung_value_present"] is False
    assert entry["zone"] == "red"
