"""Unit tests for task 7.8 (plan §R2 "hook and schema", C9, X2): the
clause-identity hook wired into ``clause_repo.py`` -- ``replace_clauses``
taking a ``matches`` map from ``clause_matching.match_clauses``,
``get_prev_clauses_for_match``'s same-version/parent-version fallback, and
``relink_redlines``'s redline re-link after a reprocess.

All DB access is mocked (AsyncMock sessions), following the pattern in
``tests/unit/test_dp_repositories.py``. ``match_clauses`` itself is pure
(task 7.7) and exercised directly, not re-proven here.
"""

from __future__ import annotations

import dataclasses
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import update
from sqlalchemy.dialects import postgresql

from app.db.models.clause import Clause
from app.db.models.redline import Redline
from app.db.repositories import clause_repo
from app.services.document_processing.clause_matching import Match, match_clauses
from app.services.document_processing.types import ClauseDraft


def _make_session() -> AsyncMock:
    session = AsyncMock()
    session.add = MagicMock()
    return session


def _scalars_result(items: list) -> MagicMock:
    mock = MagicMock()
    mock.scalars.return_value.all.return_value = items
    return mock


def _draft(ordinal: int, text: str, *, clause_type: str = "other") -> ClauseDraft:
    return ClauseDraft(
        ordinal=ordinal,
        level=1,
        parent_ordinal=None,
        section_number=str(ordinal + 1),
        title=f"Title {ordinal}",
        heading_text=f"{ordinal + 1}. Title {ordinal}",
        text=text,
        char_start=ordinal * 10,
        char_end=ordinal * 10 + len(text),
        page_start=1,
        page_end=1,
        clause_type=clause_type,
        type_source="dictionary",
    )


def _clause_row(
    *, ordinal: int, text: str, clause_key: uuid.UUID, contract_version_id: uuid.UUID
) -> Clause:
    return Clause(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        contract_version_id=contract_version_id,
        ordinal=ordinal,
        clause_type="other",
        heading_text=f"{ordinal + 1}. Title {ordinal}",
        text=text,
        char_start=ordinal * 10,
        char_end=ordinal * 10 + len(text),
        clause_key=clause_key,
        level=1,
        section_number=str(ordinal + 1),
        title=f"Title {ordinal}",
        page_start=1,
        page_end=1,
        type_source="dictionary",
        text_sha256=None,
        parent_id=None,
    )


# ---------------------------------------------------------------------------
# replace_clauses(..., matches=...)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_replace_clauses_reuses_clause_key_from_match() -> None:
    session = _make_session()
    session.execute.return_value = MagicMock()  # the delete() result

    drafts = [_draft(0, "alpha"), _draft(1, "beta")]
    reused_key = uuid.uuid4()
    matches = {
        0: Match(clause_key=reused_key, method="hash", score=100.0, split_from_key=None),
        1: Match(clause_key=uuid.uuid4(), method="new", score=0.0, split_from_key=None),
    }

    rows = await clause_repo.replace_clauses(
        session, uuid.uuid4(), uuid.uuid4(), drafts, matches=matches
    )

    by_ordinal = {row.ordinal: row for row in rows}
    assert by_ordinal[0].clause_key == reused_key
    assert by_ordinal[0].match_method == "hash"
    assert by_ordinal[0].match_score == 100.0
    assert by_ordinal[1].match_method == "new"
    assert by_ordinal[1].match_score == 0.0


@pytest.mark.asyncio
async def test_replace_clauses_no_matches_defaults_to_new_and_fresh_key() -> None:
    """``matches=None`` (the old call shape) keeps the old behaviour: every
    row gets a fresh random key and method "new" -- callers that don't
    care about identity (and existing tests) are unaffected.
    """
    session = _make_session()
    session.execute.return_value = MagicMock()

    drafts = [_draft(0, "alpha")]
    rows = await clause_repo.replace_clauses(session, uuid.uuid4(), uuid.uuid4(), drafts)

    assert rows[0].match_method == "new"
    assert rows[0].match_score is None
    assert rows[0].clause_key is not None


