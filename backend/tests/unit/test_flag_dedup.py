"""Tests for the X0 flag dedupe key and merge (task 1.1).

Uses a plain SimpleNamespace stand-in for both `AnalysisFlag` (in-memory,
pre-persist) and the `Flag` ORM row -- `dedup_key`/`merge_duplicates` only
ever touch flag_type/clause_key/rule_key/red_line_id/severity/zone/
char_start/char_end/detail via getattr, so either shape works and no DB is
needed.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from app.services.contract_analysis.flag_dedup import dedup_key, merge_duplicates


def _flag(
    flag_type: str = "prohibited",
    *,
    clause_key: uuid.UUID | None = None,
    rule_key: str | None = None,
    red_line_id: uuid.UUID | None = None,
    severity: str = "high",
    zone: str = "red",
    char_start: int | None = 0,
    char_end: int | None = 10,
    detail: dict | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        flag_type=flag_type,
        clause_key=clause_key,
        rule_key=rule_key,
        red_line_id=red_line_id,
        severity=severity,
        zone=zone,
        char_start=char_start,
        char_end=char_end,
        detail=detail if detail is not None else {},
    )


def test_dedup_key_formula() -> None:
    clause_key = uuid.uuid4()
    red_line_id = uuid.uuid4()
    f = _flag("prohibited", clause_key=clause_key, rule_key="lol.cap", red_line_id=red_line_id)
    assert dedup_key(f) == f"prohibited|{clause_key}|lol.cap|{red_line_id}"


def test_dedup_key_uses_placeholders_for_missing_parts() -> None:
    f = _flag("missing", clause_key=None, rule_key=None, red_line_id=None)
    assert dedup_key(f) == "missing|contract|-|-"


def test_two_matches_on_one_clause_merge_into_one_flag_with_spans() -> None:
    clause_key = uuid.uuid4()
    rl = uuid.uuid4()
    f1 = _flag(
        "prohibited",
        clause_key=clause_key,
        rule_key="gov.law",
        red_line_id=rl,
        char_start=10,
        char_end=20,
        detail={"matched_text": "first hit"},
    )
    f2 = _flag(
        "prohibited",
        clause_key=clause_key,
        rule_key="gov.law",
        red_line_id=rl,
        char_start=50,
        char_end=60,
        detail={"matched_text": "second hit"},
    )
    merged = merge_duplicates([f1, f2])
    assert len(merged) == 1
    kept = merged[0]
    spans = kept.detail["spans"]
    assert len(spans) == 2
    assert spans[0] == {"char_start": 10, "char_end": 20, "matched_text": "first hit"}
    assert spans[1] == {"char_start": 50, "char_end": 60, "matched_text": "second hit"}
    # the merged flag's own char_start/char_end is the first span's.
    assert kept.char_start == 10
    assert kept.char_end == 20


def test_vague_and_high_risk_on_one_clause_both_kept() -> None:
    clause_key = uuid.uuid4()
    vague = _flag("vague", clause_key=clause_key, rule_key="indem.scope")
    high_risk = _flag("high_risk", clause_key=clause_key, rule_key="indem.scope")
    merged = merge_duplicates([vague, high_risk])
    assert len(merged) == 2
    assert {f.flag_type for f in merged} == {"vague", "high_risk"}


def test_dependency_flag_and_its_rule_s_own_flag_both_kept() -> None:
    """A dependency flag reuses its triggering rule's clause_key/rule_key
    (task 1.1 context) but has flag_type="dependency", so it never collides
    with that rule's own flag on the same clause."""
    clause_key = uuid.uuid4()
    rule_flag = _flag("non_standard", clause_key=clause_key, rule_key="b.carveout")
    dependency_flag = _flag("dependency", clause_key=clause_key, rule_key="b.carveout")
    merged = merge_duplicates([rule_flag, dependency_flag])
    assert len(merged) == 2
    assert {f.flag_type for f in merged} == {"non_standard", "dependency"}


def test_merge_keeps_worse_zone_member() -> None:
    clause_key = uuid.uuid4()
    rule_key = "a.cap"
    low = _flag(
        "prohibited", clause_key=clause_key, rule_key=rule_key, zone="yellow", severity="medium"
    )
    high = _flag(
        "prohibited", clause_key=clause_key, rule_key=rule_key, zone="red", severity="high"
    )
    merged = merge_duplicates([low, high])
    assert len(merged) == 1
    assert merged[0] is high


def test_singleton_group_is_untouched() -> None:
    f = _flag("missing", detail={"reason": "no_classified_clause"})
    merged = merge_duplicates([f])
    assert merged == [f]
    assert "spans" not in merged[0].detail


def test_dedup_key_disambiguates_by_explanation_when_rule_and_red_line_are_both_missing() -> None:
    """Two Layer 2 free-text findings on the same clause, neither attached
    to a rule or red line, used to collide on the exact same key and get
    silently collapsed -- discarding one's distinct explanation. Confirmed
    against real production data before this fix (see flag_dedup.py's own
    docstring); each distinct explanation must now get its own key."""
    clause_key = uuid.uuid4()
    f1 = _flag(
        "high_risk",
        clause_key=clause_key,
        detail={"explanation": "No data breach indemnity is provided."},
    )
    f2 = _flag(
        "high_risk",
        clause_key=clause_key,
        detail={"explanation": "The IP indemnity is capped at three months of fees."},
    )
    assert dedup_key(f1) != dedup_key(f2)
    merged = merge_duplicates([f1, f2])
    assert len(merged) == 2


def test_dedup_key_still_collapses_identical_explanations() -> None:
    """A genuine repeat (same free-text finding emitted twice) still
    collapses -- only distinct content gets a distinct key."""
    clause_key = uuid.uuid4()
    f1 = _flag("high_risk", clause_key=clause_key, detail={"explanation": "Same issue."})
    f2 = _flag("high_risk", clause_key=clause_key, detail={"explanation": "Same issue."})
    assert dedup_key(f1) == dedup_key(f2)
    merged = merge_duplicates([f1, f2])
    assert len(merged) == 1


def test_dedup_key_with_no_explanation_and_no_rule_or_red_line_is_unchanged() -> None:
    """No explanation text to disambiguate with -- falls back to the
    original four-part placeholder formula, unchanged."""
    f = _flag("missing", clause_key=None, rule_key=None, red_line_id=None)
    assert dedup_key(f) == "missing|contract|-|-"


def test_merge_preserves_first_seen_group_order() -> None:
    a = _flag("missing", clause_key=None, rule_key="a")
    b = _flag("prohibited", clause_key=None, rule_key="b")
    a2 = _flag("missing", clause_key=None, rule_key="a")
    merged = merge_duplicates([a, b, a2])
    assert [f.rule_key for f in merged] == ["a", "b"]
