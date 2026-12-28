"""Unit tests for ``scripts.backfill_heading_repair`` -- the dry-run-first
maintenance script that finds (and, in write mode, repairs) ``proposed``
redlines whose stored text may have dropped a clause's heading before the
``targeting.repair_heading`` fix. Every DB-touching path is exercised
against a mocked ``AsyncSession`` (same pattern as ``test_operations.py``):
nothing here ever opens a real connection, and the differ/targeting/
validators modules run for real.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import DBAPIError

from app.core.diff.differ import diff
from app.db.models.analysis import Flag
from app.db.models.clause import Clause
from app.db.models.redline import Redline
from app.services.redline.render import RenderResult
from scripts import backfill_heading_repair as script

# ---------------------------------------------------------------------------
# Fixtures -- the exact same styled-heading shape test_heading_repair.py uses.
# ---------------------------------------------------------------------------

_HEADING = "5. Service Levels"
_BODY = "Supplier shall maintain at least 99.9% uptime, measured monthly."
_ORIGINAL = f"{_HEADING}\n\n{_BODY}"
# The bug case: the model dropped the heading entirely.
_DROPPED_REPLACEMENT = "Supplier shall maintain at least 99.99% uptime, measured monthly."
# A deliberate rename -- heading_changed, never auto-repaired.
_RENAMED_REPLACEMENT = "Uptime Commitments\n\nSupplier shall maintain at least 99.9% uptime."


def _tracked_changes(original: str, revised: str) -> list[dict]:
    return [dataclasses.asdict(c) for c in diff(original, revised, mode="word")]


def _clause(
    *,
    clause_id: uuid.UUID | None = None,
    text: str = _ORIGINAL,
    heading_text: str | None = _HEADING,
    contract_version_id: uuid.UUID | None = None,
    char_start: int = 0,
) -> Clause:
    return Clause(
        id=clause_id or uuid.uuid4(),
        contract_id=uuid.uuid4(),
        contract_version_id=contract_version_id or uuid.uuid4(),
        ordinal=0,
        clause_type="other",
        heading_text=heading_text,
        text=text,
        char_start=char_start,
        char_end=char_start + len(text),
        clause_key=uuid.uuid4(),
        level=1,
        section_number="5",
        title="Service Levels",
        page_start=1,
        page_end=1,
        type_source="dictionary",
        text_sha256=None,
    )


def _redline(
    *,
    redline_id: uuid.UUID | None = None,
    contract_id: uuid.UUID | None = None,
    clause_id: uuid.UUID | None = None,
    replacement_text: str = _DROPPED_REPLACEMENT,
    tracked_changes: list[dict] | None = None,
    alternatives: list[dict] | None = None,
    status: str = "proposed",
    rationale: dict | None = None,
    flag_id: uuid.UUID | None = None,
    position_id: uuid.UUID | None = None,
) -> Redline:
    r = Redline(
        id=redline_id or uuid.uuid4(),
        contract_id=contract_id or uuid.uuid4(),
        clause_id=clause_id,
        flag_id=flag_id,
        position_id=position_id,
        stance_mode="balanced",
        position="preferred",
        replacement_text=replacement_text,
        tracked_changes=(
            tracked_changes
            if tracked_changes is not None
            else _tracked_changes(_ORIGINAL, replacement_text)
        ),
        alternatives=alternatives if alternatives is not None else [],
        explanation="Generated before the heading-repair fix.",
        counterparty_comment="We propose the following.",
        rationale=rationale if rationale is not None else {},
        status=status,
        objection_id=None,
    )
    return r


def _flag(
    *,
    flag_id: uuid.UUID | None = None,
    clause_id: uuid.UUID | None = None,
    char_start: int | None = None,
    char_end: int | None = None,
) -> Flag:
    return Flag(
        id=flag_id or uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=clause_id,
        review_run_id=None,
        flag_type="deviation",
        severity="medium",
        source="deterministic",
        char_start=char_start,
        char_end=char_end,
        detail={},
        matched_rule_id=None,
        rule_key=None,
        position_id=None,
        red_line_id=None,
        zone="yellow",
        parameter_values=None,
        analysis_run_id=uuid.uuid4(),
        contract_version_id=None,
        clause_key=None,
        playbook_version_id=None,
        clause_type=None,
        approver_role_id=None,
        needs_review=False,
        non_negotiable=False,
        needs_judgment=False,
        dedup_key=str(uuid.uuid4()),
        created_at=datetime.now(UTC),
    )


def _mock_session(*, clause: Clause | None = None, flag: object | None = None) -> AsyncMock:
    session = AsyncMock()
    session.add = MagicMock()
    session.flush = AsyncMock()
    session.get = AsyncMock(return_value=flag)
    return session


@pytest.fixture(autouse=True)
def _default_lookups():
    """No rule/position/contract behind any redline by default -- matches
    the no-playbook, free-form path. Tests that care about a real rule
    override one of these."""
    with (
        patch.object(
            script.playbook_repo, "get_rule_position", new=AsyncMock(return_value=None)
        ),
        patch.object(
            script.playbook_repo, "get_rule_with_children", new=AsyncMock(return_value=None)
        ),
        patch.object(script.contract_repo, "get_contract", new=AsyncMock(return_value=None)),
    ):
        yield


# ---------------------------------------------------------------------------
# reconstruct_original_text
# ---------------------------------------------------------------------------


def test_reconstruct_original_text_roundtrips_real_diff() -> None:
    tracked_changes = _tracked_changes(_ORIGINAL, _DROPPED_REPLACEMENT)
    assert script.reconstruct_original_text(tracked_changes) == _ORIGINAL


def test_reconstruct_original_text_none_on_empty() -> None:
    assert script.reconstruct_original_text([]) is None
    assert script.reconstruct_original_text(None) is None


def test_reconstruct_original_text_none_on_malformed() -> None:
    assert script.reconstruct_original_text([{"op": "equal"}]) is None
    assert script.reconstruct_original_text("not a list") is None


# ---------------------------------------------------------------------------
# classify_proposed_redline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_needs_repair_row_is_a_candidate() -> None:
    clause = _clause()
    session = _mock_session(clause=clause)
    r = _redline(clause_id=clause.id)

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        result = await script.classify_proposed_redline(session, r)

    assert result["bucket"] == "candidate"
    assert result["after"]["replacement_text"] == f"{_HEADING}\n\n{_DROPPED_REPLACEMENT}"
    assert result["before"]["replacement_text"] == _DROPPED_REPLACEMENT
    # recomputed tracked_changes reconstruct back to the original clause text
    assert (
        script.reconstruct_original_text(result["after"]["tracked_changes"]) == _ORIGINAL
    )


@pytest.mark.asyncio
async def test_drifted_clause_text_is_skipped() -> None:
    """The redline's own tracked_changes reconstruct to the OLD clause
    text, but the clause's current text has since changed -- must be
    skipped, never repaired against stale context."""
    clause = _clause(text="A completely different, re-ingested clause body.")
    session = _mock_session(clause=clause)
    r = _redline(clause_id=clause.id)  # tracked_changes built against _ORIGINAL

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        result = await script.classify_proposed_redline(session, r)

    assert result["bucket"] == "skip"
    assert result["reason"] == "drift"


@pytest.mark.asyncio
async def test_unreconstructable_tracked_changes_is_skipped() -> None:
    clause = _clause()
    session = _mock_session(clause=clause)
    r = _redline(clause_id=clause.id, tracked_changes=[])

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        result = await script.classify_proposed_redline(session, r)

    assert result["bucket"] == "skip"
    assert result["reason"] == "unreconstructable_tracked_changes"


@pytest.mark.asyncio
async def test_heading_changed_is_report_only_never_a_candidate() -> None:
    clause = _clause()
    session = _mock_session(clause=clause)
    r = _redline(
        clause_id=clause.id,
        replacement_text=_RENAMED_REPLACEMENT,
        tracked_changes=_tracked_changes(_ORIGINAL, _RENAMED_REPLACEMENT),
    )

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        result = await script.classify_proposed_redline(session, r)

    assert result["bucket"] == "report_only"
    assert result["reason"] == "heading_changed"


@pytest.mark.asyncio
async def test_heading_changed_on_an_alternative_reports_whole_row() -> None:
    """Even when the PRIMARY text just needs a plain repair, a renamed
    ALTERNATIVE must still make the whole row report-only, never a partial
    write."""
    clause = _clause()
    session = _mock_session(clause=clause)
    r = _redline(
        clause_id=clause.id,
        replacement_text=_DROPPED_REPLACEMENT,
        alternatives=[
            {
                "label": "Fallback",
                "text": _RENAMED_REPLACEMENT,
                "position_id": None,
                "rung": 1,
            }
        ],
    )

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        result = await script.classify_proposed_redline(session, r)

    assert result["bucket"] == "report_only"
    assert result["reason"] == "heading_changed"


@pytest.mark.asyncio
async def test_only_an_alternative_needing_repair_is_a_candidate() -> None:
    """Primary text already has its heading (but is NOT byte-identical to
    the original clause -- a body edit survives alongside the heading, so
    the validators.check HARD_FAIL_IDENTICAL short-circuit never fires and
    the alternative's own warnings are actually computed); only the
    alternative dropped its heading -- still a candidate, with the
    primary's own text unchanged by the repair."""
    clause = _clause()
    session = _mock_session(clause=clause)
    primary = f"{_HEADING}\n\n{_BODY} Extra sentence added on review."
    r = _redline(
        clause_id=clause.id,
        replacement_text=primary,
        tracked_changes=_tracked_changes(_ORIGINAL, primary),
        alternatives=[
            {"label": "Fallback", "text": _DROPPED_REPLACEMENT, "position_id": None, "rung": 1}
        ],
    )

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        result = await script.classify_proposed_redline(session, r)

    assert result["bucket"] == "candidate"
    assert result["after"]["replacement_text"] == primary
    assert result["after"]["alternatives"][0]["text"] == f"{_HEADING}\n\n{_DROPPED_REPLACEMENT}"
    # non-text keys survive untouched
    assert result["after"]["alternatives"][0]["rung"] == 1
    assert result["after"]["alternatives"][0]["label"] == "Fallback"


@pytest.mark.asyncio
async def test_no_change_needed_is_excluded_entirely() -> None:
    clause = _clause()
    session = _mock_session(clause=clause)
    r = _redline(
        clause_id=clause.id,
        replacement_text=_ORIGINAL,
        tracked_changes=_tracked_changes(_ORIGINAL, _ORIGINAL),
    )

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        result = await script.classify_proposed_redline(session, r)

    assert result["bucket"] == "no_change"


@pytest.mark.asyncio
async def test_no_clause_id_is_ineligible() -> None:
    session = _mock_session()
    r = _redline(clause_id=None)
    result = await script.classify_proposed_redline(session, r)
    assert result["bucket"] == "ineligible"
    assert result["reason"] == "no_clause_id"


@pytest.mark.asyncio
async def test_no_heading_text_is_ineligible() -> None:
    clause = _clause(heading_text=None)
    session = _mock_session(clause=clause)
    r = _redline(clause_id=clause.id)
    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        result = await script.classify_proposed_redline(session, r)
    assert result["bucket"] == "ineligible"
    assert result["reason"] == "no_heading_text"


@pytest.mark.asyncio
async def test_repair_yielding_identical_to_original_is_skipped_via_validation_gate() -> None:
    """A degenerate clause whose body IS the heading: restoring the
    heading in front of an empty/near-empty replacement could, in
    principle, land on HARD_FAIL_IDENTICAL. The validation-signature gate
    must skip this rather than silently writing it."""
    heading_only_original = _HEADING
    clause = _clause(text=heading_only_original)
    session = _mock_session(clause=clause)
    # A redline whose replacement text, once repaired, becomes exactly the
    # clause's own original text -- repair_heading's case 0 would treat a
    # clause that IS only its heading as "skip" though, so build a case
    # where the clause has a tiny body instead.
    original = f"{_HEADING}\n\nOK."
    clause = _clause(text=original)
    replacement = "OK."
    r = _redline(
        clause_id=clause.id,
        replacement_text=replacement,
        tracked_changes=_tracked_changes(original, replacement),
    )
    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        result = await script.classify_proposed_redline(session, r)

    # repaired text is heading + separator + "OK." == original exactly,
    # which validators.check reports as HARD_FAIL_IDENTICAL -- a different
    # validation signature from the original (unedited) row, so it must be
    # skipped, not written.
    assert result["bucket"] == "skip"
    assert result["reason"] == "validation_differs"
    assert result["detail"]["new_hard_fail"] == script.validators.HARD_FAIL_IDENTICAL


# ---------------------------------------------------------------------------
# Interference-flag clearing (_interference_clearable / classify_proposed_
# redline's own "interference_clearable" key / apply_manifest's rationale
# write)
# ---------------------------------------------------------------------------

# A clause shaped so the flag's own quote sits in a SECOND sentence,
# sentence-bounds-separated from the heading: restoring the heading is a
# delete that falls OUTSIDE that sentence's bounds, so the dropped-heading
# bug reproducibly trips `render.render`'s non-interference check under the
# sentence-bounds span -- the "in-span edit" case, below, repairs ONLY
# inside that same sentence, which clears it; the "out-of-span edit" case
# also disturbs a different sentence, which does not.
_IF_HEADING = "5. Service Levels"
_IF_INTRO = "This clause covers service levels."
_IF_BODY = "Supplier shall maintain at least 99.9% uptime, measured monthly."
_IF_ORIGINAL = f"{_IF_HEADING}\n\n{_IF_INTRO} {_IF_BODY}"
_IF_BODY_EDITED = "Supplier shall maintain at least 99.99% uptime, measured monthly."
_IF_QUOTE = "99.9% uptime"
_IF_QUOTE_START = _IF_ORIGINAL.index(_IF_QUOTE)
_IF_QUOTE_END = _IF_QUOTE_START + len(_IF_QUOTE)

# A nonzero clause char_start, so the flag's whole-contract char_start/
# char_end offsets actually need rebasing (`flag.char_start -
# clause_char_start`) before they mean anything clause-relative -- a test
# that always used clause_char_start == 0 could pass even if the rebase
# subtraction were silently dropped.
_IF_CLAUSE_CHAR_START = 1000
_IF_FLAG_CHAR_START = _IF_CLAUSE_CHAR_START + _IF_QUOTE_START
_IF_FLAG_CHAR_END = _IF_CLAUSE_CHAR_START + _IF_QUOTE_END

# Bug case: heading dropped, only the in-sentence number edited.
_IF_DROPPED_IN_SPAN = f"{_IF_INTRO} {_IF_BODY_EDITED}"
# Bug case: heading dropped, AND the (out-of-span) intro sentence also
# edited -- that second edit survives the heading repair untouched, so
# interference remains genuinely present for an unrelated reason.
_IF_ALTERED_INTRO = "This clause broadly covers service levels."
_IF_DROPPED_OUT_OF_SPAN = f"{_IF_ALTERED_INTRO} {_IF_BODY_EDITED}"


def _if_clause(**kwargs) -> Clause:
    kwargs.setdefault("char_start", _IF_CLAUSE_CHAR_START)
    return _clause(text=_IF_ORIGINAL, heading_text=_IF_HEADING, **kwargs)


def _if_redline(
    *, replacement_text: str, clause_id: uuid.UUID, flag_id: uuid.UUID, **kwargs
) -> Redline:
    return _redline(
        clause_id=clause_id,
        flag_id=flag_id,
        replacement_text=replacement_text,
        tracked_changes=_tracked_changes(_IF_ORIGINAL, replacement_text),
        rationale={
            "interference_detected": True,
            "input_hash": "keep-me",
            "flag_type": "deviation",
        },
        **kwargs,
    )


@pytest.mark.asyncio
async def test_in_span_edit_clears_stale_interference_flag() -> None:
    clause = _if_clause()
    flag = _flag(clause_id=clause.id, char_start=_IF_FLAG_CHAR_START, char_end=_IF_FLAG_CHAR_END)
    session = _mock_session(clause=clause, flag=flag)
    r = _if_redline(replacement_text=_IF_DROPPED_IN_SPAN, clause_id=clause.id, flag_id=flag.id)

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        result = await script.classify_proposed_redline(session, r)

    assert result["bucket"] == "candidate"
    assert result["interference_clearable"] is True


@pytest.mark.asyncio
async def test_out_of_span_edit_keeps_flag_uncleared() -> None:
    """Interference is genuinely still present (a separate, unrelated
    edit), so the flag must not be cleared even though the heading itself
    was repaired."""
    clause = _if_clause()
    flag = _flag(clause_id=clause.id, char_start=_IF_FLAG_CHAR_START, char_end=_IF_FLAG_CHAR_END)
    session = _mock_session(clause=clause, flag=flag)
    r = _if_redline(replacement_text=_IF_DROPPED_OUT_OF_SPAN, clause_id=clause.id, flag_id=flag.id)

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        result = await script.classify_proposed_redline(session, r)

    assert result["bucket"] == "candidate"
    assert result["interference_clearable"] is False


@pytest.mark.asyncio
async def test_unanchored_flag_is_never_cleared() -> None:
    """``render.render`` reporting ``unanchored=True`` on the OLD text must
    never be read as "interference genuinely cleared" -- it means the span
    couldn't be located at all, which is inconclusive, not confirmed-fixed.
    """
    clause = _if_clause()
    flag = _flag(clause_id=clause.id, char_start=_IF_FLAG_CHAR_START, char_end=_IF_FLAG_CHAR_END)
    session = _mock_session(clause=clause, flag=flag)
    r = _if_redline(replacement_text=_IF_DROPPED_IN_SPAN, clause_id=clause.id, flag_id=flag.id)

    unanchored_old = RenderResult(tracked_changes=[], interference_detected=False, unanchored=True)
    with (
        patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)),
        patch.object(script.render, "render", return_value=unanchored_old) as mock_render,
    ):
        result = await script.classify_proposed_redline(session, r)

    assert result["bucket"] == "candidate"
    assert result["interference_clearable"] is False
    # Only the OLD-text attribution check ran; the function must bail out
    # before ever re-rendering the repaired text.
    mock_render.assert_called_once()