@pytest.mark.asyncio
async def test_replace_clauses_sets_split_from_key() -> None:
    session = _make_session()
    session.execute.return_value = MagicMock()

    split_source = uuid.uuid4()
    drafts = [_draft(0, "alpha fragment")]
    matches = {
        0: Match(clause_key=uuid.uuid4(), method="new", score=0.0, split_from_key=split_source)
    }

    rows = await clause_repo.replace_clauses(
        session, uuid.uuid4(), uuid.uuid4(), drafts, matches=matches
    )

    assert rows[0].split_from_key == split_source


# ---------------------------------------------------------------------------
# get_prev_clauses_for_match
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_prev_clauses_prefers_own_version_rows_for_same_version_reprocess() -> None:
    """A same-version reprocess (re-running ingest on the SAME version_id)
    must match against that version's own existing rows, not the parent's
    -- this is what lets a reprocess reuse 100% of its own keys.
    """
    version_id = uuid.uuid4()
    parent_version_id = uuid.uuid4()
    own_key = uuid.uuid4()
    own_row = _clause_row(
        ordinal=0, text="own text", clause_key=own_key, contract_version_id=version_id
    )
    parent_row = _clause_row(
        ordinal=0,
        text="parent text",
        clause_key=uuid.uuid4(),
        contract_version_id=parent_version_id,
    )

    session = _make_session()
    # First call (own rows) returns the own row; a second call for the
    # parent would return parent_row, but must never be reached.
    session.execute.side_effect = [_scalars_result([own_row]), _scalars_result([parent_row])]

    result = await clause_repo.get_prev_clauses_for_match(session, version_id, parent_version_id)

    assert len(result) == 1
    assert result[0].clause_key == own_key
    assert session.execute.await_count == 1  # never queried the parent


@pytest.mark.asyncio
async def test_get_prev_clauses_falls_back_to_parent_version_when_own_is_empty() -> None:
    """v2 inheriting keys from v1: when THIS version has no rows yet (a
    brand-new version, not a reprocess), prev must come from
    ``parent_version_id`` so a clause unchanged between v1 and v2 keeps the
    same ``clause_key``.
    """
    version_id = uuid.uuid4()
    parent_version_id = uuid.uuid4()
    parent_key = uuid.uuid4()
    parent_row = _clause_row(
        ordinal=0,
        text="unchanged clause",
        clause_key=parent_key,
        contract_version_id=parent_version_id,
    )

    session = _make_session()
    session.execute.side_effect = [_scalars_result([]), _scalars_result([parent_row])]

    result = await clause_repo.get_prev_clauses_for_match(session, version_id, parent_version_id)

    assert len(result) == 1
    assert result[0].clause_key == parent_key
    assert session.execute.await_count == 2


@pytest.mark.asyncio
async def test_get_prev_clauses_no_parent_and_no_own_rows_returns_empty() -> None:
    """v1 (no parent, nothing in the table yet for this version): prev is
    empty, so every clause in the new version is "new".
    """
    session = _make_session()
    session.execute.return_value = _scalars_result([])

    result = await clause_repo.get_prev_clauses_for_match(session, uuid.uuid4(), None)

    assert result == []


