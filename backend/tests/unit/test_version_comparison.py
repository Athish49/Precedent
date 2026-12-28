"""Unit tests for the version comparison workflow, redesigned per §R2
(task 9.1): per-version clause loading, clause_key alignment, 409 on an
unprocessed version, and the new `clauses`/`match_method`/`summary_counts`
response shape (replacing `clause_diffs`/`global_changes`)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.api.errors import AppError
from app.api.routes.versions import _get_session
from app.main import app
from app.workflows.version_comparison import VersionDiffResult, compare_versions

# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_contract(contract_id: uuid.UUID) -> SimpleNamespace:
    return SimpleNamespace(id=contract_id)


def _make_version(version_id: uuid.UUID, contract_id: uuid.UUID, number: int, text: str):
    return SimpleNamespace(
        id=version_id, contract_id=contract_id, version_number=number, canonical_text=text
    )


def _make_clause_row(
    contract_id: uuid.UUID,
    *,
    clause_key: uuid.UUID,
    ordinal: int = 0,
    level: int = 1,
    parent_id: uuid.UUID | None = None,
    text: str = "Clause text.",
    char_start: int = 0,
    char_end: int = 50,
    row_id: uuid.UUID | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=row_id if row_id is not None else uuid.uuid4(),
        contract_id=contract_id,
        clause_type="indemnification",
        heading_text="Indemnification",
        title=None,
        section_number=None,
        ordinal=ordinal,
        level=level,
        parent_id=parent_id,
        clause_key=clause_key,
        text=text,
        char_start=char_start,
        char_end=char_end,
    )


def _execute_side_effects(*versions) -> list[MagicMock]:
    results = []
    for v in versions:
        r = MagicMock()
        r.scalar_one_or_none.return_value = v
        results.append(r)
    return results


def _patch_compare(
    *,
    contract: SimpleNamespace | None,
    version_a,
    version_b,
    clauses_a: list,
    clauses_b: list,
):
    """Patch the three DB-facing calls `compare_versions` makes, with
    per-version-id clause lists (the whole point of the redesign: each
    side is loaded independently by its own version_id)."""

    async def _get_clauses(session, contract_id, *, level="top", version_id=None):
        if version_id == (version_a.id if version_a else None):
            return clauses_a
        if version_id == (version_b.id if version_b else None):
            return clauses_b
        return []

    return (
        patch(
            "app.workflows.version_comparison.contract_repo.get_contract",
            new_callable=AsyncMock,
            return_value=contract,
        ),
        patch(
            "app.workflows.version_comparison.clause_repo.get_clauses_for_contract",
            side_effect=_get_clauses,
        ),
    )


# ── Async workflow tests ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_identical_versions_all_unchanged() -> None:
    """Identical clauses on both sides → all clauses unchanged, no insert/delete/moved."""
    contract_id = uuid.uuid4()
    v_a_id = uuid.uuid4()
    v_b_id = uuid.uuid4()
    key = uuid.uuid4()
    text = "This is clause one text here."

    mock_contract = _make_contract(contract_id)
    version_a = _make_version(v_a_id, contract_id, 1, text)
    version_b = _make_version(v_b_id, contract_id, 2, text)
    clause_a = _make_clause_row(contract_id, clause_key=key, text=text, char_end=len(text))
    clause_b = _make_clause_row(contract_id, clause_key=key, text=text, char_end=len(text))

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(side_effect=_execute_side_effects(version_a, version_b))

    p1, p2 = _patch_compare(
        contract=mock_contract,
        version_a=version_a,
        version_b=version_b,
        clauses_a=[clause_a],
        clauses_b=[clause_b],
    )
    with p1, p2:
        result = await compare_versions(mock_session, contract_id, v_a_id, v_b_id)

    assert result.contract_id == contract_id
    assert result.v_a == v_a_id
    assert result.v_b == v_b_id
    assert result.match_method == "clause_key"
    assert all(c.change == "unchanged" for c in result.clauses)
    assert result.summary_counts == {"unchanged": 1}


@pytest.mark.asyncio
async def test_modified_version_produces_modified_clause() -> None:
    """Same clause_key, changed text → 'modified' with non-empty word-mode changes."""
    contract_id = uuid.uuid4()
    v_a_id = uuid.uuid4()
    v_b_id = uuid.uuid4()
    key = uuid.uuid4()
    text_a = "The vendor shall indemnify the client against all claims."
    text_b = "The vendor shall indemnify and hold harmless the client against all claims."

    mock_contract = _make_contract(contract_id)
    version_a = _make_version(v_a_id, contract_id, 1, text_a)
    version_b = _make_version(v_b_id, contract_id, 2, text_b)
    clause_a = _make_clause_row(contract_id, clause_key=key, text=text_a, char_end=len(text_a))
    clause_b = _make_clause_row(contract_id, clause_key=key, text=text_b, char_end=len(text_b))

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(side_effect=_execute_side_effects(version_a, version_b))

    p1, p2 = _patch_compare(
        contract=mock_contract,
        version_a=version_a,
        version_b=version_b,
        clauses_a=[clause_a],
        clauses_b=[clause_b],
    )
    with p1, p2:
        result = await compare_versions(mock_session, contract_id, v_a_id, v_b_id)

    modified = [c for c in result.clauses if c.change == "modified"]
    assert len(modified) == 1
    assert modified[0].changes  # word-mode diff produced change entries
    ops = {ch["op"] for ch in modified[0].changes}
    assert "insert" in ops or "delete" in ops


@pytest.mark.asyncio
async def test_parent_lead_in_trimmed_child_edit_not_double_reported() -> None:
    """A parent clause's `Clause.text` spans its full subtree (confirmed
    empirically against `document_processing.sections.segment`'s actual
    behaviour), so `compare_versions` must trim it back to the parent's
    own lead-in before diffing -- otherwise editing only the child would
    also mark the parent 'modified' with the same word diff repeated."""
    contract_id = uuid.uuid4()
    v_a_id = uuid.uuid4()
    v_b_id = uuid.uuid4()
    parent_key = uuid.uuid4()
    child_key = uuid.uuid4()
    parent_row_id = uuid.uuid4()

    lead_in = "1. Indemnification. "
    child_text_old = "The vendor shall indemnify the client."
    child_text_new = "The vendor shall indemnify and hold harmless the client."
    # The parent's own `text`/`char_end` span the WHOLE subtree, exactly as
    # `sections.segment` actually produces it.
    parent_text_old = lead_in + child_text_old
    parent_text_new = lead_in + child_text_new

    mock_contract = _make_contract(contract_id)
    version_a = _make_version(v_a_id, contract_id, 1, parent_text_old)
    version_b = _make_version(v_b_id, contract_id, 2, parent_text_new)

    parent_a = _make_clause_row(
        contract_id,
        clause_key=parent_key,
        ordinal=0,
        level=1,
        text=parent_text_old,
        char_start=0,
        char_end=len(parent_text_old),
        row_id=parent_row_id,
    )
    child_a = _make_clause_row(
        contract_id,
        clause_key=child_key,
        ordinal=1,
        level=2,
        parent_id=parent_row_id,
        text=child_text_old,
        char_start=len(lead_in),
        char_end=len(parent_text_old),
    )
    parent_b = _make_clause_row(
        contract_id,
        clause_key=parent_key,
        ordinal=0,
        level=1,
        text=parent_text_new,
        char_start=0,
        char_end=len(parent_text_new),
        row_id=parent_row_id,
    )
    child_b = _make_clause_row(
        contract_id,
        clause_key=child_key,
        ordinal=1,
        level=2,
        parent_id=parent_row_id,
        text=child_text_new,
        char_start=len(lead_in),
        char_end=len(parent_text_new),
    )

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(side_effect=_execute_side_effects(version_a, version_b))

    p1, p2 = _patch_compare(
        contract=mock_contract,
        version_a=version_a,
        version_b=version_b,
        clauses_a=[parent_a, child_a],
        clauses_b=[parent_b, child_b],
    )
    with p1, p2:
        result = await compare_versions(mock_session, contract_id, v_a_id, v_b_id)

    by_key = {c.clause_key: c for c in result.clauses}
    assert by_key[child_key].change == "modified"
    assert by_key[child_key].parent_key == parent_key
    assert by_key[child_key].changes  # word diff present on the child

    assert by_key[parent_key].change == "unchanged"
    assert by_key[parent_key].changes == []


@pytest.mark.asyncio
async def test_parent_id_resolves_to_distinct_parent_keys_at_boundary() -> None:
    """An inserted clause as the last child of P vs. a new top-level
    sibling placed right after P must resolve to different `parent_key`
    values -- exercising `_rows_to_nodes`' `parent_id` -> `clause_key`
    resolution at exactly the tree boundary the matcher/aligner must not
    blur."""
    contract_id = uuid.uuid4()
    v_a_id = uuid.uuid4()
    v_b_id = uuid.uuid4()
    p_key = uuid.uuid4()
    p_row_id = uuid.uuid4()
    child_key = uuid.uuid4()
    new_child_key = uuid.uuid4()
    new_sibling_key = uuid.uuid4()

    mock_contract = _make_contract(contract_id)
    version_a = _make_version(v_a_id, contract_id, 1, "old text")
    version_b = _make_version(v_b_id, contract_id, 2, "new text")

    parent_row = _make_clause_row(
        contract_id, clause_key=p_key, ordinal=0, level=1, row_id=p_row_id, text="P lead-in."
    )
    existing_child = _make_clause_row(
        contract_id,
        clause_key=child_key,
        ordinal=1,
        level=2,
        parent_id=p_row_id,
        text="Existing child.",
    )
    clauses_a = [parent_row, existing_child]

    parent_row_b = _make_clause_row(
        contract_id, clause_key=p_key, ordinal=0, level=1, row_id=p_row_id, text="P lead-in."
    )
    existing_child_b = _make_clause_row(
        contract_id,
        clause_key=child_key,
        ordinal=1,
        level=2,
        parent_id=p_row_id,
        text="Existing child.",
    )
    new_last_child = _make_clause_row(
        contract_id,
        clause_key=new_child_key,
        ordinal=2,
        level=2,
        parent_id=p_row_id,
        text="New last child of P.",
    )
    new_top_level_sibling = _make_clause_row(
        contract_id,
        clause_key=new_sibling_key,
        ordinal=3,
        level=1,
        parent_id=None,
        text="New top-level sibling right after P.",
    )
    clauses_b = [parent_row_b, existing_child_b, new_last_child, new_top_level_sibling]

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(side_effect=_execute_side_effects(version_a, version_b))

    p1, p2 = _patch_compare(
        contract=mock_contract,
        version_a=version_a,
        version_b=version_b,
        clauses_a=clauses_a,
        clauses_b=clauses_b,
    )
    with p1, p2:
        result = await compare_versions(mock_session, contract_id, v_a_id, v_b_id)

    by_key = {c.clause_key: c for c in result.clauses}
    assert by_key[new_child_key].change == "inserted"
    assert by_key[new_child_key].parent_key == p_key
    assert by_key[new_child_key].level == 2

    assert by_key[new_sibling_key].change == "inserted"
    assert by_key[new_sibling_key].parent_key is None
    assert by_key[new_sibling_key].level == 1

    assert by_key[new_child_key].parent_key != by_key[new_sibling_key].parent_key


@pytest.mark.asyncio
async def test_version_with_no_clauses_raises_409() -> None:
    """A version with zero clauses (not yet processed) → 409 version_not_processed,
    not a silently wrong empty/all-inserted comparison (fail-safe direction)."""
    contract_id = uuid.uuid4()
    v_a_id = uuid.uuid4()
    v_b_id = uuid.uuid4()

    mock_contract = _make_contract(contract_id)
    version_a = _make_version(v_a_id, contract_id, 1, "some text")
    version_b = _make_version(v_b_id, contract_id, 2, "some text")

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(side_effect=_execute_side_effects(version_a, version_b))

    p1, p2 = _patch_compare(
        contract=mock_contract,
        version_a=version_a,
        version_b=version_b,
        clauses_a=[],
        clauses_b=[_make_clause_row(contract_id, clause_key=uuid.uuid4())],
    )
    with p1, p2:
        with pytest.raises(AppError) as exc_info:
            await compare_versions(mock_session, contract_id, v_a_id, v_b_id)

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "version_not_processed"


@pytest.mark.asyncio
async def test_unknown_contract_raises_404() -> None:
    """Unknown contract_id raises AppError(404, 'contract_not_found', ...)."""
    mock_session = AsyncMock()

    with patch(
        "app.workflows.version_comparison.contract_repo.get_contract",
        new_callable=AsyncMock,
        return_value=None,
    ):
        with pytest.raises(AppError) as exc_info:
            await compare_versions(mock_session, uuid.uuid4(), uuid.uuid4(), uuid.uuid4())

    assert exc_info.value.status_code == 404
    assert exc_info.value.code == "contract_not_found"


@pytest.mark.asyncio
async def test_unknown_version_a_raises_404() -> None:
    """Unknown v_a raises AppError(404, 'version_not_found', ...)."""
    contract_id = uuid.uuid4()
    mock_contract = _make_contract(contract_id)

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(side_effect=_execute_side_effects(None))

    with patch(
        "app.workflows.version_comparison.contract_repo.get_contract",
        new_callable=AsyncMock,
        return_value=mock_contract,
    ):
        with pytest.raises(AppError) as exc_info:
            await compare_versions(mock_session, contract_id, uuid.uuid4(), uuid.uuid4())

    assert exc_info.value.status_code == 404
    assert exc_info.value.code == "version_not_found"


@pytest.mark.asyncio
async def test_determinism_of_compare_versions() -> None:
    """Running the same comparison twice gives byte-identical serialized results."""
    import dataclasses
    import json

    contract_id = uuid.uuid4()
    v_a_id = uuid.uuid4()
    v_b_id = uuid.uuid4()
    k1, k2, k3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    mock_contract = _make_contract(contract_id)
    version_a = _make_version(v_a_id, contract_id, 1, "text")
    version_b = _make_version(v_b_id, contract_id, 2, "text")
    clauses_a = [
        _make_clause_row(contract_id, clause_key=k1, ordinal=0, text="Alpha."),
        _make_clause_row(contract_id, clause_key=k2, ordinal=1, text="Beta."),
    ]
    clauses_b = [
        _make_clause_row(contract_id, clause_key=k2, ordinal=0, text="Beta modified."),
        _make_clause_row(contract_id, clause_key=k3, ordinal=1, text="Gamma, new."),
    ]

    async def run():
        mock_session = AsyncMock()
        mock_session.execute = AsyncMock(side_effect=_execute_side_effects(version_a, version_b))
        p1, p2 = _patch_compare(
            contract=mock_contract,
            version_a=version_a,
            version_b=version_b,
            clauses_a=clauses_a,
            clauses_b=clauses_b,
        )
        with p1, p2:
            result = await compare_versions(mock_session, contract_id, v_a_id, v_b_id)
        return json.dumps(dataclasses.asdict(result), sort_keys=True, default=str)

    r1 = await run()
    r2 = await run()
    assert r1 == r2


# ── HTTP route test ───────────────────────────────────────────────────────────

_mock_http_session = AsyncMock()


async def _override_session():
    yield _mock_http_session


client = TestClient(app, raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _override_get_session():
    app.dependency_overrides[_get_session] = _override_session
    try:
        yield
    finally:
        app.dependency_overrides.pop(_get_session, None)


def test_diff_endpoint_200() -> None:
    """GET /api/versions/diff returns 200 with the new response shape."""
    contract_id = uuid.uuid4()
    v_a_id = uuid.uuid4()
    v_b_id = uuid.uuid4()

    fake_result = VersionDiffResult(
        contract_id=contract_id,
        v_a=v_a_id,
        v_b=v_b_id,
        v_a_number=1,
        v_b_number=2,
        clauses=[],
        match_method="clause_key",
        summary_counts={},
    )

    with patch(
        "app.api.routes.versions.version_comparison.compare_versions",
        new_callable=AsyncMock,
        return_value=fake_result,
    ):
        response = client.get(
            "/api/versions/diff",
            params={
                "contract_id": str(contract_id),
                "v_a": str(v_a_id),
                "v_b": str(v_b_id),
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["contract_id"] == str(contract_id)
    assert body["v_a"] == str(v_a_id)
    assert body["v_b"] == str(v_b_id)
    assert body["v_a_number"] == 1
    assert body["v_b_number"] == 2
    assert body["clauses"] == []
    assert body["match_method"] == "clause_key"
    assert body["summary_counts"] == {}
    assert "global_changes" not in body
    assert "clause_diffs" not in body


def test_diff_endpoint_200_with_modified_and_inserted_clause() -> None:
    """GET /api/versions/diff validates a non-empty result -- a 'modified'
    pair with real `old`/`new`/`changes`, and an inserted clause with
    `old=None` -- through `VersionDiffResponse.model_validate`, not just
    the empty-list happy path."""
    from app.workflows.version_comparison import ClauseComparison, ClauseSnapshot

    contract_id = uuid.uuid4()
    v_a_id = uuid.uuid4()
    v_b_id = uuid.uuid4()

    def _snap(ordinal: int) -> ClauseSnapshot:
        return ClauseSnapshot(
            clause_id=uuid.uuid4(),
            clause_type="indemnification",
            heading_text="Indemnification",
            title=None,
            section_number="1",
            ordinal=ordinal,
            level=1,
            text="some clause text",
            char_start=0,
            char_end=50,
        )

    fake_result = VersionDiffResult(
        contract_id=contract_id,
        v_a=v_a_id,
        v_b=v_b_id,
        v_a_number=1,
        v_b_number=2,
        clauses=[
            ClauseComparison(
                clause_key=uuid.uuid4(),
                change="modified",
                renumbered=False,
                old=_snap(0),
                new=_snap(0),
                parent_key=None,
                level=1,
                changes=[
                    {
                        "op": "insert",
                        "text": "and hold harmless ",
                        "old_start": -1,
                        "old_end": -1,
                        "new_start": 10,
                        "new_end": 29,
                    }
                ],
            ),
            ClauseComparison(
                clause_key=uuid.uuid4(),
                change="inserted",
                renumbered=False,
                old=None,
                new=_snap(1),
                parent_key=None,
                level=1,
                changes=[],
            ),
        ],
        match_method="clause_key",
        summary_counts={"modified": 1, "inserted": 1},
    )

    with patch(
        "app.api.routes.versions.version_comparison.compare_versions",
        new_callable=AsyncMock,
        return_value=fake_result,
    ):
        response = client.get(
            "/api/versions/diff",
            params={
                "contract_id": str(contract_id),
                "v_a": str(v_a_id),
                "v_b": str(v_b_id),
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert len(body["clauses"]) == 2
    modified_entry = next(c for c in body["clauses"] if c["change"] == "modified")
    assert modified_entry["old"] is not None
    assert modified_entry["changes"][0]["op"] == "insert"
    inserted_entry = next(c for c in body["clauses"] if c["change"] == "inserted")
    assert inserted_entry["old"] is None
    assert inserted_entry["new"] is not None
    assert body["summary_counts"] == {"modified": 1, "inserted": 1}


def test_diff_endpoint_409_on_unprocessed_version() -> None:
    """GET /api/versions/diff surfaces the workflow's 409 version_not_processed."""
    contract_id = uuid.uuid4()
    v_a_id = uuid.uuid4()
    v_b_id = uuid.uuid4()

    with patch(
        "app.api.routes.versions.version_comparison.compare_versions",
        new_callable=AsyncMock,
        side_effect=AppError(409, "version_not_processed", "not processed"),
    ):
        response = client.get(
            "/api/versions/diff",
            params={
                "contract_id": str(contract_id),
                "v_a": str(v_a_id),
                "v_b": str(v_b_id),
            },
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "version_not_processed"