@pytest.mark.asyncio
async def test_new_text_reported_unanchored_is_never_cleared() -> None:
    """Even when the OLD text's attribution check succeeds (anchored,
    genuine interference), a REPAIRED text that comes back
    ``unanchored=True`` must not be read as "confirmed fixed" -- it is
    inconclusive, not a real clear."""
    clause = _if_clause()
    flag = _flag(clause_id=clause.id, char_start=_IF_FLAG_CHAR_START, char_end=_IF_FLAG_CHAR_END)
    session = _mock_session(clause=clause, flag=flag)
    r = _if_redline(replacement_text=_IF_DROPPED_IN_SPAN, clause_id=clause.id, flag_id=flag.id)

    old_anchored_interference = RenderResult(
        tracked_changes=[], interference_detected=True, unanchored=False
    )
    new_inconclusive = RenderResult(
        tracked_changes=[], interference_detected=False, unanchored=True
    )
    with (
        patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)),
        patch.object(
            script.render,
            "render",
            side_effect=[old_anchored_interference, new_inconclusive],
        ) as mock_render,
    ):
        result = await script.classify_proposed_redline(session, r)

    assert result["bucket"] == "candidate"
    assert result["interference_clearable"] is False
    assert mock_render.call_count == 2


@pytest.mark.asyncio
async def test_flag_with_no_clause_id_is_never_cleared() -> None:
    """A flag row whose own ``clause_id`` is ``None`` (its clause was
    deleted, ``ON DELETE SET NULL``) is "unknown attribution", not "any
    clause" -- must never be treated as a match."""
    clause = _if_clause()
    flag = _flag(
        clause_id=None, char_start=_IF_FLAG_CHAR_START, char_end=_IF_FLAG_CHAR_END
    )
    session = _mock_session(clause=clause, flag=flag)
    r = _if_redline(replacement_text=_IF_DROPPED_IN_SPAN, clause_id=clause.id, flag_id=flag.id)

    with (
        patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)),
        patch.object(
            script.render, "render", side_effect=AssertionError("must not recompute")
        ),
    ):
        result = await script.classify_proposed_redline(session, r)

    assert result["bucket"] == "candidate"
    assert result["interference_clearable"] is False


