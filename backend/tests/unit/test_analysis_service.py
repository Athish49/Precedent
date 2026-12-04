"""Tests for S2 analysis service — orchestration and persistence (T-044)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from app.api.errors import AppError
from app.schemas.analysis import AnalysisResult, RiskDTO
from app.services.contract_analysis.models import AnalysisFlag
from app.services.contract_analysis.scoring import WEIGHTS_VERSION

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _contract(paper_origin: str = "own", contract_type: str = "nda") -> MagicMock:
    c = MagicMock()
    c.id = uuid.uuid4()
    c.paper_origin = paper_origin
    c.contract_type = contract_type
    c.status = "processing"
    # None, not an auto-generated MagicMock attribute: task 5.3's ingest-
    # warnings/field-confidence lookups key off this being a real UUID or
    # genuinely absent, and most of these tests don't care about version
    # tracking at all.
    c.current_version_id = None
    return c


def _flag_orm(contract_id: uuid.UUID, flag_type: str = "missing") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=None,
        flag_type=flag_type,
        severity="high",
        source="deterministic",
        char_start=None,
        char_end=None,
        detail={"clause_type": "indemnification"},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
    )


def _risk_orm(contract_id: uuid.UUID, score: float = 9.0) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        contract_id=contract_id,
        score=score,
        max_clause_severity="high",
        weights_version=WEIGHTS_VERSION,
    )


def _analysis_flag(contract_id: uuid.UUID, clause_type: str = "indemnification") -> AnalysisFlag:
    return AnalysisFlag(
        contract_id=contract_id,
        flag_type="missing",
        severity="high",
        source="deterministic",
        clause_type=clause_type,
    )


def _mock_resolve(rules: list | None = None):
    """Return a coroutine mock for resolve() that yields a ResolveResponse-like object."""
    response = MagicMock()
    response.rules = rules or []
    response.pinned_version_ids = []
    response.context_notices = []
    return AsyncMock(return_value=response)


def _mock_session() -> AsyncMock:
    session = AsyncMock()
    session.commit = AsyncMock()
    return session


def _run(contract_id: uuid.UUID, *, input_hash: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        contract_id=contract_id,
        contract_version_id=None,
        status="running",
        is_current=False,
        input_hash=input_hash,
        # pending_fixes.md #3: real AnalysisRun rows have this column now;
        # defaults to None here same as a run predating the migration.
        detail=None,
    )


def _setup_run_mocks(mock_ar: MagicMock, contract_id: uuid.UUID) -> SimpleNamespace:
    """Task 4.3: every test driving ``analyze()`` to a successful persist
    needs these — ``list_runs`` empty (no cache hit), a fresh ``running``
    row from ``create_run``, and ``complete_run``/``fail_run`` as no-op
    passthroughs so the function under test can inspect the same object it
    created."""
    run = _run(contract_id)
    mock_ar.list_runs = AsyncMock(return_value=[])
    mock_ar.create_run = AsyncMock(return_value=run)
    mock_ar.complete_run = AsyncMock(side_effect=lambda _session, r: r)
    mock_ar.fail_run = AsyncMock(side_effect=lambda _session, r: r)
    return run


# ---------------------------------------------------------------------------
# analyze() — happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_analyze_returns_analysis_result() -> None:
    contract_id = uuid.uuid4()
    contract = _contract()
    flag_row = _flag_orm(contract_id)
    risk_row = _risk_orm(contract_id)

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", _mock_resolve()),
        patch("app.services.contract_analysis.service.playbook_repo") as mock_pb,
        patch("app.services.contract_analysis.service.taxonomy_repo") as mock_tf,
        patch("app.services.contract_analysis.service.run_layer1", return_value=[]),
        patch("app.services.contract_analysis.service.match_clauses_to_rules", return_value=[]),
        patch("app.services.contract_analysis.service.run_layer2", return_value=([], [])),
        patch("app.services.contract_analysis.service.score_flags") as mock_score,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[MagicMock(level=1)])
        mock_pb.list_red_lines_for_playbook = AsyncMock(return_value=[])
        mock_pb.list_global_red_lines = AsyncMock(return_value=[])
        mock_tf.list_clause_families = AsyncMock(return_value=[])
        _setup_run_mocks(mock_ar, contract_id)
        mock_ar.bulk_create_flags = AsyncMock(return_value=[flag_row])
        mock_ar.create_risk_score = AsyncMock(return_value=risk_row)

        from app.services.contract_analysis.scoring import ContractScore
        mock_score.return_value = ContractScore(
            score=9.0,
            max_clause_severity="high",
            weights_version=WEIGHTS_VERSION,
            contract_id=contract_id,
        )

        from app.services.contract_analysis import service
        result = await service.analyze(_mock_session(), contract_id)

    assert isinstance(result, AnalysisResult)
    assert isinstance(result.risk, RiskDTO)
    assert result.risk.score == 9.0


@pytest.mark.asyncio
async def test_analyze_flags_appear_in_result() -> None:
    contract_id = uuid.uuid4()
    contract = _contract()
    flag_row = _flag_orm(contract_id, flag_type="missing")
    risk_row = _risk_orm(contract_id, score=0.0)

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", _mock_resolve()),
        patch("app.services.contract_analysis.service.playbook_repo") as mock_pb,
        patch("app.services.contract_analysis.service.taxonomy_repo") as mock_tf,
        patch("app.services.contract_analysis.service.run_layer1", return_value=[]),
        patch("app.services.contract_analysis.service.match_clauses_to_rules", return_value=[]),
        patch("app.services.contract_analysis.service.run_layer2", return_value=([], [])),
        patch("app.services.contract_analysis.service.score_flags") as mock_score,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[MagicMock(level=1)])
        mock_pb.list_red_lines_for_playbook = AsyncMock(return_value=[])
        mock_pb.list_global_red_lines = AsyncMock(return_value=[])
        mock_tf.list_clause_families = AsyncMock(return_value=[])
        _setup_run_mocks(mock_ar, contract_id)
        mock_ar.bulk_create_flags = AsyncMock(return_value=[flag_row])
        mock_ar.create_risk_score = AsyncMock(return_value=risk_row)

        from app.services.contract_analysis.scoring import ContractScore
        mock_score.return_value = ContractScore(
            score=0.0,
            max_clause_severity=None,
            weights_version=WEIGHTS_VERSION,
            contract_id=contract_id,
        )

        from app.services.contract_analysis import service
        result = await service.analyze(_mock_session(), contract_id)

    assert len(result.flags) == 1
    assert result.flags[0].flag_type == "missing"


@pytest.mark.asyncio
async def test_analyze_partitions_levels_and_threads_descendant_families() -> None:
    """Task 5.1: `analyze()` fetches every level, but only the level-1
    clause ever reaches `match_clauses_to_rules`/`run_layer2`/the input
    hash -- the level>=2 one is only seen by `run_layer1`'s `all_clauses`
    and folded into `descendant_families_by_clause`."""
    contract_id = uuid.uuid4()
    contract = _contract()
    top = SimpleNamespace(
        id=uuid.uuid4(),
        parent_id=None,
        level=1,
        clause_type="governing_law",
        issue_keys=None,
        text="Top clause text.",
        text_sha256="top-hash",
    )
    child = SimpleNamespace(
        id=uuid.uuid4(),
        parent_id=top.id,
        level=2,
        clause_type="dispute_resolution",
        issue_keys=None,
        text="Child clause text.",
        text_sha256="child-hash",
    )
    risk_row = _risk_orm(contract_id, score=0.0)

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", _mock_resolve()),
        patch("app.services.contract_analysis.service.playbook_repo") as mock_pb,
        patch("app.services.contract_analysis.service.taxonomy_repo") as mock_tf,
        patch("app.services.contract_analysis.service.run_layer1", return_value=[]) as mock_l1,
        patch(
            "app.services.contract_analysis.service.match_clauses_to_rules", return_value=[]
        ) as mock_match,
        patch(
            "app.services.contract_analysis.service.run_layer2", return_value=([], [])
        ) as mock_l2,
        patch("app.services.contract_analysis.service.score_flags") as mock_score,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[top, child])
        mock_pb.list_red_lines_for_playbook = AsyncMock(return_value=[])
        mock_pb.list_global_red_lines = AsyncMock(return_value=[])
        mock_tf.list_clause_families = AsyncMock(return_value=[])
        _setup_run_mocks(mock_ar, contract_id)
        mock_ar.bulk_create_flags = AsyncMock(return_value=[])
        mock_ar.create_risk_score = AsyncMock(return_value=risk_row)

        from app.services.contract_analysis.scoring import ContractScore

        mock_score.return_value = ContractScore(
            score=0.0,
            max_clause_severity=None,
            weights_version=WEIGHTS_VERSION,
            contract_id=contract_id,
        )

        from app.services.contract_analysis import service

        await service.analyze(_mock_session(), contract_id)

    # match_clauses_to_rules sees only the level-1 clause (run_layer2 only
    # ever sees whatever match_clauses_to_rules returns, mocked to [] here).
    match_args = mock_match.call_args.args
    assert match_args[0] == [top]
    assert mock_l2.call_args.args[2] == []

    # run_layer1 receives all_clauses containing both, and a
    # descendant_families_by_clause mapping the child's family onto top.id.
    l1_kwargs = mock_l1.call_args.kwargs
    assert l1_kwargs["all_clauses"] == [top, child]
    assert l1_kwargs["descendant_families_by_clause"] == {
        top.id: frozenset({"dispute_resolution"})
    }

    # match_clauses_to_rules also received that same descendant map.
    assert match_args[2] == {top.id: frozenset({"dispute_resolution"})}


@pytest.mark.asyncio
async def test_analyze_contract_not_found_raises_404() -> None:
    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
    ):
        mock_cr.get_contract = AsyncMock(return_value=None)

        from app.services.contract_analysis import service
        with pytest.raises(AppError) as exc_info:
            await service.analyze(_mock_session(), uuid.uuid4())

    assert exc_info.value.status_code == 404


# ---------------------------------------------------------------------------
# clause_type preserved in detail
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_analyze_clause_type_folded_into_detail() -> None:
    """clause_type must appear in flag.detail — the DB row has no clause_type column."""
    contract_id = uuid.uuid4()
    contract = _contract()
    layer1_flag = _analysis_flag(contract_id, clause_type="termination")
    risk_row = _risk_orm(contract_id, score=9.0)

    captured_flags: list = []

    async def _capture_bulk_create(_session, flags):
        captured_flags.extend(flags)
        # Return SimpleNamespace rows that FlagDTO.model_validate can read
        rows = [
            SimpleNamespace(
                id=uuid.uuid4(),
                contract_id=f.contract_id,
                clause_id=f.clause_id,
                flag_type=f.flag_type,
                severity=f.severity,
                source=f.source,
                char_start=f.char_start,
                char_end=f.char_end,
                detail=f.detail,
                matched_rule_id=f.matched_rule_id,
                created_at=datetime.now(UTC),
            )
            for f in flags
        ]
        return rows

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", _mock_resolve()),
        patch("app.services.contract_analysis.service.playbook_repo") as mock_pb,
        patch("app.services.contract_analysis.service.taxonomy_repo") as mock_tf,
        patch("app.services.contract_analysis.service.run_layer1", return_value=[layer1_flag]),
        patch("app.services.contract_analysis.service.match_clauses_to_rules", return_value=[]),
        patch("app.services.contract_analysis.service.run_layer2", return_value=([], [])),
        patch("app.services.contract_analysis.service.score_flags") as mock_score,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[MagicMock(level=1)])
        mock_pb.list_red_lines_for_playbook = AsyncMock(return_value=[])
        mock_pb.list_global_red_lines = AsyncMock(return_value=[])
        mock_tf.list_clause_families = AsyncMock(return_value=[])
        _setup_run_mocks(mock_ar, contract_id)
        mock_ar.bulk_create_flags = _capture_bulk_create
        mock_ar.create_risk_score = AsyncMock(return_value=risk_row)

        from app.services.contract_analysis.scoring import ContractScore
        mock_score.return_value = ContractScore(
            score=9.0,
            max_clause_severity="high",
            weights_version=WEIGHTS_VERSION,
            contract_id=contract_id,
        )

        from app.services.contract_analysis import service
        await service.analyze(_mock_session(), contract_id)

    assert len(captured_flags) == 1
    assert captured_flags[0].detail.get("clause_type") == "termination"


@pytest.mark.asyncio
async def test_analyze_copies_clause_key_onto_persisted_flag() -> None:
    """Task 5.5: `flag.clause_key` is copied from the clause the flag cites,
    looked up by `clause_id` — not threaded through `AnalysisFlag` itself."""
    contract_id = uuid.uuid4()
    contract = _contract()
    clause_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    clause = SimpleNamespace(id=clause_id, clause_key=clause_key, text="Some text.", level=1)
    layer1_flag = _analysis_flag(contract_id, clause_type="termination")
    layer1_flag.clause_id = clause_id

    captured_flags: list = []

    async def _capture_bulk_create(_session, flags):
        captured_flags.extend(flags)
        return []

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", _mock_resolve()),
        patch("app.services.contract_analysis.service.playbook_repo") as mock_pb,
        patch("app.services.contract_analysis.service.taxonomy_repo") as mock_tf,
        patch("app.services.contract_analysis.service.run_layer1", return_value=[layer1_flag]),
        patch("app.services.contract_analysis.service.match_clauses_to_rules", return_value=[]),
        patch("app.services.contract_analysis.service.run_layer2", return_value=([], [])),
        patch("app.services.contract_analysis.service.score_flags") as mock_score,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[clause])
        mock_pb.list_red_lines_for_playbook = AsyncMock(return_value=[])
        mock_pb.list_global_red_lines = AsyncMock(return_value=[])
        mock_tf.list_clause_families = AsyncMock(return_value=[])
        _setup_run_mocks(mock_ar, contract_id)
        mock_ar.bulk_create_flags = _capture_bulk_create
        mock_ar.create_risk_score = AsyncMock(return_value=_risk_orm(contract_id))

        from app.services.contract_analysis.scoring import ContractScore

        mock_score.return_value = ContractScore(
            score=9.0,
            max_clause_severity="high",
            weights_version=WEIGHTS_VERSION,
            contract_id=contract_id,
        )

        from app.services.contract_analysis import service

        await service.analyze(_mock_session(), contract_id)

    assert len(captured_flags) == 1
    assert captured_flags[0].clause_key == clause_key


def test_compute_input_hash_prefers_text_sha256_over_raw_text() -> None:
    """Task 5.5: the run-reuse fingerprint is sensitive to `text_sha256`
    when Document Processing has set one — two clauses with identical
    `text` but different `text_sha256` must hash differently, and the
    same `text_sha256` with different `text` must hash the same."""
    from app.services.contract_analysis.service import _compute_input_hash

    resolved = SimpleNamespace(rules=[])
    clause_id = uuid.uuid4()
    clause_a = SimpleNamespace(id=clause_id, text="Same text.", text_sha256="hash-one")
    clause_b = SimpleNamespace(id=clause_id, text="Same text.", text_sha256="hash-two")
    clause_c = SimpleNamespace(id=clause_id, text="Different text.", text_sha256="hash-one")

    hash_a = _compute_input_hash([clause_a], resolved, "own")
    hash_b = _compute_input_hash([clause_b], resolved, "own")
    hash_c = _compute_input_hash([clause_c], resolved, "own")

    assert hash_a != hash_b
    assert hash_a == hash_c


def test_compute_input_hash_falls_back_to_text_without_sha256() -> None:
    """A clause with no `text_sha256` (predates that column, or a bare test
    fixture) still participates via its raw `text`, and two different texts
    still hash differently."""
    from app.services.contract_analysis.service import _compute_input_hash

    resolved = SimpleNamespace(rules=[])
    clause_id = uuid.uuid4()
    clause_x = SimpleNamespace(id=clause_id, text="Text X.", text_sha256=None)
    clause_y = SimpleNamespace(id=clause_id, text="Text Y.", text_sha256=None)

    assert _compute_input_hash([clause_x], resolved, "own") != _compute_input_hash(
        [clause_y], resolved, "own"
    )


# ---------------------------------------------------------------------------
# Re-run semantics — run-scoped, history-preserving (task 4.3)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_analyze_never_deletes_prior_flags_or_risk_score() -> None:
    """Task 4.3 step 3: rerunning must NOT delete prior results — each run
    gets its own flags/risk row, scoped by analysis_run_id, so history
    survives. (Superseded the old delete-then-insert behaviour.)"""
    contract_id = uuid.uuid4()
    contract = _contract()
    risk_row = _risk_orm(contract_id, score=0.0)

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", _mock_resolve()),
        patch("app.services.contract_analysis.service.playbook_repo") as mock_pb,
        patch("app.services.contract_analysis.service.taxonomy_repo") as mock_tf,
        patch("app.services.contract_analysis.service.run_layer1", return_value=[]),
        patch("app.services.contract_analysis.service.match_clauses_to_rules", return_value=[]),
        patch("app.services.contract_analysis.service.run_layer2", return_value=([], [])),
        patch("app.services.contract_analysis.service.score_flags") as mock_score,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[MagicMock(level=1)])
        mock_pb.list_red_lines_for_playbook = AsyncMock(return_value=[])
        mock_pb.list_global_red_lines = AsyncMock(return_value=[])
        mock_tf.list_clause_families = AsyncMock(return_value=[])
        run = _setup_run_mocks(mock_ar, contract_id)
        mock_ar.bulk_create_flags = AsyncMock(return_value=[])
        mock_ar.create_risk_score = AsyncMock(return_value=risk_row)

        from app.services.contract_analysis.scoring import ContractScore
        mock_score.return_value = ContractScore(
            score=0.0,
            max_clause_severity=None,
            weights_version=WEIGHTS_VERSION,
            contract_id=contract_id,
        )

        from app.services.contract_analysis import service
        await service.analyze(_mock_session(), contract_id)

    mock_ar.delete_flags_for_contract.assert_not_called()
    mock_ar.delete_risk_score_for_contract.assert_not_called()
    mock_ar.create_run.assert_awaited_once()
    mock_ar.complete_run.assert_awaited_once_with(ANY, run)


@pytest.mark.asyncio
async def test_analyze_reuses_completed_run_with_matching_input_hash() -> None:
    """Task 4.3 step 1 / P2-O: an identical rerun (same clauses, rules,
    paper_origin) finds the prior completed run by input_hash and returns
    its stored flags/risk WITHOUT calling Layer 1/2 again."""
    contract_id = uuid.uuid4()
    contract = _contract()
    contract.current_version_id = None
    stored_flag = _flag_orm(contract_id, flag_type="missing")
    stored_risk = _risk_orm(contract_id, score=5.0)

    resolve_mock = _mock_resolve()

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", resolve_mock),
        patch("app.services.contract_analysis.service.run_layer1") as mock_l1,
        patch("app.services.contract_analysis.service.run_layer2") as mock_l2,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        clause = MagicMock()
        clause.id = uuid.uuid4()
        clause.text = "Fixed clause text."
        clause.level = 1
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[clause])

        from app.services.contract_analysis import service

        # A prior completed run whose input_hash will match: compute it
        # exactly the way the service does, from the same clause/resolve
        # fixtures this test supplies.
        matching_hash = service._compute_input_hash(
            [clause], resolve_mock.return_value, contract.paper_origin
        )
        prior_run = _run(contract_id, input_hash=matching_hash)
        prior_run.status = "completed"
        mock_ar.list_runs = AsyncMock(return_value=[prior_run])
        mock_ar.complete_run = AsyncMock(side_effect=lambda _session, r: r)
        mock_ar.get_flags_for_contract = AsyncMock(return_value=[stored_flag])
        mock_ar.get_risk_score_for_run = AsyncMock(return_value=stored_risk)

        result = await service.analyze(_mock_session(), contract_id)

    mock_l1.assert_not_called()
    mock_l2.assert_not_called()
    mock_ar.create_run.assert_not_called()
    assert len(result.flags) == 1
    assert result.risk is not None
    assert result.risk.score == 5.0


@pytest.mark.asyncio
async def test_analyze_cache_hit_returns_the_stored_assessments_and_needs_review() -> None:
    """Regression for pending_fixes.md #3: a cache-hit rerun used to return
    a materially less complete AnalysisResult than the fresh run it stands
    in for (assessments/needs_review/needs_review_reasons silently empty).
    The reused run's own `detail` (written once, at fresh-completion time)
    is read back verbatim instead of recomputed a second way."""
    contract_id = uuid.uuid4()
    contract = _contract()
    contract.current_version_id = None
    stored_flag = _flag_orm(contract_id, flag_type="missing")
    stored_risk = _risk_orm(contract_id, score=5.0)

    resolve_mock = _mock_resolve()

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", resolve_mock),
        patch("app.services.contract_analysis.service.run_layer1") as mock_l1,
        patch("app.services.contract_analysis.service.run_layer2") as mock_l2,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        clause = MagicMock()
        clause.id = uuid.uuid4()
        clause.text = "Fixed clause text."
        clause.level = 1
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[clause])

        from app.services.contract_analysis import service

        matching_hash = service._compute_input_hash(
            [clause], resolve_mock.return_value, contract.paper_origin
        )
        prior_run = _run(contract_id, input_hash=matching_hash)
        prior_run.status = "completed"
        prior_run.detail = {
            "assessments": [
                {
                    "rule_key": "limitation_of_liability.cap_amount",
                    "clause_id": None,
                    "addressed": False,
                    "matched_kind": "not_assessed",
                    "rung": None,
                    "params": None,
                    "zone": "yellow",
                    "needs_review": True,
                    "reasons": ["model omitted this clause/rule even after a re-ask"],
                }
            ],
            "needs_review_reasons": ["A clause or rule was not assessed"],
        }
        mock_ar.list_runs = AsyncMock(return_value=[prior_run])
        mock_ar.complete_run = AsyncMock(side_effect=lambda _session, r: r)
        mock_ar.get_flags_for_contract = AsyncMock(return_value=[stored_flag])
        mock_ar.get_risk_score_for_run = AsyncMock(return_value=stored_risk)

        result = await service.analyze(_mock_session(), contract_id)

    mock_l1.assert_not_called()
    mock_l2.assert_not_called()
    assert result.needs_review is True
    assert result.needs_review_reasons == ["A clause or rule was not assessed"]
    assert len(result.assessments) == 1
    assert result.assessments[0].rule_key == "limitation_of_liability.cap_amount"
    assert result.assessments[0].needs_review is True


@pytest.mark.asyncio
async def test_analyze_cache_hit_with_no_stored_detail_falls_back_to_empty() -> None:
    """A run created before this fix landed (or migration 020's synthetic
    backfill) has ``detail=None`` -- the cache-hit branch must not raise,
    and should return the same empty assessments/needs_review it always
    did for such a run."""
    contract_id = uuid.uuid4()
    contract = _contract()
    contract.current_version_id = None
    stored_flag = _flag_orm(contract_id, flag_type="missing")
    stored_risk = _risk_orm(contract_id, score=5.0)

    resolve_mock = _mock_resolve()

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", resolve_mock),
        patch("app.services.contract_analysis.service.run_layer1") as mock_l1,
        patch("app.services.contract_analysis.service.run_layer2") as mock_l2,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        clause = MagicMock()
        clause.id = uuid.uuid4()
        clause.text = "Fixed clause text."
        clause.level = 1
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[clause])

        from app.services.contract_analysis import service

        matching_hash = service._compute_input_hash(
            [clause], resolve_mock.return_value, contract.paper_origin
        )
        prior_run = _run(contract_id, input_hash=matching_hash)
        prior_run.status = "completed"
        assert prior_run.detail is None
        mock_ar.list_runs = AsyncMock(return_value=[prior_run])
        mock_ar.complete_run = AsyncMock(side_effect=lambda _session, r: r)
        mock_ar.get_flags_for_contract = AsyncMock(return_value=[stored_flag])
        mock_ar.get_risk_score_for_run = AsyncMock(return_value=stored_risk)

        result = await service.analyze(_mock_session(), contract_id)

    mock_l1.assert_not_called()
    mock_l2.assert_not_called()
    assert result.needs_review is False
    assert result.needs_review_reasons == []
    assert result.assessments == []


@pytest.mark.asyncio
async def test_analyze_failure_marks_run_failed_and_reraises() -> None:
    """Task 4.3 step 3: an exception during analysis marks the run
    ``failed`` (via fail_run) and re-raises — the previous current run, if
    any, is untouched (fail_run never flips is_current)."""
    contract_id = uuid.uuid4()
    contract = _contract()

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", _mock_resolve()),
        patch("app.services.contract_analysis.service.playbook_repo") as mock_pb,
        patch("app.services.contract_analysis.service.taxonomy_repo") as mock_tf,
        patch(
            "app.services.contract_analysis.service.run_layer1",
            side_effect=RuntimeError("boom"),
        ),
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[MagicMock(level=1)])
        mock_pb.list_red_lines_for_playbook = AsyncMock(return_value=[])
        mock_pb.list_global_red_lines = AsyncMock(return_value=[])
        mock_tf.list_clause_families = AsyncMock(return_value=[])
        run = _setup_run_mocks(mock_ar, contract_id)

        from app.services.contract_analysis import service
        with pytest.raises(RuntimeError, match="boom"):
            await service.analyze(_mock_session(), contract_id)

    mock_ar.fail_run.assert_awaited_once_with(ANY, run)
    mock_ar.complete_run.assert_not_called()


@pytest.mark.asyncio
async def test_analyze_commits_after_persist() -> None:
    contract_id = uuid.uuid4()
    contract = _contract()
    risk_row = _risk_orm(contract_id)
    session = _mock_session()

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", _mock_resolve()),
        patch("app.services.contract_analysis.service.playbook_repo") as mock_pb,
        patch("app.services.contract_analysis.service.taxonomy_repo") as mock_tf,
        patch("app.services.contract_analysis.service.run_layer1", return_value=[]),
        patch("app.services.contract_analysis.service.match_clauses_to_rules", return_value=[]),
        patch("app.services.contract_analysis.service.run_layer2", return_value=([], [])),
        patch("app.services.contract_analysis.service.score_flags") as mock_score,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[MagicMock(level=1)])
        mock_pb.list_red_lines_for_playbook = AsyncMock(return_value=[])
        mock_pb.list_global_red_lines = AsyncMock(return_value=[])
        mock_tf.list_clause_families = AsyncMock(return_value=[])
        _setup_run_mocks(mock_ar, contract_id)
        mock_ar.bulk_create_flags = AsyncMock(return_value=[])
        mock_ar.create_risk_score = AsyncMock(return_value=risk_row)

        from app.services.contract_analysis.scoring import ContractScore
        mock_score.return_value = ContractScore(
            score=0.0,
            max_clause_severity=None,
            weights_version=WEIGHTS_VERSION,
            contract_id=contract_id,
        )

        from app.services.contract_analysis import service
        await service.analyze(session, contract_id)

    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_analyze_sets_contract_status_to_analyzed() -> None:
    contract_id = uuid.uuid4()
    contract = _contract()
    risk_row = _risk_orm(contract_id)

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", _mock_resolve()),
        patch("app.services.contract_analysis.service.playbook_repo") as mock_pb,
        patch("app.services.contract_analysis.service.taxonomy_repo") as mock_tf,
        patch("app.services.contract_analysis.service.run_layer1", return_value=[]),
        patch("app.services.contract_analysis.service.match_clauses_to_rules", return_value=[]),
        patch("app.services.contract_analysis.service.run_layer2", return_value=([], [])),
        patch("app.services.contract_analysis.service.score_flags") as mock_score,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[MagicMock(level=1)])
        mock_pb.list_red_lines_for_playbook = AsyncMock(return_value=[])
        mock_pb.list_global_red_lines = AsyncMock(return_value=[])
        mock_tf.list_clause_families = AsyncMock(return_value=[])
        _setup_run_mocks(mock_ar, contract_id)
        mock_ar.bulk_create_flags = AsyncMock(return_value=[])
        mock_ar.create_risk_score = AsyncMock(return_value=risk_row)

        from app.services.contract_analysis.scoring import ContractScore
        mock_score.return_value = ContractScore(
            score=0.0,
            max_clause_severity=None,
            weights_version=WEIGHTS_VERSION,
            contract_id=contract_id,
        )

        from app.services.contract_analysis import service
        await service.analyze(_mock_session(), contract_id)

    assert contract.status == "analyzed"


# ---------------------------------------------------------------------------
# Status guard and interim lock (task 1.12)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_analyze_processing_status_with_clauses_allowed() -> None:
    """`processing` must stay allowed: synchronous ingest leaves every new
    contract there until analysis runs."""
    contract_id = uuid.uuid4()
    contract = _contract()
    contract.status = "processing"
    risk_row = _risk_orm(contract_id)

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", _mock_resolve()),
        patch("app.services.contract_analysis.service.playbook_repo") as mock_pb,
        patch("app.services.contract_analysis.service.taxonomy_repo") as mock_tf,
        patch("app.services.contract_analysis.service.run_layer1", return_value=[]),
        patch("app.services.contract_analysis.service.match_clauses_to_rules", return_value=[]),
        patch("app.services.contract_analysis.service.run_layer2", return_value=([], [])),
        patch("app.services.contract_analysis.service.score_flags") as mock_score,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[MagicMock(level=1)])
        mock_pb.list_red_lines_for_playbook = AsyncMock(return_value=[])
        mock_pb.list_global_red_lines = AsyncMock(return_value=[])
        mock_tf.list_clause_families = AsyncMock(return_value=[])
        _setup_run_mocks(mock_ar, contract_id)
        mock_ar.bulk_create_flags = AsyncMock(return_value=[])
        mock_ar.create_risk_score = AsyncMock(return_value=risk_row)

        from app.services.contract_analysis.scoring import ContractScore
        mock_score.return_value = ContractScore(
            score=0.0,
            max_clause_severity=None,
            weights_version=WEIGHTS_VERSION,
            contract_id=contract_id,
        )

        from app.services.contract_analysis import service
        result = await service.analyze(_mock_session(), contract_id)

    assert isinstance(result, AnalysisResult)
    assert contract.status == "analyzed"


@pytest.mark.asyncio
async def test_analyze_processing_status_with_zero_clauses_raises_409() -> None:
    contract_id = uuid.uuid4()
    contract = _contract()
    contract.status = "processing"

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[])

        from app.services.contract_analysis import service
        with pytest.raises(AppError) as exc_info:
            await service.analyze(_mock_session(), contract_id)

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "contract_not_ready"


@pytest.mark.asyncio
async def test_analyze_failed_status_raises_409() -> None:
    contract_id = uuid.uuid4()
    contract = _contract()
    contract.status = "failed"

    with patch("app.services.contract_analysis.service.contract_repo") as mock_cr:
        mock_cr.get_contract = AsyncMock(return_value=contract)
        from app.services.contract_analysis import service
        with pytest.raises(AppError) as exc_info:
            await service.analyze(_mock_session(), contract_id)

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "contract_not_ready"


@pytest.mark.asyncio
async def test_analyze_does_not_regress_redlined_status() -> None:
    contract_id = uuid.uuid4()
    contract = _contract()
    contract.status = "redlined"
    risk_row = _risk_orm(contract_id)

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", _mock_resolve()),
        patch("app.services.contract_analysis.service.playbook_repo") as mock_pb,
        patch("app.services.contract_analysis.service.taxonomy_repo") as mock_tf,
        patch("app.services.contract_analysis.service.run_layer1", return_value=[]),
        patch("app.services.contract_analysis.service.match_clauses_to_rules", return_value=[]),
        patch("app.services.contract_analysis.service.run_layer2", return_value=([], [])),
        patch("app.services.contract_analysis.service.score_flags") as mock_score,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[MagicMock(level=1)])
        mock_pb.list_red_lines_for_playbook = AsyncMock(return_value=[])
        mock_pb.list_global_red_lines = AsyncMock(return_value=[])
        mock_tf.list_clause_families = AsyncMock(return_value=[])
        _setup_run_mocks(mock_ar, contract_id)
        mock_ar.bulk_create_flags = AsyncMock(return_value=[])
        mock_ar.create_risk_score = AsyncMock(return_value=risk_row)

        from app.services.contract_analysis.scoring import ContractScore
        mock_score.return_value = ContractScore(
            score=0.0,
            max_clause_severity=None,
            weights_version=WEIGHTS_VERSION,
            contract_id=contract_id,
        )

        from app.services.contract_analysis import service
        await service.analyze(_mock_session(), contract_id)

    assert contract.status == "redlined"


@pytest.mark.asyncio
async def test_analyze_takes_advisory_lock_before_resolving() -> None:
    contract_id = uuid.uuid4()
    contract = _contract()
    contract.status = "processing"
    risk_row = _risk_orm(contract_id)
    session = _mock_session()

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", _mock_resolve()),
        patch("app.services.contract_analysis.service.playbook_repo") as mock_pb,
        patch("app.services.contract_analysis.service.taxonomy_repo") as mock_tf,
        patch("app.services.contract_analysis.service.run_layer1", return_value=[]),
        patch("app.services.contract_analysis.service.match_clauses_to_rules", return_value=[]),
        patch("app.services.contract_analysis.service.run_layer2", return_value=([], [])),
        patch("app.services.contract_analysis.service.score_flags") as mock_score,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[MagicMock(level=1)])
        mock_pb.list_red_lines_for_playbook = AsyncMock(return_value=[])
        mock_pb.list_global_red_lines = AsyncMock(return_value=[])
        mock_tf.list_clause_families = AsyncMock(return_value=[])
        _setup_run_mocks(mock_ar, contract_id)
        mock_ar.bulk_create_flags = AsyncMock(return_value=[])
        mock_ar.create_risk_score = AsyncMock(return_value=risk_row)

        from app.services.contract_analysis.scoring import ContractScore
        mock_score.return_value = ContractScore(
            score=0.0,
            max_clause_severity=None,
            weights_version=WEIGHTS_VERSION,
            contract_id=contract_id,
        )

        from app.services.contract_analysis import service
        await service.analyze(session, contract_id)

    assert session.execute.await_count >= 1
    lock_call = session.execute.await_args_list[0]
    executed_sql = str(lock_call.args[0])
    assert "pg_advisory_xact_lock" in executed_sql
    assert lock_call.args[1] == {"contract_id": str(contract_id)}


# ---------------------------------------------------------------------------
# get_analysis() — stored results
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_analysis_returns_empty_before_any_run() -> None:
    """Contract exists but unanalyzed → flags=[], risk=None (not 404)."""
    contract_id = uuid.uuid4()
    contract = _contract()

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_ar.get_flags_for_contract = AsyncMock(return_value=[])
        mock_ar.get_risk_score_for_contract = AsyncMock(return_value=None)

        from app.services.contract_analysis import service
        result = await service.get_analysis(_mock_session(), contract_id)

    assert result.flags == []
    assert result.risk is None


@pytest.mark.asyncio
async def test_get_analysis_contract_not_found_raises_404() -> None:
    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
    ):
        mock_cr.get_contract = AsyncMock(return_value=None)

        from app.services.contract_analysis import service
        with pytest.raises(AppError) as exc_info:
            await service.get_analysis(_mock_session(), uuid.uuid4())

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_get_analysis_returns_stored_flags_and_risk() -> None:
    contract_id = uuid.uuid4()
    contract = _contract()
    stored_flag = _flag_orm(contract_id, flag_type="high_risk")
    stored_risk = _risk_orm(contract_id, score=9.0)

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_ar.get_flags_for_contract = AsyncMock(return_value=[stored_flag])
        mock_ar.get_risk_score_for_contract = AsyncMock(return_value=stored_risk)

        from app.services.contract_analysis import service
        result = await service.get_analysis(_mock_session(), contract_id)

    assert len(result.flags) == 1
    assert result.flags[0].flag_type == "high_risk"
    assert result.risk is not None
    assert result.risk.score == 9.0


# ---------------------------------------------------------------------------
# list_flags (task 1.14 / P2-K: SQL-side filtering, no risk-score fetch)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_flags_passes_all_filters_to_repo() -> None:
    contract_id = uuid.uuid4()
    contract = _contract()

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_ar.get_flags_for_contract = AsyncMock(return_value=[])

        from app.services.contract_analysis import service
        result = await service.list_flags(
            _mock_session(),
            contract_id,
            flag_type="missing",
            severity="high",
            zone="red",
            rule_key="limitation_of_liability.cap_amount",
        )

    assert result == []
    mock_ar.get_flags_for_contract.assert_awaited_once()
    args, kwargs = mock_ar.get_flags_for_contract.call_args
    assert args[1] == contract_id
    assert kwargs == {
        "flag_type": "missing",
        "severity": "high",
        "zone": "red",
        "rule_key": "limitation_of_liability.cap_amount",
    }


@pytest.mark.asyncio
async def test_list_flags_never_fetches_risk_score() -> None:
    contract_id = uuid.uuid4()
    contract = _contract()
    stored_flag = _flag_orm(contract_id, flag_type="high_risk")

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_ar.get_flags_for_contract = AsyncMock(return_value=[stored_flag])
        mock_ar.get_risk_score_for_contract = AsyncMock(
            side_effect=AssertionError("list_flags must not fetch the risk score")
        )

        from app.services.contract_analysis import service
        result = await service.list_flags(_mock_session(), contract_id)

    assert len(result) == 1
    mock_ar.get_risk_score_for_contract.assert_not_awaited()


@pytest.mark.asyncio
async def test_list_flags_contract_not_found_raises_404() -> None:
    with patch("app.services.contract_analysis.service.contract_repo") as mock_cr:
        mock_cr.get_contract = AsyncMock(return_value=None)

        from app.services.contract_analysis import service
        with pytest.raises(AppError) as exc_info:
            await service.list_flags(_mock_session(), uuid.uuid4())

    assert exc_info.value.status_code == 404


# ---------------------------------------------------------------------------
# Layer 1 + Layer 2 flags combined
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_analyze_combines_layer1_and_layer2_flags() -> None:
    """Both deterministic and LLM flags are persisted."""
    contract_id = uuid.uuid4()
    contract = _contract()
    l1_flag = _analysis_flag(contract_id, clause_type="indemnification")
    l2_flag = AnalysisFlag(
        contract_id=contract_id,
        flag_type="high_risk",
        severity="medium",
        source="llm",
        clause_type="limitation_of_liability",
    )
    risk_row = _risk_orm(contract_id, score=12.0)

    captured: list = []

    async def _capture(session, flags):
        captured.extend(flags)
        return [
            SimpleNamespace(
                id=uuid.uuid4(),
                contract_id=f.contract_id,
                clause_id=f.clause_id,
                flag_type=f.flag_type,
                severity=f.severity,
                source=f.source,
                char_start=f.char_start,
                char_end=f.char_end,
                detail=f.detail,
                matched_rule_id=f.matched_rule_id,
                created_at=datetime.now(UTC),
            )
            for f in flags
        ]

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", _mock_resolve()),
        patch("app.services.contract_analysis.service.playbook_repo") as mock_pb,
        patch("app.services.contract_analysis.service.taxonomy_repo") as mock_tf,
        patch("app.services.contract_analysis.service.run_layer1", return_value=[l1_flag]),
        patch("app.services.contract_analysis.service.match_clauses_to_rules", return_value=[]),
        patch("app.services.contract_analysis.service.run_layer2", return_value=([l2_flag], [])),
        patch("app.services.contract_analysis.service.score_flags") as mock_score,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[MagicMock(level=1)])
        mock_pb.list_red_lines_for_playbook = AsyncMock(return_value=[])
        mock_pb.list_global_red_lines = AsyncMock(return_value=[])
        mock_tf.list_clause_families = AsyncMock(return_value=[])
        _setup_run_mocks(mock_ar, contract_id)
        mock_ar.bulk_create_flags = _capture
        mock_ar.create_risk_score = AsyncMock(return_value=risk_row)

        from app.services.contract_analysis.scoring import ContractScore
        mock_score.return_value = ContractScore(
            score=12.0,
            max_clause_severity="high",
            weights_version=WEIGHTS_VERSION,
            contract_id=contract_id,
        )

        from app.services.contract_analysis import service
        result = await service.analyze(_mock_session(), contract_id)

    assert len(captured) == 2
    flag_types = {f.flag_type for f in captured}
    assert "missing" in flag_types
    assert "high_risk" in flag_types
    assert result.risk.score == 12.0


# ---------------------------------------------------------------------------
# RiskDTO shape
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_analyze_risk_dto_has_expected_fields() -> None:
    contract_id = uuid.uuid4()
    contract = _contract()
    risk_row = _risk_orm(contract_id, score=27.0)
    risk_row.max_clause_severity = "high"
    risk_row.weights_version = WEIGHTS_VERSION

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", _mock_resolve()),
        patch("app.services.contract_analysis.service.playbook_repo") as mock_pb,
        patch("app.services.contract_analysis.service.taxonomy_repo") as mock_tf,
        patch("app.services.contract_analysis.service.run_layer1", return_value=[]),
        patch("app.services.contract_analysis.service.match_clauses_to_rules", return_value=[]),
        patch("app.services.contract_analysis.service.run_layer2", return_value=([], [])),
        patch("app.services.contract_analysis.service.score_flags") as mock_score,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[MagicMock(level=1)])
        mock_pb.list_red_lines_for_playbook = AsyncMock(return_value=[])
        mock_pb.list_global_red_lines = AsyncMock(return_value=[])
        mock_tf.list_clause_families = AsyncMock(return_value=[])
        _setup_run_mocks(mock_ar, contract_id)
        mock_ar.bulk_create_flags = AsyncMock(return_value=[])
        mock_ar.create_risk_score = AsyncMock(return_value=risk_row)

        from app.services.contract_analysis.scoring import ContractScore
        mock_score.return_value = ContractScore(
            score=27.0,
            max_clause_severity="high",
            weights_version=WEIGHTS_VERSION,
            contract_id=contract_id,
        )

        from app.services.contract_analysis import service
        result = await service.analyze(_mock_session(), contract_id)

    assert result.risk.score == 27.0
    assert result.risk.max_clause_severity == "high"
    assert result.risk.weights_version == WEIGHTS_VERSION


# ---------------------------------------------------------------------------
# analyze() — task 5.3: ingest warnings and type_source
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_analyze_low_anchor_rate_warning_becomes_needs_review_reason() -> None:
    """Task 5.3: a ``low_anchor_rate`` ingest warning surfaces as a
    ``needs_review_reasons`` entry, same mechanism as task 2.1/1.7/1.5's
    existing signals in ``_collect_needs_review_reasons``."""
    contract_id = uuid.uuid4()
    contract = _contract()
    contract.current_version_id = uuid.uuid4()

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", _mock_resolve()),
        patch("app.services.contract_analysis.service.playbook_repo") as mock_pb,
        patch("app.services.contract_analysis.service.taxonomy_repo") as mock_tf,
        patch("app.services.contract_analysis.service.field_repo") as mock_fr,
        patch(
            "app.services.contract_analysis.service._latest_ingest_warnings",
            AsyncMock(return_value=["low_anchor_rate"]),
        ),
        patch("app.services.contract_analysis.service.run_layer1", return_value=[]),
        patch("app.services.contract_analysis.service.match_clauses_to_rules", return_value=[]),
        patch("app.services.contract_analysis.service.run_layer2", return_value=([], [])),
        patch("app.services.contract_analysis.service.score_flags") as mock_score,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[MagicMock(level=1)])
        mock_pb.list_red_lines_for_playbook = AsyncMock(return_value=[])
        mock_pb.list_global_red_lines = AsyncMock(return_value=[])
        mock_tf.list_clause_families = AsyncMock(return_value=[])
        mock_fr.values_in_force = AsyncMock(return_value={})
        _setup_run_mocks(mock_ar, contract_id)
        mock_ar.bulk_create_flags = AsyncMock(return_value=[])
        mock_ar.create_risk_score = AsyncMock(return_value=_risk_orm(contract_id))

        from app.services.contract_analysis.scoring import ContractScore

        mock_score.return_value = ContractScore(
            score=0.0,
            max_clause_severity="low",
            weights_version=WEIGHTS_VERSION,
            contract_id=contract_id,
        )

        from app.services.contract_analysis import service

        result = await service.analyze(_mock_session(), contract_id)

    assert result.needs_review is True
    assert any("anchored fewer than 80%" in r for r in result.needs_review_reasons)


@pytest.mark.asyncio
async def test_analyze_low_confidence_contract_type_becomes_needs_review_reason() -> None:
    """Task 5.3: a low-confidence extracted ``contract_type`` field adds a
    reason — ``contract_field`` only has high/low tiers (no 'verified'),
    per the X3 audit, so this checks the tier that actually exists."""
    contract_id = uuid.uuid4()
    contract = _contract()
    contract.current_version_id = uuid.uuid4()
    low_confidence_field = SimpleNamespace(confidence="low", source="extract", value="nda")

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", _mock_resolve()),
        patch("app.services.contract_analysis.service.playbook_repo") as mock_pb,
        patch("app.services.contract_analysis.service.taxonomy_repo") as mock_tf,
        patch("app.services.contract_analysis.service.field_repo") as mock_fr,
        patch(
            "app.services.contract_analysis.service._latest_ingest_warnings",
            AsyncMock(return_value=[]),
        ),
        patch("app.services.contract_analysis.service.run_layer1", return_value=[]),
        patch("app.services.contract_analysis.service.match_clauses_to_rules", return_value=[]),
        patch("app.services.contract_analysis.service.run_layer2", return_value=([], [])),
        patch("app.services.contract_analysis.service.score_flags") as mock_score,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[MagicMock(level=1)])
        mock_pb.list_red_lines_for_playbook = AsyncMock(return_value=[])
        mock_pb.list_global_red_lines = AsyncMock(return_value=[])
        mock_tf.list_clause_families = AsyncMock(return_value=[])
        mock_fr.values_in_force = AsyncMock(return_value={"contract_type": low_confidence_field})
        _setup_run_mocks(mock_ar, contract_id)
        mock_ar.bulk_create_flags = AsyncMock(return_value=[])
        mock_ar.create_risk_score = AsyncMock(return_value=_risk_orm(contract_id))

        from app.services.contract_analysis.scoring import ContractScore

        mock_score.return_value = ContractScore(
            score=0.0,
            max_clause_severity="low",
            weights_version=WEIGHTS_VERSION,
            contract_id=contract_id,
        )

        from app.services.contract_analysis import service

        result = await service.analyze(_mock_session(), contract_id)

    assert any("contract_type has low confidence" in r for r in result.needs_review_reasons)


@pytest.mark.asyncio
async def test_analyze_skips_ingest_and_field_lookups_without_a_version_id() -> None:
    """When ``current_version_id`` is None (the common unit-test/no-version
    case), neither the ingest-warnings query nor the field lookup runs."""
    contract_id = uuid.uuid4()
    contract = _contract()
    assert contract.current_version_id is None

    with (
        patch("app.services.contract_analysis.service.contract_repo") as mock_cr,
        patch("app.services.contract_analysis.service.clause_repo") as mock_cl,
        patch("app.services.contract_analysis.service.analysis_repo") as mock_ar,
        patch("app.services.contract_analysis.service.resolve", _mock_resolve()),
        patch("app.services.contract_analysis.service.playbook_repo") as mock_pb,
        patch("app.services.contract_analysis.service.taxonomy_repo") as mock_tf,
        patch("app.services.contract_analysis.service.field_repo") as mock_fr,
        patch("app.services.contract_analysis.service.run_layer1", return_value=[]),
        patch("app.services.contract_analysis.service.match_clauses_to_rules", return_value=[]),
        patch("app.services.contract_analysis.service.run_layer2", return_value=([], [])),
        patch("app.services.contract_analysis.service.score_flags") as mock_score,
    ):
        mock_cr.get_contract = AsyncMock(return_value=contract)
        mock_cl.get_clauses_for_contract = AsyncMock(return_value=[MagicMock(level=1)])
        mock_pb.list_red_lines_for_playbook = AsyncMock(return_value=[])
        mock_pb.list_global_red_lines = AsyncMock(return_value=[])
        mock_tf.list_clause_families = AsyncMock(return_value=[])
        mock_fr.values_in_force = AsyncMock(return_value={})
        _setup_run_mocks(mock_ar, contract_id)
        mock_ar.bulk_create_flags = AsyncMock(return_value=[])
        mock_ar.create_risk_score = AsyncMock(return_value=_risk_orm(contract_id))

        from app.services.contract_analysis.scoring import ContractScore

        mock_score.return_value = ContractScore(
            score=0.0,
            max_clause_severity="low",
            weights_version=WEIGHTS_VERSION,
            contract_id=contract_id,
        )

        from app.services.contract_analysis import service

        await service.analyze(_mock_session(), contract_id)

    mock_fr.values_in_force.assert_not_called()