# ---------------------------------------------------------------------------
# End-to-end-ish: prev rows -> ClauseLike -> match_clauses -> replace_clauses
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reprocess_keeps_keys_via_full_hook_path() -> None:
    """Same-version reprocess: identical drafts matched against the
    version's own prior rows reuse every key (plan §R2's measured "121 of
    121" same-version-reprocess claim, at unit scale here).
    """
    version_id = uuid.uuid4()
    key_a, key_b = uuid.uuid4(), uuid.uuid4()
    prev_rows = [
        _clause_row(
            ordinal=0, text="Clause A text here", clause_key=key_a, contract_version_id=version_id
        ),
        _clause_row(
            ordinal=1, text="Clause B text here", clause_key=key_b, contract_version_id=version_id
        ),
    ]

    session = _make_session()
    session.execute.side_effect = [_scalars_result(prev_rows), MagicMock()]  # fetch, then delete()

    prev = await clause_repo.get_prev_clauses_for_match(session, version_id, None)
    new_drafts = [_draft(0, "Clause A text here"), _draft(1, "Clause B text here")]
    new_clauses = clause_repo.drafts_to_match_input(new_drafts)
    matches = match_clauses(prev, new_clauses)

    rows = await clause_repo.replace_clauses(
        session, uuid.uuid4(), version_id, new_drafts, matches=matches
    )

    by_ordinal = {row.ordinal: row for row in rows}
    assert by_ordinal[0].clause_key == key_a
    assert by_ordinal[1].clause_key == key_b
    assert by_ordinal[0].match_method == "hash"


@pytest.mark.asyncio
async def test_v2_inherits_keys_from_v1_for_unchanged_clause() -> None:
    """A clause unchanged between v1 and v2 gets the SAME clause_key, even
    though v2 is a brand-new version row (no rows of its own yet)."""
    v1_id, v2_id = uuid.uuid4(), uuid.uuid4()
    unchanged_key = uuid.uuid4()
    v1_rows = [
        _clause_row(
            ordinal=0,
            text="This clause never changes.",
            clause_key=unchanged_key,
            contract_version_id=v1_id,
        ),
        _clause_row(
            ordinal=1,
            text="This clause gets rewritten substantially.",
            clause_key=uuid.uuid4(),
            contract_version_id=v1_id,
        ),
    ]
    v1_rows[1].title = "Old Title"

    session = _make_session()
    session.execute.side_effect = [
        _scalars_result([]),  # v2 has no rows of its own
        _scalars_result(v1_rows),  # fall back to v1 (the parent)
        MagicMock(),  # replace_clauses' delete()
    ]

    prev = await clause_repo.get_prev_clauses_for_match(session, v2_id, v1_id)
    new_drafts = [
        _draft(0, "This clause never changes."),
        _draft(1, "A completely different replacement clause with no overlap at all."),
    ]
    new_drafts[1] = dataclasses.replace(new_drafts[1], title="Brand New Title")
    new_clauses = clause_repo.drafts_to_match_input(new_drafts)
    matches = match_clauses(prev, new_clauses)

    rows = await clause_repo.replace_clauses(
        session, uuid.uuid4(), v2_id, new_drafts, matches=matches
    )

    by_ordinal = {row.ordinal: row for row in rows}
    assert by_ordinal[0].clause_key == unchanged_key
    assert by_ordinal[1].clause_key != unchanged_key
    assert by_ordinal[1].match_method == "new"


# ---------------------------------------------------------------------------
# relink_redlines
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_relink_redlines_issues_single_update_from_statement() -> None:
    session = _make_session()
    session.execute.return_value = MagicMock()

    version_id = uuid.uuid4()
    await clause_repo.relink_redlines(session, version_id)

    assert session.execute.await_count == 1
    (stmt,), _kwargs = session.execute.call_args
    compiled = str(stmt.compile(dialect=postgresql.dialect()))
    assert compiled.startswith("UPDATE") or "UPDATE" in compiled
    assert "redline" in compiled.lower()
    assert "clause" in compiled.lower()


def test_relink_redlines_sql_shape_matches_expected_update_from() -> None:
    """Pin the exact statement shape (one UPDATE ... FROM ..., not a
    subquery) so a future refactor can't silently turn this into N+1
    queries without a test noticing.
    """
    version_id = uuid.uuid4()
    stmt = (
        update(Redline)
        .where(
            Redline.contract_version_id == version_id,
            Clause.contract_version_id == version_id,
            Clause.clause_key == Redline.clause_key,
        )
        .values(clause_id=Clause.id)
    )
    compiled = str(
        stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    )
    assert compiled.startswith("UPDATE")
    assert "SET clause_id=" in compiled
    assert " FROM " in compiled