@pytest.mark.asyncio
async def test_flag_with_different_clause_id_is_never_cleared() -> None:
    clause = _if_clause()
    other_clause_id = uuid.uuid4()
    flag = _flag(
        clause_id=other_clause_id,
        char_start=_IF_FLAG_CHAR_START,
        char_end=_IF_FLAG_CHAR_END,
    )
    session = _mock_session(clause=clause, flag=flag)
    r = _if_redline(replacement_text=_IF_DROPPED_IN_SPAN, clause_id=clause.id, flag_id=flag.id)

    with (
        patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)),
        patch.object(
            script.render, "render", side_effect=AssertionError("must not recompute")
        ),
    ):
        result = await script.classify_proposed_redline(session, r)

    assert result["bucket"] == "candidate"
    assert result["interference_clearable"] is False


@pytest.mark.asyncio
async def test_red_line_redline_is_never_cleared_even_when_otherwise_clearable() -> None:
    """``rationale["red_line"]`` is stamped ONLY by generate.py's
    ``is_ungoverned_red_line`` branch, whose own render.render call is
    anchored to ``red_line_path.match_span`` -- a text-quote-matched
    sentence span, not derived from the flag's own char_start/char_end.
    This script's own flag-span-based allowed_span isn't proven to cover
    the same region, so these rows must be excluded outright -- even with
    text that would otherwise clear cleanly, and without ever calling
    render.render."""
    clause = _if_clause()
    flag = _flag(clause_id=clause.id, char_start=_IF_FLAG_CHAR_START, char_end=_IF_FLAG_CHAR_END)
    session = _mock_session(clause=clause, flag=flag)
    r = _if_redline(replacement_text=_IF_DROPPED_IN_SPAN, clause_id=clause.id, flag_id=flag.id)
    r.rationale = {**r.rationale, "red_line": {"key": "no_assignment", "action": "block"}}

    with (
        patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)),
        patch.object(
            script.render, "render", side_effect=AssertionError("must not recompute")
        ),
    ):
        result = await script.classify_proposed_redline(session, r)

    assert result["bucket"] == "candidate"
    assert result["interference_clearable"] is False


