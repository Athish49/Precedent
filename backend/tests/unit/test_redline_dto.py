"""Unit tests for task 5.11 / P2-J -- RedlineDTO's new fields.

No DB/network: a plain SQLAlchemy ``Redline`` instance (never flushed) and
a ``SimpleNamespace`` stand-in are enough to exercise
``RedlineDTO.model_validate``'s ``from_attributes`` read path.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

from app.db.models.redline import Redline
from app.schemas.redline import AlternativeDTO, RedlineDTO


def _redline(**overrides) -> Redline:
    defaults: dict = {
        "id": uuid.uuid4(),
        "contract_id": uuid.uuid4(),
        "clause_id": uuid.uuid4(),
        "flag_id": uuid.uuid4(),
        "review_run_id": uuid.uuid4(),
        "analysis_run_id": uuid.uuid4(),
        "position_id": uuid.uuid4(),
        "objection_id": uuid.uuid4(),
        "stance_mode": "balanced",
        "position": "preferred",
        "replacement_text": "Revised clause text.",
        "tracked_changes": [],
        "alternatives": [
            {
                "label": "Preferred",
                "text": "Revised clause text.",
                "position_id": str(uuid.uuid4()),
                "rung": 0,
                "zone": "green",
                "approver_role_id": str(uuid.uuid4()),
                "approver_role_key": "legal_ops",
                "give_get": "We give X, they get Y.",
                "summary": "Caps liability at 1x fees.",
                "internal_note": "Do not surface externally.",
            }
        ],
        "explanation": "Changed for protection.",
        "counterparty_comment": "We propose the following.",
        "rationale": {
            "interference_detected": True,
            "validation_warnings": [{"code": "dropped_value"}],
            "unanchored": True,
        },
        "status": "proposed",
    }
    defaults.update(overrides)
    r = Redline(**defaults)
    # created_at is a server-side default (func.now()); never flushed here.
    r.created_at = datetime.now(UTC)
    return r


def test_dto_round_trip_lifts_rationale_signals() -> None:
    redline = _redline()

    dto = RedlineDTO.model_validate(redline)

    assert dto.interference_detected is True
    assert dto.validation_warnings == [{"code": "dropped_value"}]
    assert dto.unanchored is True


def test_dto_round_trip_defaults_signals_false_with_no_rationale() -> None:
    redline = _redline(rationale={})

    dto = RedlineDTO.model_validate(redline)

    assert dto.interference_detected is False
    assert dto.validation_warnings is None
    assert dto.unanchored is False


def test_dto_round_trip_exposes_plain_columns() -> None:
    redline = _redline()

    dto = RedlineDTO.model_validate(redline)

    assert dto.position_id == redline.position_id
    assert dto.objection_id == redline.objection_id
    assert dto.analysis_run_id == redline.analysis_run_id
    assert dto.review_run_id == redline.review_run_id


def test_dto_round_trip_alternatives_via_alternative_dto() -> None:
    redline = _redline()

    dto = RedlineDTO.model_validate(redline)

    assert len(dto.alternatives) == 1
    alt = dto.alternatives[0]
    assert isinstance(alt, AlternativeDTO)
    assert alt.label == "Preferred"
    assert alt.rung == 0
    assert alt.zone == "green"
    assert alt.approver_role_key == "legal_ops"
    assert alt.give_get == "We give X, they get Y."
    assert alt.summary == "Caps liability at 1x fees."
    assert str(alt.position_id) == redline.alternatives[0]["position_id"]


def test_dto_defaults_unjoined_fields_to_none() -> None:
    """field_mismatches/page_start/page_end need a join (Flag/Clause row)
    a bare Redline row can't supply -- they stay at their default, same as
    the pre-existing `exception_status` field."""
    redline = _redline()

    dto = RedlineDTO.model_validate(redline)

    assert dto.field_mismatches is None
    assert dto.page_start is None
    assert dto.page_end is None
    assert dto.exception_status is None


def test_dto_from_non_orm_namespace_still_lifts_signals() -> None:
    """``_lift_rationale_signals`` must handle any from_attributes-style
    input, not just a real ``Redline`` row -- mirrors how several existing
    tests pass a bare ``SimpleNamespace`` in place of an ORM object."""
    ns = SimpleNamespace(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=None,
        flag_id=None,
        stance_mode="balanced",
        position="preferred",
        replacement_text="Revised.",
        tracked_changes=[],
        alternatives=[],
        explanation="e",
        counterparty_comment="c",
        rationale={"unanchored": True},
        status="proposed",
        created_at=datetime.now(UTC),
        position_id=None,
        objection_id=None,
        analysis_run_id=None,
        review_run_id=None,
    )

    dto = RedlineDTO.model_validate(ns)

    assert dto.unanchored is True
    assert dto.interference_detected is False
    assert dto.alternatives == []