@pytest.mark.asyncio
async def test_real_unanchored_flag_row_is_never_cleared() -> None:
    """A flag with no char_start/char_end at all is caught by this
    function's own pre-render bounds check (real code path, not mocked) --
    it returns False before ever calling ``render.render``, exactly like
    the missing/already-False cases."""
    clause = _if_clause()
    flag = _flag(clause_id=clause.id, char_start=None, char_end=None)
    session = _mock_session(clause=clause, flag=flag)
    r = _if_redline(replacement_text=_IF_DROPPED_IN_SPAN, clause_id=clause.id, flag_id=flag.id)

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        result = await script.classify_proposed_redline(session, r)

    assert result["bucket"] == "candidate"
    assert result["interference_clearable"] is False


@pytest.mark.asyncio
async def test_alternative_only_repair_never_touches_rationale_or_recomputes() -> None:
    """Only an alternative's text needed repair; the primary
    ``replacement_text`` -- what the flag is about -- is unchanged, so this
    must never even attempt a render recompute."""
    clause = _clause()
    primary = f"{_HEADING}\n\n{_BODY} Extra sentence added on review."
    session = _mock_session(clause=clause)
    r = _redline(
        clause_id=clause.id,
        flag_id=uuid.uuid4(),
        replacement_text=primary,
        tracked_changes=_tracked_changes(_ORIGINAL, primary),
        alternatives=[
            {"label": "Fallback", "text": _DROPPED_REPLACEMENT, "position_id": None, "rung": 1}
        ],
        rationale={"interference_detected": True, "input_hash": "keep-me"},
    )

    with (
        patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)),
        patch.object(
            script.render, "render", side_effect=AssertionError("must not recompute")
        ),
    ):
        result = await script.classify_proposed_redline(session, r)

    assert result["bucket"] == "candidate"
    assert result["interference_clearable"] is False


@pytest.mark.asyncio
async def test_already_false_flag_never_recomputes() -> None:
    clause = _clause()
    session = _mock_session(clause=clause)
    r = _redline(
        clause_id=clause.id,
        flag_id=uuid.uuid4(),
        rationale={"interference_detected": False, "input_hash": "keep-me"},
    )

    with (
        patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)),
        patch.object(
            script.render, "render", side_effect=AssertionError("must not recompute")
        ),
    ):
        result = await script.classify_proposed_redline(session, r)

    assert result["bucket"] == "candidate"
    assert result["interference_clearable"] is False


@pytest.mark.asyncio
async def test_missing_flag_key_never_recomputes() -> None:
    clause = _clause()
    session = _mock_session(clause=clause)
    r = _redline(
        clause_id=clause.id,
        flag_id=uuid.uuid4(),
        rationale={"input_hash": "keep-me"},
    )

    with (
        patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)),
        patch.object(
            script.render, "render", side_effect=AssertionError("must not recompute")
        ),
    ):
        result = await script.classify_proposed_redline(session, r)

    assert result["bucket"] == "candidate"
    assert result["interference_clearable"] is False


@pytest.mark.asyncio
async def test_apply_clears_interference_flag_when_confirmed(tmp_path: Path) -> None:
    contract_id = uuid.uuid4()
    clause = _if_clause()
    flag = _flag(clause_id=clause.id, char_start=_IF_FLAG_CHAR_START, char_end=_IF_FLAG_CHAR_END)
    r = _if_redline(
        replacement_text=_IF_DROPPED_IN_SPAN,
        clause_id=clause.id,
        flag_id=flag.id,
        contract_id=contract_id,
    )
    rationale_before = copy.deepcopy(r.rationale)

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        classified = await script.classify_proposed_redline(_mock_session(flag=flag), r)
    assert classified["interference_clearable"] is True
    manifest = _manifest_for(contract_id, classified)
    log_path = tmp_path / "log.jsonl"

    session = _mock_session(flag=flag)
    with (
        patch.object(
            script.redline_repo, "get_redline_for_update", new=AsyncMock(return_value=r)
        ),
        patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)),
    ):
        outcome = await script.apply_manifest(session, contract_id, manifest, log_path)

    assert [a["redline_id"] for a in outcome.applied] == [str(r.id)]
    assert r.rationale["interference_detected"] is False
    # Every other key survives byte-for-byte.
    for key, value in rationale_before.items():
        if key == "interference_detected":
            continue
        assert r.rationale[key] == value
    assert set(r.rationale.keys()) == set(rationale_before.keys())

    entry = json.loads(log_path.read_text().splitlines()[0])
    assert entry["interference_detected_cleared"] is True


@pytest.mark.asyncio
async def test_apply_keeps_interference_flag_when_edit_is_out_of_span(tmp_path: Path) -> None:
    contract_id = uuid.uuid4()
    clause = _if_clause()
    flag = _flag(clause_id=clause.id, char_start=_IF_FLAG_CHAR_START, char_end=_IF_FLAG_CHAR_END)
    r = _if_redline(
        replacement_text=_IF_DROPPED_OUT_OF_SPAN,
        clause_id=clause.id,
        flag_id=flag.id,
        contract_id=contract_id,
    )
    rationale_before = copy.deepcopy(r.rationale)

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        classified = await script.classify_proposed_redline(_mock_session(flag=flag), r)
    assert classified["interference_clearable"] is False
    manifest = _manifest_for(contract_id, classified)
    log_path = tmp_path / "log.jsonl"

    session = _mock_session(flag=flag)
    with (
        patch.object(
            script.redline_repo, "get_redline_for_update", new=AsyncMock(return_value=r)
        ),
        patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)),
    ):
        outcome = await script.apply_manifest(session, contract_id, manifest, log_path)

    assert [a["redline_id"] for a in outcome.applied] == [str(r.id)]
    # replacement_text WAS repaired, but rationale is byte-identical.
    assert r.replacement_text != _IF_DROPPED_OUT_OF_SPAN
    assert r.rationale == rationale_before

    entry = json.loads(log_path.read_text().splitlines()[0])
    assert entry["interference_detected_cleared"] is False


@pytest.mark.asyncio
async def test_apply_never_touches_rationale_for_alternative_only_repair(
    tmp_path: Path,
) -> None:
    contract_id = uuid.uuid4()
    clause = _clause()
    primary = f"{_HEADING}\n\n{_BODY} Extra sentence added on review."
    r = _redline(
        contract_id=contract_id,
        clause_id=clause.id,
        flag_id=uuid.uuid4(),
        replacement_text=primary,
        tracked_changes=_tracked_changes(_ORIGINAL, primary),
        alternatives=[
            {"label": "Fallback", "text": _DROPPED_REPLACEMENT, "position_id": None, "rung": 1}
        ],
        rationale={"interference_detected": True, "input_hash": "keep-me"},
    )
    rationale_before = copy.deepcopy(r.rationale)

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        classified = await script.classify_proposed_redline(_mock_session(), r)
    assert classified["bucket"] == "candidate"
    assert classified["interference_clearable"] is False
    manifest = _manifest_for(contract_id, classified)
    log_path = tmp_path / "log.jsonl"

    session = _mock_session()
    with (
        patch.object(
            script.redline_repo, "get_redline_for_update", new=AsyncMock(return_value=r)
        ),
        patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)),
    ):
        outcome = await script.apply_manifest(session, contract_id, manifest, log_path)

    assert [a["redline_id"] for a in outcome.applied] == [str(r.id)]
    assert r.rationale == rationale_before

    entry = json.loads(log_path.read_text().splitlines()[0])
    assert entry["interference_detected_cleared"] is False


@pytest.mark.asyncio
async def test_apply_never_touches_rationale_when_flag_already_false(tmp_path: Path) -> None:
    contract_id = uuid.uuid4()
    clause = _clause()
    r = _redline(
        contract_id=contract_id,
        clause_id=clause.id,
        flag_id=uuid.uuid4(),
        rationale={"interference_detected": False, "input_hash": "keep-me"},
    )
    rationale_before = copy.deepcopy(r.rationale)

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        classified = await script.classify_proposed_redline(_mock_session(), r)
    manifest = _manifest_for(contract_id, classified)
    log_path = tmp_path / "log.jsonl"

    session = _mock_session()
    with (
        patch.object(
            script.redline_repo, "get_redline_for_update", new=AsyncMock(return_value=r)
        ),
        patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)),
        patch.object(
            script.render, "render", side_effect=AssertionError("must not recompute")
        ),
    ):
        outcome = await script.apply_manifest(session, contract_id, manifest, log_path)

    assert [a["redline_id"] for a in outcome.applied] == [str(r.id)]
    assert r.rationale == rationale_before


@pytest.mark.asyncio
async def test_apply_never_touches_rationale_when_flag_key_missing(tmp_path: Path) -> None:
    contract_id = uuid.uuid4()
    clause = _clause()
    r = _redline(
        contract_id=contract_id,
        clause_id=clause.id,
        flag_id=uuid.uuid4(),
        rationale={"input_hash": "keep-me"},
    )
    rationale_before = copy.deepcopy(r.rationale)

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        classified = await script.classify_proposed_redline(_mock_session(), r)
    manifest = _manifest_for(contract_id, classified)
    log_path = tmp_path / "log.jsonl"

    session = _mock_session()
    with (
        patch.object(
            script.redline_repo, "get_redline_for_update", new=AsyncMock(return_value=r)
        ),
        patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)),
        patch.object(
            script.render, "render", side_effect=AssertionError("must not recompute")
        ),
    ):
        outcome = await script.apply_manifest(session, contract_id, manifest, log_path)

    assert [a["redline_id"] for a in outcome.applied] == [str(r.id)]
    assert r.rationale == rationale_before

    entry = json.loads(log_path.read_text().splitlines()[0])
    assert entry["interference_detected_cleared"] is False


@pytest.mark.asyncio
async def test_apply_never_touches_rationale_for_real_unanchored_flag(tmp_path: Path) -> None:
    contract_id = uuid.uuid4()
    clause = _if_clause()
    flag = _flag(clause_id=clause.id, char_start=None, char_end=None)
    r = _if_redline(
        replacement_text=_IF_DROPPED_IN_SPAN,
        clause_id=clause.id,
        flag_id=flag.id,
        contract_id=contract_id,
    )
    rationale_before = copy.deepcopy(r.rationale)

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        classified = await script.classify_proposed_redline(_mock_session(flag=flag), r)
    assert classified["interference_clearable"] is False
    manifest = _manifest_for(contract_id, classified)
    log_path = tmp_path / "log.jsonl"

    session = _mock_session(flag=flag)
    with (
        patch.object(
            script.redline_repo, "get_redline_for_update", new=AsyncMock(return_value=r)
        ),
        patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)),
    ):
        outcome = await script.apply_manifest(session, contract_id, manifest, log_path)

    assert [a["redline_id"] for a in outcome.applied] == [str(r.id)]
    assert r.rationale == rationale_before

    entry = json.loads(log_path.read_text().splitlines()[0])
    assert entry["interference_detected_cleared"] is False


# ---------------------------------------------------------------------------
# classify_decided_redline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_decided_row_with_dropped_heading_is_report_only() -> None:
    clause = _clause()
    session = _mock_session(clause=clause)
    r = _redline(clause_id=clause.id, replacement_text=_DROPPED_REPLACEMENT, status="accepted")

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        result = await script.classify_decided_redline(session, r)

    assert result is not None
    assert result["bucket"] == "report_only"
    assert result["reason"] == "decided_heading_dropped"
    assert result["status"] == "accepted"


@pytest.mark.asyncio
async def test_decided_row_without_a_drop_reports_nothing() -> None:
    clause = _clause()
    session = _mock_session(clause=clause)
    r = _redline(clause_id=clause.id, replacement_text=_ORIGINAL, status="auto_applied")

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        result = await script.classify_decided_redline(session, r)

    assert result is None


@pytest.mark.asyncio
async def test_build_manifest_never_includes_a_decided_row_as_a_candidate() -> None:
    contract_id = uuid.uuid4()
    clause = _clause()
    decided = _redline(
        contract_id=contract_id,
        clause_id=clause.id,
        replacement_text=_DROPPED_REPLACEMENT,
        status="escalated",
    )
    proposed = _redline(
        contract_id=contract_id,
        clause_id=clause.id,
        replacement_text=_DROPPED_REPLACEMENT,
    )
    session = _mock_session(clause=clause)
    with (
        patch.object(
            script.redline_repo,
            "get_redlines_for_contract",
            new=AsyncMock(return_value=[decided, proposed]),
        ),
        patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)),
    ):
        manifest = await script.build_manifest(session, contract_id)

    candidate_ids = {c["redline_id"] for c in manifest["candidates"]}
    assert str(decided.id) not in candidate_ids
    assert str(proposed.id) in candidate_ids
    report_only_ids = {r["redline_id"] for r in manifest["report_only"]}
    assert str(decided.id) in report_only_ids


# ---------------------------------------------------------------------------
# Write mode: apply_manifest
# ---------------------------------------------------------------------------


def _manifest_for(contract_id: uuid.UUID, candidate: dict) -> dict:
    """Round-trips through JSON, same as a real dry-run manifest read back
    off disk in write mode -- an in-memory dict built straight from
    ``classify_proposed_redline``'s own return value could compare equal
    to itself for reasons that would not survive a real file (e.g. ``str``
    keys vs. ``uuid.UUID`` objects accidentally matching by identity)."""
    manifest = {
        "contract_id": str(contract_id),
        "generated_at": datetime.now(UTC).isoformat(),
        "candidates": [candidate],
        "skipped": [],
        "report_only": [],
        "no_change_excluded": [],
        "ineligible": [],
    }
    return json.loads(json.dumps(manifest))


@pytest.mark.asyncio
async def test_apply_writes_only_the_three_fields_and_preserves_everything_else(
    tmp_path: Path,
) -> None:
    contract_id = uuid.uuid4()
    clause = _clause()
    r = _redline(contract_id=contract_id, clause_id=clause.id)
    r.rationale = {"input_hash": "abc123", "something": "else"}
    r.objection_id = uuid.uuid4()
    r.counterparty_comment = "Original counterparty comment."

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        classified = await script.classify_proposed_redline(_mock_session(), r)
    assert classified["bucket"] == "candidate"
    manifest = _manifest_for(contract_id, classified)

    session = _mock_session()
    session.get_redline_for_update = None  # not used directly; patched below

    with (
        patch.object(
            script.redline_repo, "get_redline_for_update", new=AsyncMock(return_value=r)
        ),
        patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)),
    ):
        outcome = await script.apply_manifest(
            session, contract_id, manifest, tmp_path / "does-not-matter.jsonl"
        )

    assert [a["redline_id"] for a in outcome.applied] == [str(r.id)]
    assert outcome.rejected == []
    assert r.replacement_text == f"{_HEADING}\n\n{_DROPPED_REPLACEMENT}"
    # Untouched fields:
    assert r.rationale == {"input_hash": "abc123", "something": "else"}
    assert r.objection_id is not None
    assert r.counterparty_comment == "Original counterparty comment."
    assert r.status == "proposed"
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_apply_writes_a_log_entry_with_before_and_after(tmp_path: Path) -> None:
    contract_id = uuid.uuid4()
    clause = _clause()
    r = _redline(contract_id=contract_id, clause_id=clause.id)

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        classified = await script.classify_proposed_redline(_mock_session(), r)
    manifest = _manifest_for(contract_id, classified)
    log_path = tmp_path / "log.jsonl"

    session = _mock_session()
    with (
        patch.object(
            script.redline_repo, "get_redline_for_update", new=AsyncMock(return_value=r)
        ),
        patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)),
    ):
        await script.apply_manifest(session, contract_id, manifest, log_path)

    lines = log_path.read_text().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["redline_id"] == str(r.id)
    assert entry["before"]["replacement_text"] == _DROPPED_REPLACEMENT
    assert entry["after"]["replacement_text"] == f"{_HEADING}\n\n{_DROPPED_REPLACEMENT}"


@pytest.mark.asyncio
async def test_apply_rejects_a_row_decided_since_the_dry_run(tmp_path: Path) -> None:
    contract_id = uuid.uuid4()
    clause = _clause()
    r = _redline(contract_id=contract_id, clause_id=clause.id)

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        classified = await script.classify_proposed_redline(_mock_session(), r)
    manifest = _manifest_for(contract_id, classified)

    # Simulate a reviewer deciding the row between dry-run and apply.
    r.status = "accepted"

    session = _mock_session()
    with patch.object(
        script.redline_repo, "get_redline_for_update", new=AsyncMock(return_value=r)
    ):
        outcome = await script.apply_manifest(
            session, contract_id, manifest, tmp_path / "x.jsonl"
        )

    assert outcome.applied == []
    assert outcome.rejected[0]["reason"] == "no_longer_proposed"
    # untouched
    assert r.replacement_text == _DROPPED_REPLACEMENT


@pytest.mark.asyncio
async def test_apply_rejects_a_row_toggled_since_the_dry_run(tmp_path: Path) -> None:
    """status is still 'proposed' but the text itself moved (a toggle) --
    the field-equality check, not the status check alone, must catch
    this."""
    contract_id = uuid.uuid4()
    clause = _clause()
    r = _redline(contract_id=contract_id, clause_id=clause.id)

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        classified = await script.classify_proposed_redline(_mock_session(), r)
    manifest = _manifest_for(contract_id, classified)

    # Simulate a toggle: text moved, status unchanged.
    r.replacement_text = "Some other fallback text entirely."
    r.tracked_changes = _tracked_changes(_ORIGINAL, r.replacement_text)

    session = _mock_session()
    with patch.object(
        script.redline_repo, "get_redline_for_update", new=AsyncMock(return_value=r)
    ):
        outcome = await script.apply_manifest(
            session, contract_id, manifest, tmp_path / "x.jsonl"
        )

    assert outcome.applied == []
    assert outcome.rejected[0]["reason"] == "changed_since_manifest"


@pytest.mark.asyncio
async def test_apply_rejects_wrong_contract_row(tmp_path: Path) -> None:
    contract_id = uuid.uuid4()
    other_contract_id = uuid.uuid4()
    clause = _clause()
    r = _redline(contract_id=contract_id, clause_id=clause.id)

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        classified = await script.classify_proposed_redline(_mock_session(), r)
    manifest = _manifest_for(contract_id, classified)

    r.contract_id = other_contract_id  # row now belongs to a different contract

    session = _mock_session()
    with patch.object(
        script.redline_repo, "get_redline_for_update", new=AsyncMock(return_value=r)
    ):
        outcome = await script.apply_manifest(
            session, contract_id, manifest, tmp_path / "x.jsonl"
        )

    assert outcome.rejected[0]["reason"] == "wrong_contract"


@pytest.mark.asyncio
async def test_apply_manifest_for_wrong_contract_id_raises(tmp_path: Path) -> None:
    contract_id = uuid.uuid4()
    manifest = _manifest_for(
        uuid.uuid4(), {"redline_id": str(uuid.uuid4()), "before": {}, "after": {}}
    )
    session = _mock_session()
    with pytest.raises(ValueError):
        await script.apply_manifest(session, contract_id, manifest, tmp_path / "x.jsonl")


# ---------------------------------------------------------------------------
# CLI argument validation
# ---------------------------------------------------------------------------


def test_apply_without_manifest_is_rejected() -> None:
    parser = script.build_arg_parser()
    args = parser.parse_args(
        ["--contract-id", str(uuid.uuid4()), "--apply", "--log", "/tmp/x.jsonl"]
    )
    with pytest.raises(ValueError, match="requires both --manifest and --log"):
        script.validate_args(args)


def test_apply_without_log_is_rejected(tmp_path: Path) -> None:
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text("{}")
    parser = script.build_arg_parser()
    args = parser.parse_args(
        ["--contract-id", str(uuid.uuid4()), "--apply", "--manifest", str(manifest_path)]
    )
    with pytest.raises(ValueError, match="requires both --manifest and --log"):
        script.validate_args(args)


def test_dry_run_without_out_is_rejected() -> None:
    parser = script.build_arg_parser()
    args = parser.parse_args(["--contract-id", str(uuid.uuid4())])
    with pytest.raises(ValueError, match="requires --out"):
        script.validate_args(args)


def test_out_path_inside_repo_is_rejected() -> None:
    parser = script.build_arg_parser()
    inside = script.REPO_ROOT / "scratch-manifest.json"
    args = parser.parse_args(["--contract-id", str(uuid.uuid4()), "--out", str(inside)])
    with pytest.raises(ValueError, match="resolves inside the repository"):
        script.validate_args(args)


def test_repo_root_is_the_git_root_not_just_backend() -> None:
    """``REPO_ROOT`` must be the git root (``precedent/``), not
    ``backend/`` -- a path inside the git root but OUTSIDE ``backend/``
    must still be caught. Built independently of ``script.REPO_ROOT``
    itself, so a regression back to ``backend/`` wouldn't make this test
    vacuously pass."""
    independently_computed_git_root = Path(script.__file__).resolve().parents[2]
    assert script.REPO_ROOT == independently_computed_git_root

    outside_backend_but_inside_repo = (
        independently_computed_git_root / "scratch-outside-backend.json"
    )
    parser = script.build_arg_parser()
    args = parser.parse_args(
        ["--contract-id", str(uuid.uuid4()), "--out", str(outside_backend_but_inside_repo)]
    )
    with pytest.raises(ValueError, match="resolves inside the repository"):
        script.validate_args(args)


def test_manifest_path_outside_repo_is_accepted(tmp_path: Path) -> None:
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text("{}")
    log_path = tmp_path / "log.jsonl"
    parser = script.build_arg_parser()
    args = parser.parse_args(
        [
            "--contract-id",
            str(uuid.uuid4()),
            "--apply",
            "--manifest",
            str(manifest_path),
            "--log",
            str(log_path),
        ]
    )
    contract_id = script.validate_args(args)
    assert isinstance(contract_id, uuid.UUID)


def test_invalid_contract_id_is_rejected(tmp_path: Path) -> None:
    out_path = tmp_path / "out.json"
    parser = script.build_arg_parser()
    args = parser.parse_args(["--contract-id", "not-a-uuid", "--out", str(out_path)])
    with pytest.raises(ValueError, match="not a valid UUID"):
        script.validate_args(args)


# ---------------------------------------------------------------------------
# run_dry_run / run_apply / _main_async -- the CLI wiring itself, with the
# engine/session factory/settings all mocked. Never opens a real
# connection.
# ---------------------------------------------------------------------------


class _FakeAsyncCM:
    """A minimal async context manager returning *value* from __aenter__."""

    def __init__(self, value):
        self._value = value

    async def __aenter__(self):
        return self._value

    async def __aexit__(self, *exc_info):
        return False


@pytest.mark.asyncio
async def test_run_dry_run_begins_read_only_first_and_never_flushes_or_commits(
    tmp_path: Path,
) -> None:
    contract_id = uuid.uuid4()
    out_path = tmp_path / "manifest.json"
    conn = AsyncMock()
    conn.rollback = AsyncMock()
    engine = MagicMock()
    engine.connect = MagicMock(return_value=_FakeAsyncCM(conn))
    engine.dispose = AsyncMock()

    call_order: list[str] = []

    async def _fake_begin_read_only(_conn):
        call_order.append("begin_read_only")

    async def _fake_assert_namespace(_session):
        call_order.append("assert_namespace")
        return "precedent"

    fake_manifest = {
        "contract_id": str(contract_id),
        "candidates": [],
        "skipped": [],
        "report_only": [],
        "no_change_excluded": [],
        "ineligible": [],
    }

    with (
        patch.object(script, "get_settings", return_value=SimpleNamespace(database_url="x")),
        patch.object(script, "create_async_engine", return_value=engine),
        patch.object(script, "begin_read_only", new=_fake_begin_read_only),
        patch.object(script, "assert_namespace", new=_fake_assert_namespace),
        patch.object(script, "AsyncSession") as mock_session_cls,
        patch.object(script, "build_manifest", new=AsyncMock(return_value=fake_manifest)),
    ):
        fake_session = AsyncMock()
        fake_session.close = AsyncMock()
        fake_session.flush = AsyncMock()
        fake_session.commit = AsyncMock()
        mock_session_cls.return_value = fake_session

        exit_code = await script.run_dry_run(contract_id, out_path)

    assert exit_code == 0
    assert call_order == ["begin_read_only", "assert_namespace"]
    fake_session.flush.assert_not_called()
    fake_session.commit.assert_not_called()
    conn.rollback.assert_awaited_once()
    assert json.loads(out_path.read_text())["contract_id"] == str(contract_id)


@pytest.mark.asyncio
async def test_run_apply_commits_once_after_the_log_is_written(tmp_path: Path) -> None:
    contract_id = uuid.uuid4()
    clause = _clause()
    r = _redline(contract_id=contract_id, clause_id=clause.id)

    with patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)):
        classified = await script.classify_proposed_redline(_mock_session(), r)
    manifest = _manifest_for(contract_id, classified)
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    log_path = tmp_path / "log.jsonl"

    fake_session = AsyncMock()
    fake_session.commit = AsyncMock()
    factory = MagicMock(return_value=_FakeAsyncCM(fake_session))

    with (
        patch.object(script, "get_settings", return_value=SimpleNamespace(database_url="x")),
        patch.object(script, "init_db", new=MagicMock()),
        patch.object(script, "get_session_factory", return_value=factory),
        patch.object(script, "assert_namespace", new=AsyncMock(return_value="precedent")),
        patch.object(
            script.redline_repo, "get_redline_for_update", new=AsyncMock(return_value=r)
        ),
        patch.object(script.clause_repo, "get_clause", new=AsyncMock(return_value=clause)),
    ):
        exit_code = await script.run_apply(contract_id, manifest_path, log_path)

    assert exit_code == 0
    fake_session.commit.assert_awaited_once()
    assert log_path.exists()


@pytest.mark.asyncio
async def test_run_apply_rolls_back_without_committing_on_exception(tmp_path: Path) -> None:
    """An exception raised mid-``apply_manifest`` must never reach
    ``session.commit()`` -- the ``async with factory() as session`` block's
    own rollback-on-exception behaviour is what the real
    ``async_sessionmaker``-produced session provides; here the fake session
    only needs to prove ``commit`` was never reached."""
    contract_id = uuid.uuid4()
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps({"contract_id": str(contract_id), "candidates": []}))
    log_path = tmp_path / "log.jsonl"

    fake_session = AsyncMock()
    fake_session.commit = AsyncMock()
    factory = MagicMock(return_value=_FakeAsyncCM(fake_session))

    with (
        patch.object(script, "get_settings", return_value=SimpleNamespace(database_url="x")),
        patch.object(script, "init_db", new=MagicMock()),
        patch.object(script, "get_session_factory", return_value=factory),
        patch.object(script, "assert_namespace", new=AsyncMock(return_value="precedent")),
        patch.object(
            script,
            "apply_manifest",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ),
        pytest.raises(RuntimeError, match="boom"),
    ):
        await script.run_apply(contract_id, manifest_path, log_path)

    fake_session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_main_async_reports_migration_mismatch_cleanly(tmp_path: Path) -> None:
    """``run_dry_run`` itself is what converts a raw undefined-column
    ``DBAPIError`` into ``MigrationMismatchError`` (covered separately by
    ``test_main_async_reraises_dbapi_error_as_message_safe`` and
    ``_reraise_dbapi_error``'s own unit coverage below) -- this test
    exercises the layer above it: ``_main_async`` must catch that
    ``MigrationMismatchError``, print a clean message, and return exit
    code 1, regardless of which inner call raised it."""
    contract_id = uuid.uuid4()
    out_path = tmp_path / "manifest.json"

    with patch.object(
        script,
        "run_dry_run",
        new=AsyncMock(
            side_effect=script.MigrationMismatchError("migrate first")
        ),
    ):
        exit_code = await script._main_async(
            ["--contract-id", str(contract_id), "--out", str(out_path)]
        )

    assert exit_code == 1


@pytest.mark.asyncio
async def test_main_async_reraises_dbapi_error_as_message_safe() -> None:
    """``_reraise_dbapi_error`` must turn a non-migration ``DBAPIError``
    (which can carry real contract text in its ``[parameters: ...]``) into
    ``DatabaseOperationError``, whose own message never repeats the
    original."""
    sensitive = DBAPIError(
        "UPDATE redline SET replacement_text = %(x)s",
        {"x": "Super Secret Clause 9: the parties agree to pay $1,000,000."},
        Exception("constraint violation"),
    )
    with pytest.raises(script.DatabaseOperationError) as excinfo:
        script._reraise_dbapi_error(sensitive)
    assert "Secret Clause" not in str(excinfo.value)
    assert "1,000,000" not in str(excinfo.value)


def test_bad_args_return_2_without_touching_settings() -> None:
    with patch.object(script, "get_settings") as mock_get_settings:
        exit_code = asyncio_run_main_async(["--contract-id", "not-a-uuid"])
    mock_get_settings.assert_not_called()
    assert exit_code == 2


def asyncio_run_main_async(argv: list[str]) -> int:
    import asyncio

    return asyncio.run(script._main_async(argv))
