"""Tests for the consolidated per-flag redline body.

All DB and service calls are mocked — no real database or LLM.
"""

from __future__ import annotations

import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from app.core.llm.errors import LLMError
from app.schemas.analysis import FlagDTO
from app.services.redline.generate import GenerateResult, generate_for_flags

_MODULE = "app.services.redline.generate"


@asynccontextmanager
async def _nested_transaction():
    """No-op stand-in for the real ``AsyncSessionTransaction`` that
    ``AsyncSession.begin_nested()`` returns. A bare ``AsyncMock()`` session
    can't be used with ``async with session.begin_nested():`` out of the
    box -- its auto-generated ``begin_nested()`` call returns a coroutine,
    not an async context manager -- so every test below wires this in via
    ``_make_session()`` instead of constructing ``AsyncMock()`` directly.
    """
    yield


def _make_session() -> AsyncMock:
    session = AsyncMock()
    session.begin_nested = MagicMock(side_effect=_nested_transaction)
    return session


# Task 3.8 / plan P1-C: generate_for_flags now checks for an existing
# redline on the clause (the "decided"/"regenerate a proposed row" guard)
# before persisting a new one. Every test below that reaches the persist
# step patches this to "nothing on file yet", same as production behaviour
# for a clause that has never been redlined in this run.
_NO_EXISTING_REDLINE = patch(
    f"{_MODULE}.redline_repo.get_existing_redline_for_clause", new=AsyncMock(return_value=None)
)
_DELETE_PROPOSED_NOOP = patch(
    f"{_MODULE}.redline_repo.delete_proposed_for_clause_in_run", new=AsyncMock()
)


@pytest.fixture(autouse=True)
def _default_reviewer_pattern():
    """``generate_for_flags`` fetches ``nms_repo.get_reviewer_pattern``
    alongside ``get_counterparty_pattern``
    (see the module docstring there). Every test in this file mocks the
    session as a bare ``AsyncMock``, which cannot answer a real SQL query,
    so this call needs its own mock by default -- same as production
    behaviour when there is no reviewer history for the pair. Tests that
    care about a specific reviewer pattern override this with their own
    ``patch``, which takes precedence inside a ``with`` block.
    """
    with patch(f"{_MODULE}.nms_repo.get_reviewer_pattern", new=AsyncMock(return_value=None)):
        yield


def _make_contract(
    contract_id: uuid.UUID | None = None,
    contract_type: str = "nda",
    counterparty_id: uuid.UUID | None = None,
    party_role: str | None = "vendor",
    paper_origin: str = "own",
    context: dict | None = None,
) -> MagicMock:
    c = MagicMock()
    c.id = contract_id or uuid.uuid4()
    c.contract_type = contract_type
    c.counterparty_id = counterparty_id or uuid.uuid4()
    c.party_role = party_role
    c.paper_origin = paper_origin
    c.context = context
    return c


def _make_flag(
    contract_id: uuid.UUID,
    clause_id: uuid.UUID | None,
    severity: str = "high",
    matched_rule_id: uuid.UUID | None = None,
    rule_key: str | None = None,
    analysis_run_id: uuid.UUID | None = None,
    clause_key: uuid.UUID | None = None,
    red_line_id: uuid.UUID | None = None,
) -> FlagDTO:
    return FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type="missing_clause",
        severity=severity,
        source="deterministic",
        char_start=0,
        char_end=10,
        detail={},
        matched_rule_id=matched_rule_id,
        rule_key=rule_key,
        red_line_id=red_line_id,
        clause_key=clause_key,
        analysis_run_id=analysis_run_id,
        created_at=datetime.now(UTC),
    )


def _make_clause(clause_id: uuid.UUID, text_sha256: str | None = None) -> MagicMock:
    c = MagicMock()
    c.id = clause_id
    c.clause_type = "indemnification"
    c.text = "Indemnification clause text."
    c.char_start = 0
    # Task 3.9 / N13: explicit, not whatever a bare MagicMock would
    # auto-generate (truthy), since generate_for_flags treats
    # `clause.text_sha256 is not None` as "carry-forward may apply".
    c.text_sha256 = text_sha256
    return c


def _make_resolved() -> MagicMock:
    r = MagicMock()
    r.rules = {}
    r.pinned_version_ids = []
    r.context_notices = []
    return r


def _make_redline_out() -> MagicMock:
    out = MagicMock()
    out.replacement_text = "Revised text."
    out.explanation = "Explanation."
    out.counterparty_comment = "Comment."
    out.alternatives = []
    return out


def _make_render_result() -> MagicMock:
    rr = MagicMock()
    rr.tracked_changes = []
    rr.interference_detected = False
    rr.unanchored = False
    return rr


@pytest.mark.asyncio
async def test_one_flag_produces_one_redline() -> None:
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    flag = _make_flag(contract_id, clause_id)
    clause = _make_clause(clause_id)
    persisted = SimpleNamespace(id=uuid.uuid4())
    persist_mock = AsyncMock(return_value=(persisted, MagicMock()))

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", return_value=_make_redline_out()),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=persist_mock),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=None
        )

    assert isinstance(result, GenerateResult)
    assert result.redlines == [persisted]
    assert result.skipped == []
    assert result.failed == []
    persist_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_clause_is_skipped_with_reason() -> None:
    """A queued flag whose clause can't be found (deleted, or filtered out
    by the current-version/top-level scoping) is recorded in `skipped`
    instead of silently dropped."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    flag = _make_flag(contract_id, clause_id)

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[]),  # the clause isn't found
        ),
        patch(f"{_MODULE}.llm_call.generate_redline") as generate_mock,
    ):
        result = await generate_for_flags(
            AsyncMock(), contract, [flag], "balanced", analysis_run_id=None
        )

    assert result.redlines == []
    assert result.skipped == [{"flag_id": str(flag.id), "reason": "clause_missing"}]
    generate_mock.assert_not_called()


@pytest.mark.asyncio
async def test_guessed_party_role_surfaces_into_assumptions() -> None:
    """R4 fix item 4: derive_party_role_detail's `guessed` flag is recorded
    as an `assumptions` entry instead of being discarded."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    # No explicit party_role, and no own/counterparty role_label resolves a
    # side -- derive_party_role_detail falls through to the "mutual, guessed"
    # rung of its ladder.
    contract = _make_contract(contract_id=contract_id, party_role=None)
    flag = _make_flag(contract_id, clause_id)
    clause = _make_clause(clause_id)
    persist_mock = AsyncMock(return_value=(SimpleNamespace(id=uuid.uuid4()), MagicMock()))

    with (
        patch(
            "app.services.contract_analysis.party_role.get_own_party_role_label",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "app.services.contract_analysis.party_role.get_counterparty_role_label",
            new=AsyncMock(return_value=None),
        ),
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", return_value=_make_redline_out()),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=persist_mock),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=None
        )

    assert len(result.assumptions) == 1
    assert "guessed" in result.assumptions[0]
    assert "mutual" in result.assumptions[0]


@pytest.mark.asyncio
async def test_explicit_party_role_produces_no_assumption() -> None:
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id, party_role="vendor")
    flag = _make_flag(contract_id, clause_id)
    clause = _make_clause(clause_id)
    persist_mock = AsyncMock(return_value=(SimpleNamespace(id=uuid.uuid4()), MagicMock()))

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", return_value=_make_redline_out()),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=persist_mock),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=None
        )

    assert result.assumptions == []


@pytest.mark.asyncio
async def test_prior_proposed_redline_deleted_when_analysis_run_id_set() -> None:
    """Task 3.8 / plan P1-C: the clause's prior *proposed* row is cleared
    by ``(contract_id, analysis_run_id, clause_id)`` -- not the old
    ``delete_redline_for_flag_in_run(analysis_run_id, flag_id)``, which had
    no status filter at all."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    run_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    contract.current_version_id = uuid.uuid4()
    # Not stale: the flag's own analysis_run_id matches the run being
    # generated against.
    flag = _make_flag(contract_id, clause_id, analysis_run_id=run_id)
    clause = _make_clause(clause_id)
    delete_mock = AsyncMock()
    persist_mock = AsyncMock(return_value=(SimpleNamespace(id=uuid.uuid4()), MagicMock()))

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", return_value=_make_redline_out()),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.redline_repo.delete_proposed_for_clause_in_run", new=delete_mock),
        patch(f"{_MODULE}.persist.persist_redline", new=persist_mock),
        _NO_EXISTING_REDLINE,
    ):
        result = await generate_for_flags(
            _make_session(),
            contract,
            [flag],
            "balanced",
            analysis_run_id=run_id,
        )

    assert result.skipped == []
    delete_mock.assert_awaited_once()
    assert delete_mock.call_args.args[1] == contract_id
    assert delete_mock.call_args.args[2] == run_id
    assert delete_mock.call_args.args[3] == clause_id


# ---------------------------------------------------------------------------
# Task 3.5 / C6: rules load from the run's pinned playbook versions, not a
# fresh routing.resolve(), so a republish between analysis and redline
# generation can't change a flag's ladder.
# ---------------------------------------------------------------------------


def _resolved_with_rule(rule: MagicMock) -> MagicMock:
    r = MagicMock()
    r.rules = [rule]
    r.pinned_version_ids = []
    r.context_notices = []
    return r


@pytest.mark.asyncio
async def test_resolve_pinned_called_with_runs_own_pinned_versions() -> None:
    """A republish between analysis and redline generation must not change
    the ladder: resolve_pinned is called with exactly the analysis run's
    own pinned playbook_version_ids, regardless of whatever a concurrent
    publish did to the playbook's "current" version."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    pinned_ids = [uuid.uuid4(), uuid.uuid4()]
    contract = _make_contract(contract_id=contract_id)
    flag = _make_flag(contract_id, clause_id)
    clause = _make_clause(clause_id)
    resolve_mock = AsyncMock(return_value=_make_resolved())

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=resolve_mock),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", return_value=_make_redline_out()),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(
            f"{_MODULE}.persist.persist_redline",
            new=AsyncMock(return_value=(SimpleNamespace(id=uuid.uuid4()), MagicMock())),
        ),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        await generate_for_flags(
            _make_session(),
            contract,
            [flag],
            "balanced",
            analysis_run_id=None,
            playbook_version_ids=[str(v) for v in pinned_ids],
        )

    args, _kwargs = resolve_mock.call_args
    assert args[1] == pinned_ids
    assert args[2] == contract.context


@pytest.mark.asyncio
async def test_flag_with_matched_rule_id_not_in_pinned_versions_is_skipped() -> None:
    """A flag's matched_rule_id has drifted out of the pinned resolution
    (the rule was removed from that version, or resolution is otherwise
    stale) -- it is skipped with a specific reason, never silently
    redlined against a different rule's ladder."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    stale_rule_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    flag = _make_flag(
        contract_id, clause_id, matched_rule_id=stale_rule_id, rule_key="indemnification.rule"
    )
    clause = _make_clause(clause_id)
    # resolved.rules has a DIFFERENT rule id under the same rule_key --
    # simulating a version where that specific rule row no longer resolves.
    other_rule = MagicMock(id=uuid.uuid4(), rule_key="indemnification.rule")
    generate_mock = MagicMock()

    with (
        patch(
            f"{_MODULE}.routing.resolve_pinned",
            new=AsyncMock(return_value=_resolved_with_rule(other_rule)),
        ),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.llm_call.generate_redline", new=generate_mock),
    ):
        result = await generate_for_flags(
            AsyncMock(), contract, [flag], "balanced", analysis_run_id=None
        )

    assert result.redlines == []
    assert result.skipped == [{"flag_id": str(flag.id), "reason": "rule_not_in_pinned_versions"}]
    generate_mock.assert_not_called()


@pytest.mark.asyncio
async def test_one_stale_flag_among_others_does_not_block_the_rest() -> None:
    """Only the stale flag is skipped; a second, healthy flag still gets
    redlined in the same call (plan §0 item 10: record-and-continue, never
    block a whole batch over one bad flag)."""
    contract_id = uuid.uuid4()
    clause_id_stale = uuid.uuid4()
    clause_id_ok = uuid.uuid4()
    good_rule_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    stale_flag = _make_flag(
        contract_id,
        clause_id_stale,
        matched_rule_id=uuid.uuid4(),
        rule_key="indemnification.rule",
    )
    # No rule_key -- free-form path, unaffected by the pinned-rule check.
    ok_flag = _make_flag(contract_id, clause_id_ok)
    clause_stale = _make_clause(clause_id_stale)
    clause_ok = _make_clause(clause_id_ok)
    other_rule = MagicMock(id=good_rule_id, rule_key="indemnification.rule")
    persist_mock = AsyncMock(return_value=(SimpleNamespace(id=uuid.uuid4()), MagicMock()))

    with (
        patch(
            f"{_MODULE}.routing.resolve_pinned",
            new=AsyncMock(return_value=_resolved_with_rule(other_rule)),
        ),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause_stale, clause_ok]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", return_value=_make_redline_out()),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=persist_mock),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [stale_flag, ok_flag], "balanced", analysis_run_id=None
        )

    assert result.skipped == [
        {"flag_id": str(stale_flag.id), "reason": "rule_not_in_pinned_versions"}
    ]
    assert len(result.redlines) == 1
    persist_mock.assert_awaited_once()


def test_no_concurrent_session_access_via_gather() -> None:
    """Task 3.5 / C6: the old asyncio.gather(routing.resolve(...), clause_repo...)
    ran two session-bound awaitables concurrently, which SQLAlchemy
    forbids. Task 3.10 reintroduces asyncio.gather, but only over the
    LLM-call phase, which never touches the session (plan P2-E) -- this
    checks for the specific session-bound pattern the old bug had, not for
    asyncio's absence."""
    import inspect

    from app.services.redline import generate as generate_module

    source = inspect.getsource(generate_module)
    assert "gather(routing.resolve" not in source
    assert "gather(clause_repo" not in source


# ---------------------------------------------------------------------------
# Task 3.8 / plan P1-C: never destroy decisions; one row per clause; stale-
# version guard; concurrent-insert recovery.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_decided_redline_is_skipped_and_never_deleted() -> None:
    """A clause that already has a non-'proposed' redline in this run is
    skipped (reason 'decided') -- no delete, no persist, no LLM call --
    regardless of ``force``. This is the core "never destroy a decision"
    invariant."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    run_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    contract.current_version_id = None
    flag = _make_flag(contract_id, clause_id, analysis_run_id=run_id)
    clause = _make_clause(clause_id)
    decided = SimpleNamespace(status="accepted")
    delete_mock = AsyncMock()
    generate_mock = MagicMock()
    session = _make_session()

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(
            f"{_MODULE}.redline_repo.get_existing_redline_for_clause",
            new=AsyncMock(return_value=decided),
        ),
        patch(f"{_MODULE}.redline_repo.delete_proposed_for_clause_in_run", new=delete_mock),
        patch(f"{_MODULE}.llm_call.generate_redline", new=generate_mock),
    ):
        for force in (False, True):
            result = await generate_for_flags(
                session, contract, [flag], "balanced", analysis_run_id=run_id, force=force
            )
            assert result.redlines == []
            assert result.skipped == [{"flag_id": str(flag.id), "reason": "decided"}]

    generate_mock.assert_not_called()
    delete_mock.assert_not_called()


@pytest.mark.asyncio
async def test_proposed_redline_is_regenerated_without_force() -> None:
    """Task 3.12: a 'proposed' row with no recorded input_hash at all (no
    ``rationale`` dict carrying one -- e.g. pre-3.12 data) never matches
    the freshly computed hash, so it is regenerated (deleted + reinserted)
    even without ``force`` -- the fail-safe default when there is nothing
    to compare against."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    flag = _make_flag(contract_id, clause_id)
    clause = _make_clause(clause_id)
    existing_proposed = SimpleNamespace(status="proposed")
    delete_mock = AsyncMock()
    persist_mock = AsyncMock(return_value=(SimpleNamespace(id=uuid.uuid4()), MagicMock()))

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(
            f"{_MODULE}.redline_repo.get_existing_redline_for_clause",
            new=AsyncMock(return_value=existing_proposed),
        ),
        patch(f"{_MODULE}.redline_repo.delete_proposed_for_clause_in_run", new=delete_mock),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", return_value=_make_redline_out()),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=persist_mock),
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=None, force=False
        )

    assert result.skipped == []
    assert len(result.redlines) == 1
    delete_mock.assert_awaited_once()
    persist_mock.assert_awaited_once()


# ---------------------------------------------------------------------------
# Task 3.12 / P2-F + N12: the real per-clause input_hash -- identical
# inputs skip the LLM call entirely; a changed input or `force` triggers
# one. Each test drives two real back-to-back calls against a shared fake
# store so the second call's "existing" row genuinely carries whatever
# rationale the first call's `persist.persist_redline` kwargs produced,
# rather than a canned mock answer that can't prove the hash round-trips.
# ---------------------------------------------------------------------------


class _HashAwareRedlineStore:
    """Like `_FakeRedlineStore` below, but `persist` actually records the
    `input_hash` kwarg into the row's `rationale`, so a second call's
    `get_existing` returns a row whose `rationale.input_hash` is the real
    value `persist_redline` would have stored -- the thing the 3.12 skip
    check compares against."""

    def __init__(self) -> None:
        self.rows: list[SimpleNamespace] = []
        self.persist_calls = 0

    async def get_existing(self, session, contract_id, analysis_run_id, clause_id):
        for row in self.rows:
            if row.contract_id == contract_id and row.clause_id == clause_id:
                return row
        return None

    async def delete_proposed(self, session, contract_id, analysis_run_id, clause_id):
        self.rows = [
            row
            for row in self.rows
            if not (row.contract_id == contract_id and row.clause_id == clause_id)
        ]

    async def persist(
        self,
        session,
        contract_id,
        counterparty_id,
        clause_type,
        flag,
        redline_out,
        render_result,
        stance_mode,
        preferred_language,
        **kwargs,
    ):
        self.persist_calls += 1
        row = SimpleNamespace(
            id=uuid.uuid4(),
            contract_id=contract_id,
            clause_id=flag.clause_id,
            status="proposed",
            rationale={"input_hash": kwargs.get("input_hash")},
        )
        self.rows.append(row)
        return row, MagicMock()


@pytest.mark.asyncio
async def test_identical_inputs_across_two_calls_yield_zero_llm_calls_on_the_second() -> None:
    """Same clause, same flag, same stance, same pinned versions, same NMS
    context -- the second call's input_hash matches what the first call
    stored, so the LLM is never called again and the row is left as it is
    (reason 'unchanged')."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    flag = _make_flag(contract_id, clause_id)
    clause = _make_clause(clause_id)
    store = _HashAwareRedlineStore()
    generate_mock = MagicMock(return_value=_make_redline_out())

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.redline_repo.get_existing_redline_for_clause", new=store.get_existing),
        patch(
            f"{_MODULE}.redline_repo.delete_proposed_for_clause_in_run", new=store.delete_proposed
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", new=generate_mock),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=store.persist),
    ):
        result1 = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=None
        )
        assert len(result1.redlines) == 1
        assert generate_mock.call_count == 1

        result2 = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=None
        )

    assert generate_mock.call_count == 1  # not called again on the second call
    assert result2.redlines == []
    assert result2.skipped == [{"flag_id": str(flag.id), "reason": "unchanged"}]
    assert store.persist_calls == 1


@pytest.mark.asyncio
async def test_changed_stance_mode_triggers_a_fresh_llm_call() -> None:
    """The second call's stance_mode differs (balanced -> firm), which
    changes both the NMS context string and the hash input directly --
    the LLM is called again rather than skipped."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    flag = _make_flag(contract_id, clause_id)
    clause = _make_clause(clause_id)
    store = _HashAwareRedlineStore()
    generate_mock = MagicMock(return_value=_make_redline_out())

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.redline_repo.get_existing_redline_for_clause", new=store.get_existing),
        patch(
            f"{_MODULE}.redline_repo.delete_proposed_for_clause_in_run", new=store.delete_proposed
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", new=generate_mock),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=store.persist),
    ):
        await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=None
        )
        result2 = await generate_for_flags(
            _make_session(), contract, [flag], "firm", analysis_run_id=None
        )

    assert generate_mock.call_count == 2
    assert result2.skipped == []
    assert len(result2.redlines) == 1


@pytest.mark.asyncio
async def test_force_triggers_a_fresh_llm_call_despite_matching_hash() -> None:
    """Identical inputs across both calls (same as the zero-calls test
    above), but the second call passes ``force=True`` -- the matching
    input_hash is bypassed and the LLM is called again."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    flag = _make_flag(contract_id, clause_id)
    clause = _make_clause(clause_id)
    store = _HashAwareRedlineStore()
    generate_mock = MagicMock(return_value=_make_redline_out())

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.redline_repo.get_existing_redline_for_clause", new=store.get_existing),
        patch(
            f"{_MODULE}.redline_repo.delete_proposed_for_clause_in_run", new=store.delete_proposed
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", new=generate_mock),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=store.persist),
    ):
        await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=None
        )
        result2 = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=None, force=True
        )

    assert generate_mock.call_count == 2
    assert result2.skipped == []
    assert len(result2.redlines) == 1


class _FakeRedlineStore:
    """A real, shared, in-memory stand-in for the three redline_repo calls
    generate_for_flags makes around persistence -- not a canned return
    value, so a bug that let regeneration overwrite a decided row, or let
    two calls pile up two rows for one clause, would actually show up as
    extra/changed rows in ``self.rows`` instead of being hidden behind a
    mock that always answers the same way regardless of what happened
    before it."""

    def __init__(self) -> None:
        self.rows: list[SimpleNamespace] = []

    async def get_existing(self, session, contract_id, analysis_run_id, clause_id):
        for row in self.rows:
            if (
                row.contract_id == contract_id
                and row.clause_id == clause_id
                and row.analysis_run_id == analysis_run_id
            ):
                return row
        return None

    async def delete_proposed(self, session, contract_id, analysis_run_id, clause_id):
        self.rows = [
            row
            for row in self.rows
            if not (
                row.contract_id == contract_id
                and row.clause_id == clause_id
                and row.analysis_run_id == analysis_run_id
                and row.status == "proposed"
            )
        ]

    async def persist(
        self,
        session,
        contract_id,
        counterparty_id,
        clause_type,
        flag,
        redline_out,
        render_result,
        stance_mode,
        preferred_language,
        **kwargs,
    ):
        row = SimpleNamespace(
            id=uuid.uuid4(),
            contract_id=contract_id,
            clause_id=flag.clause_id,
            analysis_run_id=kwargs.get("analysis_run_id"),
            status="proposed",
            rationale={},
        )
        self.rows.append(row)
        return row, MagicMock()


@pytest.mark.asyncio
@pytest.mark.parametrize("analysis_run_id", [None, uuid.uuid4()])
@pytest.mark.parametrize("decided_status", ["accepted", "rejected", "auto_applied", "escalated"])
async def test_decided_redline_survives_regeneration_and_stays_one_row_per_clause(
    analysis_run_id, decided_status
) -> None:
    """The task's own acceptance test, run against real shared state
    rather than a canned mock: call generate_for_flags three times for the
    same clause --
      1. first call persists a fresh 'proposed' row;
      2. a human decision lands on it out of band (simulating accept/
         reject/auto_applied/escalated), and a second call must leave it
         completely untouched, with or without ``force``;
      3. repeated calls before any decision lands must still converge on
         exactly one row for the clause, never a growing pile -- verified
         separately below by calling step 1 twice before deciding.
    Exercised with analysis_run_id=None too (plan P1-C's other grain)."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    flag = _make_flag(contract_id, clause_id, analysis_run_id=analysis_run_id)
    clause = _make_clause(clause_id)
    store = _FakeRedlineStore()

    async def _call() -> None:
        return await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=analysis_run_id
        )

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.redline_repo.get_existing_redline_for_clause", new=store.get_existing),
        patch(
            f"{_MODULE}.redline_repo.delete_proposed_for_clause_in_run", new=store.delete_proposed
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", return_value=_make_redline_out()),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=store.persist),
    ):
        # Two back-to-back calls before any decision: still one row, not two.
        result1 = await _call()
        assert len(result1.redlines) == 1
        assert len(store.rows) == 1
        first_row_id = store.rows[0].id

        result2 = await _call()
        assert len(result2.redlines) == 1
        assert len(store.rows) == 1  # regenerated in place, not piled up

        # A human decision lands on the clause's one row, out of band.
        store.rows[0].status = decided_status
        decided_row_id = store.rows[0].id

        for force in (False, True):
            result3 = await generate_for_flags(
                _make_session(),
                contract,
                [flag],
                "balanced",
                analysis_run_id=analysis_run_id,
                force=force,
            )
            assert result3.redlines == []
            assert result3.skipped == [{"flag_id": str(flag.id), "reason": "decided"}]
            assert len(store.rows) == 1
            assert store.rows[0].id == decided_row_id  # untouched -- never deleted or replaced
            assert store.rows[0].status == decided_status

    # first_row_id is captured only to document that regeneration between
    # calls 1 and 2 is free to replace the row (it does, here); decided_row_id
    # is what call 3+ must never change, which the loop above asserts.
    del first_row_id


@pytest.mark.asyncio
async def test_concurrent_insert_integrity_error_recorded_in_skipped() -> None:
    """A concurrent run's insert already landed on the first clause between
    this call's existence check and its own insert, so persisting that one
    flag hits one of migration 030's partial unique indexes. The resulting
    IntegrityError rolls back only that flag's savepoint (no duplicate is
    ever visible) and is recorded in `skipped`, not raised -- and it does
    NOT abort the rest of the batch: a second, healthy flag on a different
    clause still gets persisted in the same call."""
    contract_id = uuid.uuid4()
    clause_id_collides = uuid.uuid4()
    clause_id_ok = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    colliding_flag = _make_flag(contract_id, clause_id_collides)
    ok_flag = _make_flag(contract_id, clause_id_ok)
    clause_collides = _make_clause(clause_id_collides)
    clause_ok = _make_clause(clause_id_ok)
    ok_persisted = SimpleNamespace(id=uuid.uuid4())
    persist_mock = AsyncMock(
        side_effect=[
            IntegrityError("dupe", {}, Exception("unique violation")),
            (ok_persisted, MagicMock()),
        ]
    )

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause_collides, clause_ok]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", return_value=_make_redline_out()),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=persist_mock),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [colliding_flag, ok_flag], "balanced", analysis_run_id=None
        )

    assert result.redlines == [ok_persisted]
    assert result.skipped == [{"flag_id": str(colliding_flag.id), "reason": "concurrent_insert"}]


@pytest.mark.asyncio
async def test_flag_from_a_different_run_is_skipped_as_stale() -> None:
    """``analysis_run_id`` is the caller's one version-consistent run
    (``redlines.py`` resolves it via ``analysis_repo.get_current_run``,
    which only ever returns a run on the contract's *current* version). A
    flag whose own ``analysis_run_id`` doesn't match it -- e.g.
    ``get_flags_for_contract``'s unscoped fallback mixed in a flag from an
    abandoned/demoted run after a version promotion raced ahead of this
    call -- is skipped with reason 'stale_version' before any clause
    lookup, rule resolution or LLM call. No new DB round trip is needed:
    this is decided entirely from data already on the flag and the call's
    own ``analysis_run_id`` argument."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    run_id = uuid.uuid4()
    other_run_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    flag = _make_flag(contract_id, clause_id, analysis_run_id=other_run_id)
    generate_mock = MagicMock()

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(f"{_MODULE}.clause_repo.get_clauses_for_contract", new=AsyncMock(return_value=[])),
        patch(f"{_MODULE}.llm_call.generate_redline", new=generate_mock),
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=run_id
        )

    assert result.redlines == []
    assert result.skipped == [{"flag_id": str(flag.id), "reason": "stale_version"}]
    generate_mock.assert_not_called()


@pytest.mark.asyncio
async def test_flag_and_call_both_without_a_run_is_not_stale() -> None:
    """Neither the flag nor the call has run-scoping information at all
    (legacy data, or a caller that never wired up the run table) -- "no
    run known" must never read as "stale"."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    flag = _make_flag(contract_id, clause_id)  # analysis_run_id=None
    clause = _make_clause(clause_id)
    persist_mock = AsyncMock(return_value=(SimpleNamespace(id=uuid.uuid4()), MagicMock()))

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", return_value=_make_redline_out()),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=persist_mock),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=None
        )

    assert result.skipped == []
    assert len(result.redlines) == 1


# ---------------------------------------------------------------------------
# Task 3.8: redline_repo's own filtering, exercised directly against the
# real statement it builds (no real DB -- consistent with this project's
# policy, but the assertion reads the compiled SQL itself rather than a
# test-side Python predicate standing in for it, so a broken WHERE clause
# can't pass by construction).
# ---------------------------------------------------------------------------


class _RecordingSession:
    """Records every ``execute`` statement; ``get`` fetches return
    *results* in order (a canned row, or None for "not found")."""

    def __init__(self, results: list | None = None) -> None:
        self.executed: list = []
        self._results = list(results or [])

    async def execute(self, stmt):
        self.executed.append(stmt)
        row = self._results.pop(0) if self._results else None

        class _Result:
            def scalars(self):
                class _Scalars:
                    def first(self):
                        return row

                return _Scalars()

        return _Result()

    def compiled(self, index: int = 0) -> str:
        return str(self.executed[index].compile(compile_kwargs={"literal_binds": True}))


@pytest.mark.asyncio
async def test_get_existing_redline_for_clause_filters_by_contract_clause_and_run() -> None:
    from app.db.repositories import redline_repo

    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    run_id = uuid.uuid4()
    canned = SimpleNamespace(status="accepted")
    session = _RecordingSession(results=[canned])

    result = await redline_repo.get_existing_redline_for_clause(
        session, contract_id, run_id, clause_id
    )

    assert result is canned
    sql = session.compiled()
    assert contract_id.hex in sql
    assert clause_id.hex in sql
    assert run_id.hex in sql


@pytest.mark.asyncio
async def test_get_existing_redline_for_clause_null_run_compiles_to_is_null() -> None:
    """``analysis_run_id=None`` must compile to ``analysis_run_id IS NULL``
    (plan P1-C: 'scope the same checks by (contract_id, analysis_run_id IS
    NULL, clause_id)'), never a literal ``= NULL``, which SQL would never
    match against any row -- a contract-scoped grain, not a global "every
    NULL-run redline on every contract" one."""
    from app.db.repositories import redline_repo

    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    session = _RecordingSession(results=[None])

    result = await redline_repo.get_existing_redline_for_clause(
        session, contract_id, None, clause_id
    )

    assert result is None
    sql = session.compiled()
    assert "analysis_run_id IS NULL" in sql
    assert contract_id.hex in sql
    assert clause_id.hex in sql


@pytest.mark.asyncio
async def test_delete_proposed_for_clause_in_run_never_matches_decided_rows() -> None:
    """``delete_proposed_for_clause_in_run`` is the replacement for the old
    unfiltered ``delete_redline_for_flag_in_run`` -- the compiled DELETE
    statement itself must carry a ``status = 'proposed'`` filter, so it can
    never match a decided row."""
    from app.db.repositories import redline_repo

    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    run_id = uuid.uuid4()
    session = _RecordingSession()

    await redline_repo.delete_proposed_for_clause_in_run(session, contract_id, run_id, clause_id)

    assert len(session.executed) == 1
    sql = session.compiled()
    assert "status" in sql
    assert "proposed" in sql
    assert clause_id.hex in sql
    assert run_id.hex in sql


@pytest.mark.asyncio
async def test_delete_proposed_for_clause_in_run_null_run_uses_is_null() -> None:
    """analysis_run_id=None must compile to ``IS NULL``, not ``= NULL``
    (which would never match anything in real SQL)."""
    from app.db.repositories import redline_repo

    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    session = _RecordingSession()

    await redline_repo.delete_proposed_for_clause_in_run(session, contract_id, None, clause_id)

    assert "IS NULL" in session.compiled()


# ---------------------------------------------------------------------------
# Task 3.9 / plan N13: carry decisions across S2 reruns.
# ---------------------------------------------------------------------------


def _make_carried_redline(**overrides) -> SimpleNamespace:
    """A stand-in for a decided ``Redline`` row from a *previous* run,
    as returned by ``redline_repo.get_decided_redline_for_carry_forward``.
    Plain attribute access only -- generate.py never calls a method on it,
    it just reads fields off to build the copy."""
    base = {
        "id": uuid.uuid4(),
        "clause_id": uuid.uuid4(),
        "contract_version_id": uuid.uuid4(),
        "clause_key": uuid.uuid4(),
        "target_clause_id": None,
        "playbook_version_id": uuid.uuid4(),
        "position_id": uuid.uuid4(),
        "objection_id": None,
        "stance_mode": "balanced",
        "position": "preferred",
        "replacement_text": "Previously accepted text.",
        "tracked_changes": [{"op": "replace"}],
        "alternatives": [],
        "explanation": "Old explanation.",
        "counterparty_comment": "Old comment.",
        "rationale": {"flag_type": "missing_clause"},
        "status": "accepted",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_decided_redline_is_carried_forward_on_identical_clause() -> None:
    """Same clause_key, same rule_key, same clause text_sha256 across two
    runs -- the decided redline from the old run is copied into the new
    run's flag with no LLM call and no new decision_event."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    contract.current_version_id = uuid.uuid4()
    run_id = uuid.uuid4()
    flag = _make_flag(
        contract_id, clause_id, rule_key="rk.1", clause_key=clause_key, analysis_run_id=run_id
    )
    clause = _make_clause(clause_id, text_sha256="same-hash")
    carried = _make_carried_redline(clause_id=clause_id, clause_key=clause_key)
    lookup_mock = AsyncMock(return_value=carried)
    llm_mock = MagicMock()
    persist_mock = AsyncMock()
    # Echoes back whatever Redline generate.py built, like the real
    # create_redline (session.add + flush) would -- avoids exercising a
    # bare AsyncMock session's auto-generated (and here pointless) async
    # `.add()`/`.flush()` plumbing in this test.
    create_redline_mock = AsyncMock(side_effect=lambda _session, redline: redline)

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.llm_call.generate_redline", new=llm_mock),
        patch(f"{_MODULE}.persist.persist_redline", new=persist_mock),
        patch(f"{_MODULE}.redline_repo.get_decided_redline_for_carry_forward", new=lookup_mock),
        patch(f"{_MODULE}.redline_repo.create_redline", new=create_redline_mock),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=run_id
        )

    assert result.skipped == []
    llm_mock.assert_not_called()
    persist_mock.assert_not_awaited()
    assert len(result.redlines) == 1
    copy = result.redlines[0]
    assert copy.status == "accepted"
    assert copy.replacement_text == "Previously accepted text."
    assert copy.flag_id == flag.id
    assert copy.rationale["carried_from"] == str(carried.id)
    lookup_mock.assert_awaited_once()
    assert lookup_mock.call_args.args[1] == contract_id
    assert lookup_mock.call_args.args[2] == contract.current_version_id
    assert lookup_mock.call_args.args[4] == clause_key
    assert lookup_mock.call_args.args[5] == "rk.1"
    assert lookup_mock.call_args.args[7] == "same-hash"


@pytest.mark.asyncio
async def test_changed_clause_text_is_regenerated_not_carried_forward() -> None:
    """The lookup helper itself is the exact-match gate on text_sha256; a
    clause whose text changed between runs never resolves to a candidate
    (`get_decided_redline_for_carry_forward` returns None for it), so
    generate_for_flags falls through to ordinary LLM generation."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    contract.current_version_id = uuid.uuid4()
    run_id = uuid.uuid4()
    flag = _make_flag(
        contract_id, clause_id, rule_key="rk.1", clause_key=clause_key, analysis_run_id=run_id
    )
    clause = _make_clause(clause_id, text_sha256="new-hash-after-edit")
    persist_mock = AsyncMock(return_value=(SimpleNamespace(id=uuid.uuid4()), MagicMock()))
    lookup_mock = AsyncMock(return_value=None)

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", return_value=_make_redline_out()),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=persist_mock),
        patch(f"{_MODULE}.redline_repo.get_decided_redline_for_carry_forward", new=lookup_mock),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=run_id
        )

    assert result.skipped == []
    persist_mock.assert_awaited_once()
    assert len(result.redlines) == 1


@pytest.mark.asyncio
async def test_carry_forward_lookup_skipped_when_clause_key_or_hash_unknown() -> None:
    """Fail-safe direction: an unknown clause_key (no X2 matcher result on
    this flag) or an unknown clause text_sha256 must never even attempt
    the carry-forward lookup -- generate_for_flags guards the call itself,
    it does not rely on the repo function to reject a None/None match."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    run_id = uuid.uuid4()
    # flag.clause_key defaults to None (no matcher result on this flag).
    flag = _make_flag(contract_id, clause_id, rule_key="rk.1", analysis_run_id=run_id)
    clause = _make_clause(clause_id, text_sha256="some-hash")
    persist_mock = AsyncMock(return_value=(SimpleNamespace(id=uuid.uuid4()), MagicMock()))
    lookup_mock = AsyncMock(side_effect=AssertionError("must not be called"))

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", return_value=_make_redline_out()),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=persist_mock),
        patch(f"{_MODULE}.redline_repo.get_decided_redline_for_carry_forward", new=lookup_mock),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=run_id
        )

    lookup_mock.assert_not_called()
    assert len(result.redlines) == 1


@pytest.mark.asyncio
async def test_get_decided_redline_for_carry_forward_compiles_expected_filters() -> None:
    """The compiled SELECT carries every identity piece the plan requires:
    clause_key, rule_key, red_line_id (off the joined Flag row), the
    clause's text_sha256 (off the joined Clause row), the contract
    version, a status != 'proposed' guard, and excludes the run currently
    being generated."""
    from app.db.repositories import redline_repo

    contract_id = uuid.uuid4()
    version_id = uuid.uuid4()
    exclude_run_id = uuid.uuid4()
    clause_key = uuid.uuid4()
    red_line_id = uuid.uuid4()
    session = _RecordingSession(results=[None])

    await redline_repo.get_decided_redline_for_carry_forward(
        session,
        contract_id,
        version_id,
        exclude_run_id,
        clause_key,
        "rk.1",
        red_line_id,
        "abc-hash",
    )

    sql = session.compiled()
    assert contract_id.hex in sql
    assert version_id.hex in sql
    assert exclude_run_id.hex in sql
    assert clause_key.hex in sql
    assert red_line_id.hex in sql
    assert "rk.1" in sql
    assert "abc-hash" in sql
    assert "proposed" in sql
    assert "flag" in sql.lower()
    assert "clause" in sql.lower()


@pytest.mark.asyncio
async def test_get_decided_redline_for_carry_forward_null_rule_key_and_red_line_id() -> None:
    """A rule_key/red_line_id of None (an ungoverned red-line flag, or a
    rule-governed one with no red_line_id) must compile to IS NULL on the
    joined Flag row, not a literal `= NULL` that SQL would never match --
    unlike clause_key/text_sha256, which must stay a plain (fail-closed)
    equality so an unknown identity never matches anything."""
    from app.db.repositories import redline_repo

    session = _RecordingSession(results=[None])

    await redline_repo.get_decided_redline_for_carry_forward(
        session,
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
        None,
        None,
        "abc-hash",
    )

    sql = session.compiled()
    assert "rule_key IS NULL" in sql
    assert "red_line_id IS NULL" in sql


# ---------------------------------------------------------------------------
# Task 3.10 / P2-E (part 1): three-phase concurrent generation with partial
# success; each flag below takes the ladder/LLM path (no rule_key, no
# red_line_id), which is the only path phase 2 queues.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_failing_clause_leaves_the_others_persisted_and_recorded_in_failed() -> None:
    """One flag's LLM call raises; the other two flags' redlines are still
    persisted, and the failing flag's id (plus error class/message) lands
    in `failed` instead of aborting the whole batch -- the core "partial
    success" behaviour this task adds."""
    contract_id = uuid.uuid4()
    clause_id_fail = uuid.uuid4()
    clause_id_ok1 = uuid.uuid4()
    clause_id_ok2 = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    flag_fail = _make_flag(contract_id, clause_id_fail)
    flag_ok1 = _make_flag(contract_id, clause_id_ok1)
    flag_ok2 = _make_flag(contract_id, clause_id_ok2)
    clause_fail = _make_clause(clause_id_fail)
    clause_ok1 = _make_clause(clause_id_ok1)
    clause_ok2 = _make_clause(clause_id_ok2)

    def _generate(clause_text, flag, *args, **kwargs):
        if flag.id == flag_fail.id:
            raise LLMError("boom")
        return _make_redline_out()

    persist_mock = AsyncMock(
        side_effect=lambda *a, **k: (SimpleNamespace(id=uuid.uuid4()), MagicMock())
    )

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause_fail, clause_ok1, clause_ok2]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", side_effect=_generate),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=persist_mock),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(),
            contract,
            [flag_fail, flag_ok1, flag_ok2],
            "balanced",
            analysis_run_id=None,
        )

    assert len(result.redlines) == 2
    assert result.skipped == []
    assert result.failed == [
        {"flag_id": str(flag_fail.id), "error_class": "LLMError", "error": "boom"}
    ]
    assert persist_mock.await_count == 2


@pytest.mark.asyncio
async def test_strict_render_failure_on_one_flag_leaves_others_persisted() -> None:
    """Task 5.10 / P2-A part 2 step 5: `strict_render=True` (what
    `review_pipeline.py` now passes) turns a `NonInterferenceError` on one
    flag's render into a `failed` entry for that flag alone -- the other
    flags in the same batch are still persisted, exactly like any other
    phase-2 exception (test above)."""
    from app.services.redline.render import NonInterferenceError

    contract_id = uuid.uuid4()
    clause_id_fail = uuid.uuid4()
    clause_id_ok1 = uuid.uuid4()
    clause_id_ok2 = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    flag_fail = _make_flag(contract_id, clause_id_fail)
    flag_ok1 = _make_flag(contract_id, clause_id_ok1)
    flag_ok2 = _make_flag(contract_id, clause_id_ok2)
    clause_fail = _make_clause(clause_id_fail)
    clause_ok1 = _make_clause(clause_id_ok1)
    clause_ok2 = _make_clause(clause_id_ok2)

    def _render(
        original_text, replacement_text, flag, *, clause_char_start, strict=False, allowed_span=None
    ):
        if flag.id == flag_fail.id and strict:
            raise NonInterferenceError("change falls outside allowed region")
        return _make_render_result()

    persist_mock = AsyncMock(
        side_effect=lambda *a, **k: (SimpleNamespace(id=uuid.uuid4()), MagicMock())
    )

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause_fail, clause_ok1, clause_ok2]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", return_value=_make_redline_out()),
        patch(f"{_MODULE}.render.render", side_effect=_render),
        patch(f"{_MODULE}.persist.persist_redline", new=persist_mock),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(),
            contract,
            [flag_fail, flag_ok1, flag_ok2],
            "balanced",
            analysis_run_id=None,
            strict_render=True,
        )

    assert len(result.redlines) == 2
    assert result.skipped == []
    assert len(result.failed) == 1
    assert result.failed[0]["flag_id"] == str(flag_fail.id)
    assert result.failed[0]["error_class"] == "NonInterferenceError"
    assert persist_mock.await_count == 2


@pytest.mark.asyncio
async def test_strict_render_defaults_to_false_and_does_not_raise() -> None:
    """The default (`strict_render=False`, what the manual `redlines.py`
    route still gets) must behave exactly as before this task -- a flag
    whose render would be flagged as interference under strict mode is
    still persisted, just with `interference_detected=True` on the render
    result, never raised."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    flag = _make_flag(contract_id, clause_id)
    clause = _make_clause(clause_id)
    persist_mock = AsyncMock(return_value=(SimpleNamespace(id=uuid.uuid4()), MagicMock()))

    def _render(
        original_text, replacement_text, flag, *, clause_char_start, strict=False, allowed_span=None
    ):
        assert strict is False
        rr = _make_render_result()
        rr.interference_detected = True
        return rr

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", return_value=_make_redline_out()),
        patch(f"{_MODULE}.render.render", side_effect=_render),
        patch(f"{_MODULE}.persist.persist_redline", new=persist_mock),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=None
        )

    assert result.failed == []
    assert len(result.redlines) == 1


@pytest.mark.asyncio
async def test_concurrency_is_bounded_at_three() -> None:
    """6 flags all need the LLM call; no more than 3 may be in flight (in
    real OS threads, via asyncio.to_thread) at the same time."""
    contract_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    flags = []
    clauses = []
    for _ in range(6):
        clause_id = uuid.uuid4()
        flags.append(_make_flag(contract_id, clause_id))
        clauses.append(_make_clause(clause_id))

    lock = threading.Lock()
    state = {"current": 0, "max": 0}

    def _slow_generate(*args, **kwargs):
        with lock:
            state["current"] += 1
            state["max"] = max(state["max"], state["current"])
        time.sleep(0.05)
        with lock:
            state["current"] -= 1
        return _make_redline_out()

    persist_mock = AsyncMock(
        side_effect=lambda *a, **k: (SimpleNamespace(id=uuid.uuid4()), MagicMock())
    )

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=clauses),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", side_effect=_slow_generate),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=persist_mock),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, flags, "balanced", analysis_run_id=None
        )

    assert len(result.redlines) == 6
    assert result.failed == []
    # A fully sequential implementation would also pass a bare `<= 3`
    # bound, so assert the cap was actually used, not just never exceeded.
    assert state["max"] == 3


@pytest.mark.asyncio
async def test_persist_runs_sequentially_in_prepare_order() -> None:
    """Phase 3 persists in the order flags were queued (gather preserves
    input order in its result list), not completion order -- a flag that
    finishes its (mocked) LLM call "faster" must not jump ahead of one
    queued before it."""
    contract_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    clause_ids = [uuid.uuid4() for _ in range(4)]
    flags = [_make_flag(contract_id, cid) for cid in clause_ids]
    clauses = [_make_clause(cid) for cid in clause_ids]
    flag_order_by_id = {f.id: i for i, f in enumerate(flags)}

    # Reverse-order "completion": the last-queued flag's LLM call returns
    # fastest, the first-queued returns slowest.
    def _generate(clause_text, flag, *args, **kwargs):
        idx = flag_order_by_id[flag.id]
        time.sleep(0.01 * (len(flags) - idx))
        return _make_redline_out()

    persist_order: list[uuid.UUID] = []

    async def _persist(session, contract_id, counterparty_id, clause_type, flag, *a, **k):
        persist_order.append(flag.id)
        return SimpleNamespace(id=uuid.uuid4()), MagicMock()

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=clauses),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", side_effect=_generate),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=_persist),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        await generate_for_flags(_make_session(), contract, flags, "balanced", analysis_run_id=None)

    assert persist_order == [f.id for f in flags]


# ---------------------------------------------------------------------------
# Task 5.6 / P2-C + C5: a clause's other qualifying flags (here, a
# `dependency` flag from a different rule) reach the model as secondary
# issues and persist.py as addressed secondary flags, while still
# producing exactly one redline for the clause.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_secondary_flag_reaches_prompt_and_persist_as_addressed() -> None:
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    primary_rule_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    clause = _make_clause(clause_id)

    primary_flag = _make_flag(
        contract_id, clause_id, matched_rule_id=primary_rule_id, rule_key="liability_cap"
    )
    secondary_flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type="dependency",
        severity="medium",
        source="deterministic",
        char_start=None,
        char_end=None,
        detail={"reason": "liability_cap requires insurance_minimum"},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
        rule_key="insurance_minimum",
    )

    primary_rule = MagicMock(
        id=primary_rule_id, rule_key="liability_cap", positions=[], objections=[]
    )
    secondary_rule = MagicMock(id=uuid.uuid4(), rule_key="insurance_minimum")
    resolved = MagicMock()
    resolved.rules = [primary_rule, secondary_rule]
    resolved.pinned_version_ids = []
    resolved.context_notices = []

    persist_calls: list[dict] = []
    generate_calls: list[dict] = []

    async def _persist(session, contract_id, counterparty_id, clause_type, flag, *args, **kwargs):
        persist_calls.append({"flag": flag, **kwargs})
        return SimpleNamespace(id=uuid.uuid4(), rationale={}), MagicMock()

    def _generate(clause_text, flag, *args, **kwargs):
        generate_calls.append(kwargs)
        return _make_redline_out()

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", side_effect=_generate),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=_persist),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(),
            contract,
            [primary_flag, secondary_flag],
            "balanced",
            analysis_run_id=None,
        )

    # One redline for the clause -- the dependency flag is never queued
    # on its own.
    assert len(result.redlines) == 1
    assert result.skipped == []

    assert len(generate_calls) == 1
    assert generate_calls[0]["secondary_issues"] == [secondary_flag]

    assert len(persist_calls) == 1
    assert persist_calls[0]["flag"].id == primary_flag.id
    secondary_passed = persist_calls[0]["secondary_flags"]
    assert len(secondary_passed) == 1
    passed_flag, passed_rule = secondary_passed[0]
    assert passed_flag.id == secondary_flag.id
    assert passed_rule is secondary_rule


@pytest.mark.asyncio
async def test_secondary_candidates_filtered_by_run_and_stance_guards() -> None:
    """A secondary candidate only "qualifies" when it passes the same
    guards the primary flag itself already passed: not from a different
    (stale) analysis_run, and -- unless it's a `dependency` flag, which is
    never stance-filtered at all -- clears the stance severity gate. Three
    candidates on the primary's clause: a stale-run one, a low-severity
    ordinary one (excluded under `balanced`), and one genuine `dependency`
    flag (admitted unconditionally) -- only the last reaches the prompt."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    run_id = uuid.uuid4()
    primary_rule_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    clause = _make_clause(clause_id)

    # `non_negotiable=True` (primary_rank's top category) deterministically
    # wins stance.queue_clauses's one-per-clause pick over the other
    # same-clause candidates below, all of which are "ungoverned" category
    # -- without this, queue_clauses could just as easily pick one of them
    # instead of the flag this test means to be the primary.
    primary_flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type="high_risk",
        severity="high",
        source="deterministic",
        char_start=0,
        char_end=10,
        detail={},
        matched_rule_id=primary_rule_id,
        created_at=datetime.now(UTC),
        rule_key="liability_cap",
        analysis_run_id=run_id,
        non_negotiable=True,
    )
    stale_secondary = FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type="high_risk",
        severity="high",
        source="deterministic",
        char_start=0,
        char_end=5,
        detail={},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
        analysis_run_id=uuid.uuid4(),  # a different run -- stale
    )
    low_severity_secondary = FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type="high_risk",
        severity="low",  # excluded under 'balanced' (only medium/high queue)
        source="deterministic",
        char_start=0,
        char_end=5,
        detail={},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
        analysis_run_id=run_id,
    )
    dependency_secondary = FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type="dependency",
        severity="medium",
        source="deterministic",
        char_start=None,
        char_end=None,
        detail={"reason": "liability_cap requires insurance_minimum"},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
        rule_key="insurance_minimum",
        analysis_run_id=run_id,
    )
    # Its own rule drifted out of the pinned set (not in resolved.rules) --
    # the same C6 check already applied to the primary flag.
    unpinned_rule_secondary = FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type="high_risk",
        severity="high",
        source="deterministic",
        char_start=0,
        char_end=5,
        detail={},
        matched_rule_id=uuid.uuid4(),  # not in resolved.rules below
        created_at=datetime.now(UTC),
        analysis_run_id=run_id,
    )

    primary_rule = MagicMock(
        id=primary_rule_id, rule_key="liability_cap", positions=[], objections=[]
    )
    resolved = MagicMock()
    resolved.rules = [primary_rule]
    resolved.pinned_version_ids = []
    resolved.context_notices = []

    generate_calls: list[dict] = []

    def _generate(clause_text, flag, *args, **kwargs):
        generate_calls.append(kwargs)
        return _make_redline_out()

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", side_effect=_generate),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(
            f"{_MODULE}.persist.persist_redline",
            new=AsyncMock(
                return_value=(SimpleNamespace(id=uuid.uuid4(), rationale={}), MagicMock())
            ),
        ),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(),
            contract,
            [
                primary_flag,
                stale_secondary,
                low_severity_secondary,
                dependency_secondary,
                unpinned_rule_secondary,
            ],
            "balanced",
            analysis_run_id=run_id,
        )

    assert len(result.redlines) == 1
    assert len(generate_calls) == 1
    secondary_issues = generate_calls[0]["secondary_issues"]
    assert [f.id for f in secondary_issues] == [dependency_secondary.id]


# ---------------------------------------------------------------------------
# Task 5.6 / P2-C: a changed secondary (dependency) flag must invalidate
# the task 3.12 input_hash "unchanged" skip, exactly like any other input.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_changed_dependency_reason_triggers_a_fresh_llm_call() -> None:
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    flag = _make_flag(contract_id, clause_id)
    clause = _make_clause(clause_id)
    store = _HashAwareRedlineStore()
    generate_mock = MagicMock(return_value=_make_redline_out())

    def _dependency_flag(reason: str) -> FlagDTO:
        return FlagDTO(
            id=uuid.uuid4(),
            contract_id=contract_id,
            clause_id=clause_id,
            flag_type="dependency",
            severity="medium",
            source="deterministic",
            char_start=None,
            char_end=None,
            detail={"reason": reason},
            matched_rule_id=None,
            created_at=datetime.now(UTC),
            rule_key="insurance_minimum",
        )

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.redline_repo.get_existing_redline_for_clause", new=store.get_existing),
        patch(
            f"{_MODULE}.redline_repo.delete_proposed_for_clause_in_run", new=store.delete_proposed
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", new=generate_mock),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=store.persist),
    ):
        result1 = await generate_for_flags(
            _make_session(),
            contract,
            [flag, _dependency_flag("first reason")],
            "balanced",
            analysis_run_id=None,
        )
        assert len(result1.redlines) == 1
        assert generate_mock.call_count == 1

        # Same primary flag, but the dependency flag's reason text changed --
        # must NOT be skipped as "unchanged".
        result2 = await generate_for_flags(
            _make_session(),
            contract,
            [flag, _dependency_flag("second, different reason")],
            "balanced",
            analysis_run_id=None,
        )

    assert generate_mock.call_count == 2
    assert result2.skipped == []
    assert len(result2.redlines) == 1


# ---------------------------------------------------------------------------
# Task 5.6 / P2-C: render.render's non-interference check must not fire a
# false positive when the model edits a secondary issue's own quote, which
# sits outside the primary flag's own narrow [char_start, char_end] span --
# exercised against the real (unmocked) render module, unlike every test
# above, which patches it out.
# ---------------------------------------------------------------------------


def test_render_span_widened_to_cover_anchored_secondary_quotes() -> None:
    """Editing both the primary quote and a secondary quote elsewhere in
    the clause must not be misread as interference, now that the render
    span is widened to cover every anchored secondary issue too."""
    from app.services.redline.generate import _generate_render_and_open

    clause_text = "Vendor shall indemnify Customer for breach. Vendor liability is uncapped."
    primary_flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=uuid.uuid4(),
        flag_type="high_risk",
        severity="high",
        source="deterministic",
        char_start=clause_text.index("uncapped"),
        char_end=clause_text.index("uncapped") + len("uncapped"),
        detail={"reason": "uncapped liability"},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
    )
    secondary_flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=primary_flag.contract_id,
        clause_id=primary_flag.clause_id,
        flag_type="high_risk",
        severity="medium",
        source="deterministic",
        char_start=clause_text.index("indemnify"),
        char_end=clause_text.index("indemnify") + len("indemnify"),
        detail={"reason": "overbroad indemnity"},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
    )

    redline_out = _make_redline_out()
    redline_out.replacement_text = (
        "Vendor shall defend Customer for breach. Vendor liability is capped at fees paid."
    )

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=redline_out):
        _, render_result, _warnings, *_ = _generate_render_and_open(
            clause_text,
            primary_flag,
            None,
            "ctx",
            "balanced",
            [],
            None,
            None,
            None,
            0,
            secondary_flags=[secondary_flag],
        )

    assert render_result.interference_detected is False


def test_render_not_widened_without_secondary_flags_still_flags_out_of_span_edit() -> None:
    """Sanity check for the test above: with no secondary flags at all,
    the same out-of-span edit to the "indemnify" sentence IS interference
    -- proving the widening in the first test is actually doing something,
    not just a render.render change that always returns False."""
    from app.services.redline.generate import _generate_render_and_open

    clause_text = "Vendor shall indemnify Customer for breach. Vendor liability is uncapped."
    primary_flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=uuid.uuid4(),
        flag_type="high_risk",
        severity="high",
        source="deterministic",
        char_start=clause_text.index("uncapped"),
        char_end=clause_text.index("uncapped") + len("uncapped"),
        detail={"reason": "uncapped liability"},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
    )

    redline_out = _make_redline_out()
    redline_out.replacement_text = (
        "Vendor shall defend Customer for breach. Vendor liability is capped at fees paid."
    )

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=redline_out):
        _, render_result, _warnings, *_ = _generate_render_and_open(
            clause_text, primary_flag, None, "ctx", "balanced", [], None, None, None, 0
        )

    assert render_result.interference_detected is True


def test_render_span_not_widened_by_secondary_with_unresolvable_quote() -> None:
    """A secondary flag whose char_start/char_end don't fit the clause text
    at all (stale/mismatched offsets -- the same risk `verified_quote`
    already guards against for the primary) must never widen the render
    window: doing so would push it outside the clause and fail the
    non-interference check *open* (render.render's own `unanchored`
    branch), which is the opposite of the fail-safe direction. The
    out-of-span "indemnify"->"defend" edit must still be caught."""
    from app.services.redline.generate import _generate_render_and_open

    clause_text = "Vendor shall indemnify Customer for breach. Vendor liability is uncapped."
    primary_flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=uuid.uuid4(),
        flag_type="high_risk",
        severity="high",
        source="deterministic",
        char_start=clause_text.index("uncapped"),
        char_end=clause_text.index("uncapped") + len("uncapped"),
        detail={"reason": "uncapped liability"},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
    )
    # char_end is past len(clause_text) -- unresolvable, must be ignored.
    unresolvable_secondary = FlagDTO(
        id=uuid.uuid4(),
        contract_id=primary_flag.contract_id,
        clause_id=primary_flag.clause_id,
        flag_type="high_risk",
        severity="medium",
        source="deterministic",
        char_start=len(clause_text) - 2,
        char_end=len(clause_text) + 50,
        detail={"reason": "stale offsets"},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
    )

    redline_out = _make_redline_out()
    redline_out.replacement_text = (
        "Vendor shall defend Customer for breach. Vendor liability is capped at fees paid."
    )

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=redline_out):
        _, render_result, _warnings, *_ = _generate_render_and_open(
            clause_text,
            primary_flag,
            None,
            "ctx",
            "balanced",
            [],
            None,
            None,
            None,
            0,
            secondary_flags=[unresolvable_secondary],
        )

    assert render_result.interference_detected is True
    assert render_result.unanchored is False


def test_full_rewrite_replacement_does_not_trigger_interference() -> None:
    """Task 5.10 step 3/4: a wholesale rung-0 fallback
    (`redline_out.full_rewrite = True`) replaces the WHOLE clause/target
    span -- a deliberate replacement, not an anomalous edit -- so it must
    never be flagged as interference, even though almost everything in the
    clause changed and the flag's own quote is narrow. Exercised against
    the real (unmocked) render module, like the secondary-widening tests
    above."""
    from app.services.redline.generate import _generate_render_and_open

    clause_text = "Vendor shall indemnify Customer for breach. Vendor liability is uncapped."
    primary_flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=uuid.uuid4(),
        flag_type="high_risk",
        severity="high",
        source="deterministic",
        char_start=clause_text.index("uncapped"),
        char_end=clause_text.index("uncapped") + len("uncapped"),
        detail={"reason": "uncapped liability"},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
    )

    redline_out = _make_redline_out()
    redline_out.full_rewrite = True
    # Completely different wording throughout -- would trip the
    # non-interference check under the flag's own narrow span (or even
    # under the sentence-widened span), were it not for full_rewrite's
    # whole-target-span override.
    redline_out.replacement_text = (
        "Supplier agrees to defend and indemnify Customer against all third-party claims, "
        "subject to a liability cap equal to fees paid in the preceding twelve months."
    )

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=redline_out):
        _, render_result, _warnings, *_ = _generate_render_and_open(
            clause_text, primary_flag, None, "ctx", "balanced", [], None, None, None, 0
        )

    assert render_result.interference_detected is False
    assert render_result.unanchored is False


@pytest.mark.asyncio
async def test_ordinary_loser_qualifies_and_reaches_persist_with_resolved_rule() -> None:
    """The spec's literal "two flags on one clause" case with ordinary
    (non-dependency) flags: ``loser`` is an eligible flag on the same
    clause as ``primary`` that lost the per-clause pick to it, from a
    *different*, pinned rule. It must still reach both
    ``llm_call.generate_redline`` (as a secondary issue) and
    ``persist.persist_redline`` (as a resolved ``(flag, rule)`` pair)."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    primary_rule_id = uuid.uuid4()
    loser_rule_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    clause = _make_clause(clause_id)

    # non_negotiable=True deterministically wins the per-clause pick over
    # `loser` (same "ungoverned"-vs-"non_negotiable" category gap used
    # above).
    primary_flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type="high_risk",
        severity="high",
        source="deterministic",
        char_start=0,
        char_end=5,
        detail={},
        matched_rule_id=primary_rule_id,
        created_at=datetime.now(UTC),
        rule_key="liability_cap",
        non_negotiable=True,
    )
    loser = FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type="high_risk",
        severity="high",
        source="deterministic",
        char_start=10,
        char_end=15,
        detail={"reason": "a second, unrelated issue"},
        matched_rule_id=loser_rule_id,
        created_at=datetime.now(UTC),
        rule_key="insurance_minimum",
    )

    primary_rule = MagicMock(
        id=primary_rule_id, rule_key="liability_cap", positions=[], objections=[]
    )
    loser_rule = MagicMock(id=loser_rule_id, rule_key="insurance_minimum")
    resolved = MagicMock()
    resolved.rules = [primary_rule, loser_rule]
    resolved.pinned_version_ids = []
    resolved.context_notices = []

    persist_calls: list[dict] = []
    generate_calls: list[dict] = []

    async def _persist(session, contract_id, counterparty_id, clause_type, flag, *args, **kwargs):
        persist_calls.append({"flag": flag, **kwargs})
        return SimpleNamespace(id=uuid.uuid4(), rationale={}), MagicMock()

    def _generate(clause_text, flag, *args, **kwargs):
        generate_calls.append(kwargs)
        return _make_redline_out()

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", side_effect=_generate),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=_persist),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [primary_flag, loser], "balanced", analysis_run_id=None
        )

    assert len(result.redlines) == 1
    assert len(generate_calls) == 1
    assert [f.id for f in generate_calls[0]["secondary_issues"]] == [loser.id]

    assert len(persist_calls) == 1
    assert persist_calls[0]["flag"].id == primary_flag.id
    secondary_passed = persist_calls[0]["secondary_flags"]
    assert len(secondary_passed) == 1
    passed_flag, passed_rule = secondary_passed[0]
    assert passed_flag.id == loser.id
    assert passed_rule is loser_rule


@pytest.mark.asyncio
async def test_pre_approved_dependency_flag_never_reaches_secondary_issues() -> None:
    """A dependency flag already annotated pre_approved (exceptions.py's
    reuse pass) is `eligibility.classify`'s own job to skip -- confirmed
    end to end here: it never appears in `secondary_issues` sent to the
    model, and never in the persisted redline's `addressed_flag_ids`."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    primary_rule_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    clause = _make_clause(clause_id)

    primary_flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type="high_risk",
        severity="high",
        source="deterministic",
        char_start=0,
        char_end=5,
        detail={},
        matched_rule_id=primary_rule_id,
        created_at=datetime.now(UTC),
        rule_key="liability_cap",
        non_negotiable=True,
    )
    pre_approved_dependency = FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type="dependency",
        severity="medium",
        source="deterministic",
        char_start=None,
        char_end=None,
        detail={"reason": "already accepted", "pre_approved": True},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
        rule_key="insurance_minimum",
    )

    primary_rule = MagicMock(
        id=primary_rule_id, rule_key="liability_cap", positions=[], objections=[]
    )
    resolved = MagicMock()
    resolved.rules = [primary_rule]
    resolved.pinned_version_ids = []
    resolved.context_notices = []

    persist_calls: list[dict] = []
    generate_calls: list[dict] = []

    async def _persist(session, contract_id, counterparty_id, clause_type, flag, *args, **kwargs):
        persist_calls.append({"flag": flag, **kwargs})
        return SimpleNamespace(
            id=uuid.uuid4(),
            rationale={"addressed_flag_ids": [str(flag.id)]},
        ), MagicMock()

    def _generate(clause_text, flag, *args, **kwargs):
        generate_calls.append(kwargs)
        return _make_redline_out()

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", side_effect=_generate),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=_persist),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(),
            contract,
            [primary_flag, pre_approved_dependency],
            "balanced",
            analysis_run_id=None,
        )

    assert len(result.redlines) == 1
    assert len(generate_calls) == 1
    assert generate_calls[0]["secondary_issues"] == []
    assert len(persist_calls) == 1
    assert persist_calls[0]["secondary_flags"] == []


# ---------------------------------------------------------------------------
# Task 5.7 / N9: withheld rungs (context-dependent fallbacks
# select_offered_positions drops silently) reach persist.py's rationale
# assembly, without being added to the offered ladder itself.
# ---------------------------------------------------------------------------


def _real_position(
    kind: str,
    rung: int | None,
    conditions: dict | None = None,
):
    from app.schemas.playbook import RulePositionResponse

    now = datetime.now(UTC)
    return RulePositionResponse(
        id=uuid.uuid4(),
        rule_id=uuid.uuid4(),
        kind=kind,
        rung=rung,
        label=f"{kind} {rung}",
        language=f"{kind} language.",
        summary=None,
        zone="green" if kind == "preferred" else "yellow",
        approver_role_id=None,
        conditions=conditions,
        give_get=None,
        internal_note=None,
        created_at=now,
        updated_at=now,
    )


@pytest.mark.asyncio
async def test_withheld_rung_reaches_persist_and_is_not_offered() -> None:
    """A fallback whose conditions name a context key the deal's context
    never supplies is dropped from the offered ladder (`matches()`'s plain
    fail-closed behaviour, unchanged), but must still surface in
    `persist.persist_redline`'s own `withheld_rungs` kwarg with the
    missing key recorded -- never silently included in, or silently
    dropped with no trace from, what was actually offered."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    # No `deal_value_band` key at all -- the exact "missing", not
    # "present but non-matching", case N9 covers.
    contract = _make_contract(contract_id=contract_id, context={})
    clause = _make_clause(clause_id)

    primary_flag = _make_flag(contract_id, clause_id, rule_key="liability_cap")

    preferred = _real_position(kind="preferred", rung=0)
    withheld_fallback = _real_position(
        kind="fallback", rung=2, conditions={"deal_value_band": ["enterprise"]}
    )
    rule = SimpleNamespace(
        id=rule_id,
        rule_key="liability_cap",
        clause_type="limitation_of_liability",
        positions=[preferred, withheld_fallback],
        objections=[],
        negotiable=True,
        playbook_version_id=uuid.uuid4(),
        position_summary=None,
        risk_rationale=None,
    )
    resolved = MagicMock()
    resolved.rules = [rule]
    resolved.pinned_version_ids = []
    resolved.context_notices = []

    persist_calls: list[dict] = []
    generate_calls: list[tuple] = []

    async def _persist(session, contract_id, counterparty_id, clause_type, flag, *args, **kwargs):
        persist_calls.append({"flag": flag, **kwargs})
        return SimpleNamespace(id=uuid.uuid4(), rationale={}), MagicMock()

    def _generate(clause_text, flag, preferred_language, nms_context, stance_mode, *rest, **kwargs):
        generate_calls.append((rest, kwargs))
        return _make_redline_out()

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", side_effect=_generate),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=_persist),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [primary_flag], "balanced", analysis_run_id=None
        )

    assert result.skipped == []
    assert len(result.redlines) == 1
    assert len(persist_calls) == 1
    withheld = persist_calls[0]["withheld_rungs"]
    assert withheld == [
        {"rung": 2, "reason": "missing_context", "missing_keys": ["deal_value_band"]}
    ]
    # Never added to the offered ladder itself -- the positional
    # fallback_positions list generate_redline was actually called with
    # (positional arg after stance_mode) must not contain the withheld one.
    assert len(generate_calls) == 1
    offered_rest = generate_calls[0][0]
    offered_positions = offered_rest[0] if offered_rest else []
    assert withheld_fallback.id not in {p.id for p in offered_positions}


@pytest.mark.asyncio
async def test_no_withheld_rungs_when_context_satisfies_conditions() -> None:
    """Regression: when the deal's context *does* supply the key, the
    fallback is offered normally and withheld_rungs is empty."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id, context={"deal_value_band": "enterprise"})
    clause = _make_clause(clause_id)

    primary_flag = _make_flag(contract_id, clause_id, rule_key="liability_cap")

    preferred = _real_position(kind="preferred", rung=0)
    fallback = _real_position(
        kind="fallback", rung=1, conditions={"deal_value_band": ["enterprise"]}
    )
    rule = SimpleNamespace(
        id=rule_id,
        rule_key="liability_cap",
        clause_type="limitation_of_liability",
        positions=[preferred, fallback],
        objections=[],
        negotiable=True,
        playbook_version_id=uuid.uuid4(),
        position_summary=None,
        risk_rationale=None,
    )
    resolved = MagicMock()
    resolved.rules = [rule]
    resolved.pinned_version_ids = []
    resolved.context_notices = []

    persist_calls: list[dict] = []

    async def _persist(session, contract_id, counterparty_id, clause_type, flag, *args, **kwargs):
        persist_calls.append({"flag": flag, **kwargs})
        return SimpleNamespace(id=uuid.uuid4(), rationale={}), MagicMock()

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", return_value=_make_redline_out()),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=_persist),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        await generate_for_flags(
            _make_session(), contract, [primary_flag], "balanced", analysis_run_id=None
        )

    assert persist_calls[0]["withheld_rungs"] == []


# ---------------------------------------------------------------------------
# Task 6.3 / N15, R7, D8: residual risk reaches persist.persist_redline.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_residual_computed_and_passed_to_persist() -> None:
    """A governed flag's phase-3 persist call carries a non-empty
    `residual` kwarg, keyed by the rule's own rule_key, with the rung's
    declared zone as its baseline (no red-line rescan match, no retained
    breaching value in the final text)."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    clause = _make_clause(clause_id)
    clause.text = "Liability capped at 12 months."

    primary_flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type="deviation",
        severity="medium",
        source="deterministic",
        char_start=None,
        char_end=None,
        detail={},
        matched_rule_id=None,
        rule_key="liability_cap",
        created_at=datetime.now(UTC),
    )

    preferred = _real_position(kind="preferred", rung=0)
    fallback = _real_position(kind="fallback", rung=1)
    rule = SimpleNamespace(
        id=rule_id,
        rule_key="liability_cap",
        clause_type="limitation_of_liability",
        positions=[preferred, fallback],
        objections=[],
        red_lines=[],
        parameters=[],
        negotiable=True,
        playbook_version_id=uuid.uuid4(),
        position_summary=None,
        risk_rationale=None,
    )
    resolved = MagicMock()
    resolved.rules = [rule]
    resolved.pinned_version_ids = []
    resolved.context_notices = []

    redline_out = _make_redline_out()
    redline_out.replacement_text = "Liability capped at 24 months."
    redline_out.alternatives = []
    redline_out.full_rewrite = False

    persist_calls: list[dict] = []

    async def _persist(session, contract_id, counterparty_id, clause_type, flag, *args, **kwargs):
        persist_calls.append({"flag": flag, **kwargs})
        return SimpleNamespace(id=uuid.uuid4(), rationale={}), MagicMock()

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", return_value=redline_out),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=_persist),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [primary_flag], "balanced", analysis_run_id=None
        )

    assert result.skipped == []
    assert len(persist_calls) == 1
    residual = persist_calls[0]["residual"]
    assert residual is not None
    assert residual["liability_cap"]["zone"] == preferred.zone
    assert residual["liability_cap"]["basis"] == "full"


@pytest.mark.asyncio
async def test_residual_red_when_breaching_value_retained() -> None:
    """A redline that leaves the originally-flagged breaching value intact
    in the final text residuals red, with a `breaching_value_retained`
    check -- §R7's "a retained '36 months' gives red with a warning"."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    clause = _make_clause(clause_id)
    clause.text = "Liability capped at 36 months."
    clause.char_start = 0

    primary_flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=contract_id,
        clause_id=clause_id,
        flag_type="deviation",
        severity="high",
        source="deterministic",
        char_start=20,
        char_end=29,
        detail={"quote": "36 months"},
        matched_rule_id=None,
        rule_key="liability_cap",
        created_at=datetime.now(UTC),
    )

    preferred = _real_position(kind="preferred", rung=0)
    fallback = _real_position(kind="fallback", rung=1)
    rule = SimpleNamespace(
        id=rule_id,
        rule_key="liability_cap",
        clause_type="limitation_of_liability",
        positions=[preferred, fallback],
        objections=[],
        red_lines=[],
        parameters=[],
        negotiable=True,
        playbook_version_id=uuid.uuid4(),
        position_summary=None,
        risk_rationale=None,
    )
    resolved = MagicMock()
    resolved.rules = [rule]
    resolved.pinned_version_ids = []
    resolved.context_notices = []

    redline_out = _make_redline_out()
    # The replacement still contains the clause's original breaching
    # value ("36 months") verbatim -- the redline nominally resolves to a
    # different (fallback) rung, but the number itself never changed.
    redline_out.replacement_text = "Liability capped at 36 months, as before."
    redline_out.alternatives = []
    redline_out.full_rewrite = False

    persist_calls: list[dict] = []

    async def _persist(session, contract_id, counterparty_id, clause_type, flag, *args, **kwargs):
        persist_calls.append({"flag": flag, **kwargs})
        return SimpleNamespace(id=uuid.uuid4(), rationale={}), MagicMock()

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", return_value=redline_out),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=_persist),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [primary_flag], "balanced", analysis_run_id=None
        )

    assert result.skipped == []
    assert len(persist_calls) == 1
    residual = persist_calls[0]["residual"]
    assert residual["liability_cap"]["zone"] == "red"
    assert residual["liability_cap"]["checks"]["breaching_value_retained"] is True


# ---------------------------------------------------------------------------
# Task 5.8 / N10: target the sub-clause that contains the flag.
# ---------------------------------------------------------------------------


def _make_tree_clause(
    clause_id: uuid.UUID,
    text: str,
    char_start: int,
    *,
    parent_id: uuid.UUID | None = None,
    clause_type: str = "indemnification",
) -> SimpleNamespace:
    """A real (non-MagicMock) clause-tree node -- unlike ``_make_clause``,
    ``char_end``/``parent_id`` are always real values here, since
    ``targeting.find_target_clause``/``splice_replacement`` actually read
    them (``_make_clause``'s bare ``MagicMock`` stand-in never needs to,
    for every *other* test in this file -- see ``targeting.py``'s own
    docstring for why a parent_id-less clause set never touches a mock's
    unset ``char_end`` at all)."""
    return SimpleNamespace(
        id=clause_id,
        text=text,
        char_start=char_start,
        char_end=char_start + len(text),
        parent_id=parent_id,
        clause_type=clause_type,
        text_sha256="tree-hash",
    )


@pytest.mark.asyncio
async def test_flag_inside_one_child_targets_only_that_child() -> None:
    """A flag fully inside child clause 2 (of a level-1 parent with
    children 1, 2, 3): only child 2's own text is sent to the LLM, and
    only child 2's portion of the final spliced text changes -- the
    sibling children's text is untouched."""
    contract_id = uuid.uuid4()
    level1_id = uuid.uuid4()

    level1_text = "A. First sentence. B. Second sentence. C. Third sentence."
    child1_text = "A. First sentence. "
    child2_text = "B. Second sentence. "
    child3_text = "C. Third sentence."
    assert level1_text == child1_text + child2_text + child3_text

    level1 = _make_tree_clause(level1_id, level1_text, 0)
    child1 = _make_tree_clause(uuid.uuid4(), child1_text, 0, parent_id=level1_id)
    child2 = _make_tree_clause(uuid.uuid4(), child2_text, len(child1_text), parent_id=level1_id)
    child3 = _make_tree_clause(
        uuid.uuid4(), child3_text, len(child1_text) + len(child2_text), parent_id=level1_id
    )
    all_clauses = [level1, child1, child2, child3]

    flag_start = child2.char_start + child2_text.index("Second")
    flag_end = flag_start + len("Second")
    contract = _make_contract(contract_id=contract_id)
    flag = _make_flag(contract_id, level1_id)
    flag = flag.model_copy(update={"char_start": flag_start, "char_end": flag_end})

    revised_child2_text = "B2. Revised second sentence. "

    captured: dict = {}

    def _fake_generate_redline(clause_text, flag_arg, *args, **kwargs):
        captured["clause_text"] = clause_text
        captured["clause_char_start"] = kwargs.get("clause_char_start")
        out = _make_redline_out()
        out.replacement_text = revised_child2_text
        return out

    persist_calls: list[dict] = []

    async def _persist(
        session, contract_id, counterparty_id, clause_type, flag_arg, *args, **kwargs
    ):
        persist_calls.append({"redline_out": args[0], **kwargs})
        return SimpleNamespace(id=uuid.uuid4(), rationale={}), MagicMock()

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=all_clauses),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", side_effect=_fake_generate_redline),
        patch(f"{_MODULE}.persist.persist_redline", new=_persist),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=None
        )

    assert result.failed == []
    assert result.skipped == []

    # Only child 2's own text reached the LLM -- never the full level-1 text.
    assert captured["clause_text"] == child2_text
    assert captured["clause_char_start"] == child2.char_start

    final_text = persist_calls[0]["redline_out"].replacement_text
    expected = child1_text + revised_child2_text + child3_text
    assert final_text == expected
    # Nothing outside child 2's own span changed.
    assert final_text[: len(child1_text)] == child1_text
    assert final_text[len(child1_text) + len(revised_child2_text) :] == child3_text


@pytest.mark.asyncio
async def test_flag_crossing_two_children_uses_level1_parent() -> None:
    """A flag whose span crosses two children (fully contained by
    neither) falls back to the level-1 parent -- the full level-1 text is
    sent to the LLM, exactly as if there were no clause tree at all."""
    contract_id = uuid.uuid4()
    level1_id = uuid.uuid4()

    level1_text = "A. First sentence. B. Second sentence."
    child1_text = "A. First sentence. "
    child2_text = "B. Second sentence."
    assert level1_text == child1_text + child2_text

    level1 = _make_tree_clause(level1_id, level1_text, 0)
    child1 = _make_tree_clause(uuid.uuid4(), child1_text, 0, parent_id=level1_id)
    child2 = _make_tree_clause(uuid.uuid4(), child2_text, len(child1_text), parent_id=level1_id)
    all_clauses = [level1, child1, child2]

    # Starts inside child1 ("sentence"), ends inside child2 ("Second") --
    # crosses the boundary between them.
    flag_start = child1.char_start + child1_text.index("sentence")
    flag_end = child2.char_start + child2_text.index("Second") + len("Second")
    contract = _make_contract(contract_id=contract_id)
    flag = _make_flag(contract_id, level1_id)
    flag = flag.model_copy(update={"char_start": flag_start, "char_end": flag_end})

    captured: dict = {}

    def _fake_generate_redline(clause_text, flag_arg, *args, **kwargs):
        captured["clause_text"] = clause_text
        out = _make_redline_out()
        out.replacement_text = "Replaced whole clause."
        return out

    persist_calls: list[dict] = []

    async def _persist(
        session, contract_id, counterparty_id, clause_type, flag_arg, *args, **kwargs
    ):
        persist_calls.append({"redline_out": args[0], **kwargs})
        return SimpleNamespace(id=uuid.uuid4(), rationale={}), MagicMock()

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=all_clauses),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", side_effect=_fake_generate_redline),
        patch(f"{_MODULE}.persist.persist_redline", new=_persist),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=None
        )

    assert result.failed == []
    assert captured["clause_text"] == level1_text
    assert persist_calls[0]["redline_out"].replacement_text == "Replaced whole clause."


@pytest.mark.asyncio
async def test_level1_only_clause_set_records_target_clause_id_as_itself() -> None:
    """Today's real seed shape -- no clause has a parent_id at all. The
    target is the level-1 clause itself, generation/rendering behaves
    exactly as before this task, and `target_clause_id` is still recorded
    (as the level-1 clause's own id) on both the redline row and its
    rationale."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id)
    flag = _make_flag(contract_id, clause_id)
    clause = _make_clause(clause_id)

    persisted = SimpleNamespace(id=uuid.uuid4(), rationale={})
    persist_mock = AsyncMock(return_value=(persisted, MagicMock()))

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=_make_resolved())),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", return_value=_make_redline_out()),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=persist_mock),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=None
        )

    assert result.failed == []
    assert result.redlines == [persisted]
    assert persisted.target_clause_id == clause_id
    assert persisted.rationale["target_clause_id"] == str(clause_id)


# ---------------------------------------------------------------------------
# Task 6.1 / N11: stance x zone policy wired through generate_for_flags.
# ---------------------------------------------------------------------------


def _n11_rule(rule_id: uuid.UUID, positions: list) -> SimpleNamespace:
    return SimpleNamespace(
        id=rule_id,
        rule_key="liability_cap",
        clause_type="limitation_of_liability",
        positions=positions,
        objections=[],
        negotiable=True,
        playbook_version_id=uuid.uuid4(),
        position_summary=None,
        risk_rationale=None,
    )


@pytest.mark.asyncio
async def test_firm_stance_only_offers_green_rung_to_the_model() -> None:
    """D1 / §R6: firm stance, a rule with green + yellow fallback rungs --
    only the green one reaches llm_call.generate_redline's own
    fallback_positions argument."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id, context={})
    clause = _make_clause(clause_id)

    flag = _make_flag(contract_id, clause_id, rule_key="liability_cap", severity="low")

    preferred = _real_position(kind="preferred", rung=0)
    preferred.zone = "green"
    green_fallback = _real_position(kind="fallback", rung=1)
    green_fallback.zone = "green"
    yellow_fallback = _real_position(kind="fallback", rung=2)
    yellow_fallback.zone = "yellow"
    rule = _n11_rule(rule_id, [preferred, green_fallback, yellow_fallback])

    resolved = MagicMock()
    resolved.rules = [rule]
    resolved.pinned_version_ids = []
    resolved.context_notices = []

    generate_calls: list[tuple] = []

    def _generate(clause_text, flag, preferred_language, nms_context, stance_mode, *rest, **kwargs):
        generate_calls.append((rest, kwargs))
        return _make_redline_out()

    persisted = SimpleNamespace(id=uuid.uuid4(), rationale={})

    async def _persist(session, contract_id, counterparty_id, clause_type, flag, *args, **kwargs):
        return persisted, MagicMock()

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", side_effect=_generate),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=_persist),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "firm", analysis_run_id=None
        )

    assert result.skipped == []
    assert len(generate_calls) == 1
    offered_rest = generate_calls[0][0]
    offered_positions = offered_rest[0] if offered_rest else []
    assert {p.id for p in offered_positions} == {green_fallback.id}


@pytest.mark.asyncio
async def test_nms_context_never_widens_the_offered_ladder() -> None:
    """Step 5: NMS/counterparty_pattern context is prompt-only advisory
    color -- it must never change which rungs the stance+zone policy
    offers. Run the same firm-stance clause twice, once with no prior
    history and once with a favorable high-acceptance pattern, and assert
    the actual fallback_positions handed to the model are identical
    (and still exclude the yellow rung) either way."""
    rule_id = uuid.uuid4()

    async def _run(pattern) -> list:
        contract_id = uuid.uuid4()
        clause_id = uuid.uuid4()
        contract = _make_contract(contract_id=contract_id, context={})
        clause = _make_clause(clause_id)
        flag = _make_flag(contract_id, clause_id, rule_key="liability_cap", severity="low")

        preferred = _real_position(kind="preferred", rung=0)
        preferred.zone = "green"
        green_fallback = _real_position(kind="fallback", rung=1)
        green_fallback.zone = "green"
        yellow_fallback = _real_position(kind="fallback", rung=2)
        yellow_fallback.zone = "yellow"
        rule = _n11_rule(rule_id, [preferred, green_fallback, yellow_fallback])

        resolved = MagicMock()
        resolved.rules = [rule]
        resolved.pinned_version_ids = []
        resolved.context_notices = []

        generate_calls: list[tuple] = []

        def _generate(
            clause_text, flag, preferred_language, nms_context, stance_mode, *rest, **kwargs
        ):
            generate_calls.append((rest, kwargs))
            return _make_redline_out()

        persisted = SimpleNamespace(id=uuid.uuid4(), rationale={})

        async def _persist(session, contract_id, counterparty_id, clause_type, flag, *a, **kw):
            return persisted, MagicMock()

        with (
            patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
            patch(
                f"{_MODULE}.clause_repo.get_clauses_for_contract",
                new=AsyncMock(return_value=[clause]),
            ),
            patch(
                f"{_MODULE}.nms_repo.get_counterparty_pattern",
                new=AsyncMock(return_value=pattern),
            ),
            patch(f"{_MODULE}.llm_call.generate_redline", side_effect=_generate),
            patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
            patch(f"{_MODULE}.persist.persist_redline", new=_persist),
            _NO_EXISTING_REDLINE,
            _DELETE_PROPOSED_NOOP,
        ):
            await generate_for_flags(
                _make_session(), contract, [flag], "firm", analysis_run_id=None
            )

        offered_rest = generate_calls[0][0]
        return offered_rest[0] if offered_rest else []

    from app.db.repositories.nms_repo import CounterpartyPattern

    no_history_offered = await _run(None)
    favorable_pattern = CounterpartyPattern(
        counterparty_id=uuid.uuid4(),
        clause_type="limitation_of_liability",
        accept_rate=0.95,
        decided_count=10,
        last_closed_text="Accepted the fallback language.",
    )
    favorable_offered = await _run(favorable_pattern)

    # Each `_run` call builds its own fresh RulePositionResponse rows (new
    # ids), so compare by rung/zone rather than identity -- the point is
    # that the *shape* of what's offered (one green rung, never the yellow
    # one) is unaffected by which NMS pattern fed the prompt.
    no_history_rungs = {(p.rung, p.zone) for p in no_history_offered}
    favorable_rungs = {(p.rung, p.zone) for p in favorable_offered}
    assert len(no_history_offered) == 1
    assert no_history_rungs == favorable_rungs == {(1, "green")}


@pytest.mark.asyncio
async def test_reviewer_pattern_reaches_nms_context_when_counterparty_history_is_absent() -> None:
    """Migration 037 filters ``counterparty_pattern`` to
    ``actor='counterparty'``, so before N14 is producing real
    counterparty-response events, ``get_counterparty_pattern`` returns None
    for every contract. ``generate_for_flags`` must also fetch
    ``get_reviewer_pattern`` and pass it through, so the NMS context still
    carries our own team's acceptance history instead of degrading all the
    way to "no prior negotiation history" -- see stance.build_nms_context's
    `reviewer_pattern` parameter."""
    from app.db.repositories.nms_repo import CounterpartyPattern

    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id, context={})
    clause = _make_clause(clause_id)
    flag = _make_flag(contract_id, clause_id, rule_key="liability_cap", severity="low")

    preferred = _real_position(kind="preferred", rung=0)
    preferred.zone = "green"
    rule = _n11_rule(rule_id, [preferred])

    resolved = MagicMock()
    resolved.rules = [rule]
    resolved.pinned_version_ids = []
    resolved.context_notices = []

    seen_contexts: list[str] = []

    def _generate(clause_text, flag, preferred_language, nms_context, stance_mode, *rest, **kwargs):
        seen_contexts.append(nms_context)
        return _make_redline_out()

    persisted = SimpleNamespace(id=uuid.uuid4(), rationale={})

    async def _persist(session, contract_id, counterparty_id, clause_type, flag, *a, **kw):
        return persisted, MagicMock()

    reviewer_pattern = CounterpartyPattern(
        counterparty_id=uuid.uuid4(),
        clause_type="limitation_of_liability",
        accept_rate=0.8,
        decided_count=5,
        last_closed_text="Accepted the preferred language.",
    )

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(
            f"{_MODULE}.nms_repo.get_reviewer_pattern",
            new=AsyncMock(return_value=reviewer_pattern),
        ),
        patch(f"{_MODULE}.llm_call.generate_redline", side_effect=_generate),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()),
        patch(f"{_MODULE}.persist.persist_redline", new=_persist),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        await generate_for_flags(_make_session(), contract, [flag], "firm", analysis_run_id=None)

    assert len(seen_contexts) == 1
    assert "Our team accepted 4 of 5 proposed redlines" in seen_contexts[0]
    assert "no prior negotiation history" not in seen_contexts[0]


# ---------------------------------------------------------------------------
# Task 6.1 / D3: counterparty_accepted_rung0 hook wired into the firm-green
# skip path.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_firm_green_flag_with_only_yellow_better_is_skipped() -> None:
    """A consequence of D1: under firm, a green flag whose only "better"
    rung is yellow now has nothing *offerable* (not just nothing at all),
    so it is still skipped via firm_stance_green_skip. D3's hook is wired
    for real as of task 9.4; this test forces it to ``False`` (no
    counterparty acceptance on file) since a bare ``AsyncMock`` session's
    default ``execute()`` return is not a faithful "no row found" stand-in
    for ``nms_repo.counterparty_accepted_rung0``'s real query."""
    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id, context={})
    clause = _make_clause(clause_id)
    flag = _make_flag(contract_id, clause_id, rule_key="liability_cap", severity="low")
    flag = flag.model_copy(update={"zone": "green"})

    preferred = _real_position(kind="preferred", rung=0)
    preferred.zone = "green"
    yellow_fallback = _real_position(kind="fallback", rung=1)
    yellow_fallback.zone = "yellow"
    rule = _n11_rule(rule_id, [preferred, yellow_fallback])

    resolved = MagicMock()
    resolved.rules = [rule]
    resolved.pinned_version_ids = []
    resolved.context_notices = []

    generate_mock = MagicMock(return_value=_make_redline_out())

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", new=generate_mock),
        patch(
            f"{_MODULE}.eligibility.counterparty_accepted_rung0",
            new=AsyncMock(return_value=False),
        ),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "firm", analysis_run_id=None
        )

    generate_mock.assert_not_called()
    assert result.redlines == []
    assert result.skipped == [{"flag_id": str(flag.id), "reason": "no_better_rung"}]


# ---------------------------------------------------------------------------
# Task 6.1 follow-up / D4: `LadderSelection.opening` actually changes what
# gets persisted -- `_generate_render_and_open`'s swap (pure-function level)
# and its wiring through `generate_for_flags` into `persist.persist_redline`.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_light_stance_opens_redline_at_fallback_green_rung_end_to_end() -> None:
    """D4 end-to-end: Light stance, a rule with one offerable green
    fallback rung above rung 0 -- `selection.opening` is that fallback,
    `_generate_render_and_open` swaps the model's rung-0 text for that
    rung's own reconciled alternative text, `render.render` is called with
    that swapped text (never the stale rung-0 text), and
    `persist.persist_redline` is called with `opening_position` naming
    that same fallback (not rung 0, not `None`).

    `out.alternatives` is hand-built here with a `position_id` matching
    `green_fallback.id` rather than going through
    `ladder.reconcile_alternatives` (that reconciliation is
    `llm_call.py`'s own job, and is mocked out entirely by this test's
    `_generate` stand-in for `llm_call.generate_redline`) -- the swap
    logic under test only depends on that one invariant
    (`reconcile_alternatives` always emits an entry whose `position_id`
    matches the offered position, per its own docstring), not on
    `reconcile_alternatives` itself.
    """
    from app.core.llm.schemas.redline import AlternativeProposal

    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id, context={})
    clause = _make_clause(clause_id)
    flag = _make_flag(contract_id, clause_id, rule_key="liability_cap", severity="high")

    preferred = _real_position(kind="preferred", rung=0)
    preferred.zone = "green"
    green_fallback = _real_position(kind="fallback", rung=1)
    green_fallback.zone = "green"
    rule = _n11_rule(rule_id, [preferred, green_fallback])

    resolved = MagicMock()
    resolved.rules = [rule]
    resolved.pinned_version_ids = []
    resolved.context_notices = []

    def _generate(clause_text, flag, preferred_language, nms_context, stance_mode, *rest, **kwargs):
        out = _make_redline_out()
        out.replacement_text = "Rung-0 wording."
        out.alternatives = [
            AlternativeProposal(
                label="Fallback 1",
                text="Fallback wording.",
                position_id=green_fallback.id,
                rung=1,
                zone="green",
            )
        ]
        return out

    persisted = SimpleNamespace(id=uuid.uuid4(), rationale={})
    persist_calls: list[dict] = []

    async def _persist(session, contract_id, counterparty_id, clause_type, flag, *args, **kwargs):
        persist_calls.append({"args": args, **kwargs})
        return persisted, MagicMock()

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", side_effect=_generate),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()) as render_mock,
        patch(f"{_MODULE}.persist.persist_redline", new=_persist),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "light", analysis_run_id=None
        )

    assert result.failed == []
    assert len(persist_calls) == 1
    call = persist_calls[0]

    # render.render must see the SWAPPED text -- the whole reason the
    # swap happens before the render call in `_generate_render_and_open`,
    # not after. Asserting only on the persisted row would still pass if
    # the swap were (wrongly) moved to after the render call.
    render_mock.assert_called_once()
    assert render_mock.call_args.args[1] == "Fallback wording."

    # The redline this call persists already has its text/alternatives
    # swapped by `_generate_render_and_open` -- `args[0]` is `redline_out`.
    persisted_redline_out = call["args"][0]
    assert persisted_redline_out.replacement_text == "Fallback wording."
    alt_position_ids = {a.position_id for a in persisted_redline_out.alternatives}
    assert green_fallback.id not in alt_position_ids
    demoted = next(a for a in persisted_redline_out.alternatives if a.rung == 0)
    assert demoted.text == "Rung-0 wording."
    assert demoted.position_id == preferred.id

    # `opening_position` -- not `preferred_position` -- names the fallback
    # rung this redline actually opened at.
    assert call["opening_position"] is not None
    assert call["opening_position"].id == green_fallback.id
    assert call["preferred_position"].id == preferred.id


@pytest.mark.asyncio
async def test_balanced_stance_opens_at_preferred_end_to_end() -> None:
    """D4 is scoped to Light only: Balanced, given the exact same rule
    (preferred + an offerable green fallback) that opens Light at the
    fallback rung above, must still open at rung 0 -- `opening_position`
    reaches `persist.persist_redline` as `None`, and the model's
    rung-0 text/alternatives are never touched."""
    from app.core.llm.schemas.redline import AlternativeProposal

    contract_id = uuid.uuid4()
    clause_id = uuid.uuid4()
    rule_id = uuid.uuid4()
    contract = _make_contract(contract_id=contract_id, context={})
    clause = _make_clause(clause_id)
    flag = _make_flag(contract_id, clause_id, rule_key="liability_cap", severity="high")

    preferred = _real_position(kind="preferred", rung=0)
    preferred.zone = "green"
    green_fallback = _real_position(kind="fallback", rung=1)
    green_fallback.zone = "green"
    rule = _n11_rule(rule_id, [preferred, green_fallback])

    resolved = MagicMock()
    resolved.rules = [rule]
    resolved.pinned_version_ids = []
    resolved.context_notices = []

    def _generate(clause_text, flag, preferred_language, nms_context, stance_mode, *rest, **kwargs):
        out = _make_redline_out()
        out.replacement_text = "Rung-0 wording."
        out.alternatives = [
            AlternativeProposal(
                label="Fallback 1",
                text="Fallback wording.",
                position_id=green_fallback.id,
                rung=1,
                zone="green",
            )
        ]
        return out

    persisted = SimpleNamespace(id=uuid.uuid4(), rationale={})
    persist_calls: list[dict] = []

    async def _persist(session, contract_id, counterparty_id, clause_type, flag, *args, **kwargs):
        persist_calls.append({"args": args, **kwargs})
        return persisted, MagicMock()

    with (
        patch(f"{_MODULE}.routing.resolve_pinned", new=AsyncMock(return_value=resolved)),
        patch(
            f"{_MODULE}.clause_repo.get_clauses_for_contract",
            new=AsyncMock(return_value=[clause]),
        ),
        patch(f"{_MODULE}.nms_repo.get_counterparty_pattern", new=AsyncMock(return_value=None)),
        patch(f"{_MODULE}.llm_call.generate_redline", side_effect=_generate),
        patch(f"{_MODULE}.render.render", return_value=_make_render_result()) as render_mock,
        patch(f"{_MODULE}.persist.persist_redline", new=_persist),
        _NO_EXISTING_REDLINE,
        _DELETE_PROPOSED_NOOP,
    ):
        result = await generate_for_flags(
            _make_session(), contract, [flag], "balanced", analysis_run_id=None
        )

    assert result.failed == []
    assert len(persist_calls) == 1
    call = persist_calls[0]

    # render.render still sees the model's own rung-0 text, untouched.
    assert render_mock.call_args.args[1] == "Rung-0 wording."

    persisted_redline_out = call["args"][0]
    assert persisted_redline_out.replacement_text == "Rung-0 wording."
    assert [a.position_id for a in persisted_redline_out.alternatives] == [green_fallback.id]

    assert call["opening_position"] is None
    assert call["preferred_position"].id == preferred.id


def test_generate_and_render_swaps_text_to_opening_fallback_rung() -> None:
    """Pure-function level: `opening_position` naming a real (non-zero
    rung) fallback promotes that rung's own already-reconciled alternative
    into `replacement_text`, demotes the model's rung-0 wording into
    `alternatives`, and returns that same position as the 4th
    (`effective_opening`) value."""
    from app.core.llm.schemas.redline import AlternativeProposal
    from app.services.redline.generate import _generate_render_and_open

    clause_text = "Vendor shall indemnify Customer for breach."
    flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=uuid.uuid4(),
        flag_type="high_risk",
        severity="high",
        source="deterministic",
        char_start=None,
        char_end=None,
        detail={"reason": "uncapped liability"},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
    )

    opening = _real_position(kind="fallback", rung=2)
    opening.zone = "green"

    redline_out = _make_redline_out()
    redline_out.replacement_text = "Rung-0 wording."
    redline_out.alternatives = [
        AlternativeProposal(
            label="Fallback 2",
            text="Rung-2 wording.",
            position_id=opening.id,
            rung=2,
            zone="green",
        )
    ]

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=redline_out):
        out, _render_result, _warnings, effective_opening, _alt_sources = _generate_render_and_open(
            clause_text,
            flag,
            None,
            "ctx",
            "light",
            [opening],
            None,
            None,
            None,
            None,
            opening_position=opening,
        )

    assert out.replacement_text == "Rung-2 wording."
    assert effective_opening is opening
    alt_position_ids = {a.position_id for a in out.alternatives}
    assert opening.id not in alt_position_ids
    demoted = next(a for a in out.alternatives if a.rung == 0)
    assert demoted.text == "Rung-0 wording."


def test_generate_and_render_opening_at_rung_zero_is_noop() -> None:
    """`opening_position` with rung 0 (or unset) -- the ordinary
    Balanced/Firm case, and Light with no offerable green fallback -- must
    never trigger the swap: `replacement_text`/`alternatives` are
    untouched and `effective_opening` is `None`."""
    from app.services.redline.generate import _generate_render_and_open

    clause_text = "Vendor shall indemnify Customer for breach."
    flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=uuid.uuid4(),
        flag_type="high_risk",
        severity="high",
        source="deterministic",
        char_start=None,
        char_end=None,
        detail={"reason": "uncapped liability"},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
    )

    preferred = _real_position(kind="preferred", rung=0)
    redline_out = _make_redline_out()
    redline_out.replacement_text = "Rung-0 wording."

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=redline_out):
        out, _render_result, _warnings, effective_opening, _alt_sources = _generate_render_and_open(
            clause_text,
            flag,
            None,
            "ctx",
            "balanced",
            [],
            None,
            None,
            None,
            None,
            opening_position=preferred,
        )

    assert out.replacement_text == "Rung-0 wording."
    assert out.alternatives == []
    assert effective_opening is None


def test_generate_and_render_opening_without_matching_alternative_fails_safe() -> None:
    """Fail-safe: `opening_position` names a real fallback rung, but no
    entry in the model's (already-reconciled) `alternatives` matches its
    `position_id` -- never persist a rung with no real text behind it;
    the redline stays at rung 0 and `effective_opening` is `None`,
    exactly as if `opening_position` had never been passed."""
    from app.services.redline.generate import _generate_render_and_open

    clause_text = "Vendor shall indemnify Customer for breach."
    flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=uuid.uuid4(),
        flag_type="high_risk",
        severity="high",
        source="deterministic",
        char_start=None,
        char_end=None,
        detail={"reason": "uncapped liability"},
        matched_rule_id=None,
        created_at=datetime.now(UTC),
    )

    opening = _real_position(kind="fallback", rung=2)
    opening.zone = "green"

    redline_out = _make_redline_out()
    redline_out.replacement_text = "Rung-0 wording."
    redline_out.alternatives = []  # No entry for `opening` at all.

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=redline_out):
        out, _render_result, _warnings, effective_opening, _alt_sources = _generate_render_and_open(
            clause_text,
            flag,
            None,
            "ctx",
            "light",
            [opening],
            None,
            None,
            None,
            None,
            opening_position=opening,
        )

    assert out.replacement_text == "Rung-0 wording."
    assert effective_opening is None


# ---------------------------------------------------------------------------
# Task 6.4 / N16 (part 2), plan §R8: template transfer and the verbatim path
# ---------------------------------------------------------------------------


def _fallback_position(rung: int, language: str) -> object:
    from app.schemas.playbook import RulePositionResponse

    now = datetime.now(UTC)
    return RulePositionResponse(
        id=uuid.uuid4(),
        rule_id=uuid.uuid4(),
        kind="fallback",
        rung=rung,
        label=f"Fallback {rung}",
        language=language,
        summary=None,
        zone="yellow",
        approver_role_id=None,
        conditions=None,
        give_get=None,
        internal_note=None,
        created_at=now,
        updated_at=now,
    )


def _cap_rule(positions: list) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        rule_key="limitation_of_liability.cap_amount",
        clause_type="limitation_of_liability",
        positions=positions,
        objections=[],
        negotiable=True,
        playbook_version_id=uuid.uuid4(),
        position_summary=None,
        risk_rationale=None,
        parameters=[],
    )


def test_cap_rungs_1_to_3_transfer_onto_vendor_adapted_text() -> None:
    """§R8: a cap rule's rungs 1-3, each eligible for template transfer
    (6.2's `templates.cached_template_substitutions`), have their own
    small numeric substitution applied directly onto the model's single
    rung-0 draft -- which has already adapted the playbook's generic
    "Service Provider" wording to this contract's own "Vendor" -- instead
    of the model ever being asked to draft rungs 1-3 itself."""
    from app.core.llm.schemas.redline import RedlineOut
    from app.services.redline.generate import _generate_render_and_open

    rung0_generic = (
        "The Service Provider's liability shall not exceed Fees paid by "
        "Customer in the 12 months preceding the first event giving rise "
        "to the liability."
    )
    adapted = (
        "The Vendor's liability shall not exceed Fees paid by "
        "Customer in the 12 months preceding the first event giving rise "
        "to the liability."
    )
    rung1 = _fallback_position(1, rung0_generic.replace("12 months", "18 months"))
    rung2 = _fallback_position(2, rung0_generic.replace("12 months", "24 months"))
    rung3 = _fallback_position(3, rung0_generic.replace("12 months", "36 months"))
    rule = _cap_rule([rung1, rung2, rung3])

    contract_id = uuid.uuid4()
    flag = _make_flag(contract_id, uuid.uuid4(), rule_key=rule.rule_key)

    canned = RedlineOut(
        replacement_text=adapted,
        alternatives=[],
        explanation="",
        counterparty_comment="ok",
    )

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=canned) as mock_generate:
        out, _render_result, _warnings, _effective_opening, alt_sources = _generate_render_and_open(
            "Counterparty's original liability clause.",
            flag,
            rung0_generic,
            "ctx",
            "balanced",
            [rung1, rung2, rung3],
            None,
            rule,
            None,
            0,
        )

    # The model was never asked to draft the three template-eligible
    # rungs -- only one call, for the rung-0 draft itself.
    assert mock_generate.call_count == 1
    sent_positions = mock_generate.call_args.args[5]
    assert sent_positions == []

    assert alt_sources == {"1": "template", "2": "template", "3": "template"}
    texts = {a.rung: a.text for a in out.alternatives}
    assert texts[1] == adapted.replace("12 months", "18 months")
    assert texts[2] == adapted.replace("12 months", "24 months")
    assert texts[3] == adapted.replace("12 months", "36 months")


def test_template_transfer_missing_anchor_falls_back_to_llm_for_that_rung() -> None:
    """§R8: when a template-eligible rung's own anchor context doesn't
    literally appear in the model's rung-0 draft (here: the draft
    materially reworded the sentence the rung's hunk expected), template
    transfer is abandoned for that ONE rung and a dedicated per-rung LLM
    call resolves it instead -- the other, successfully-transferred rungs
    are unaffected."""
    from app.core.llm.schemas.redline import AlternativeProposal, RedlineOut
    from app.services.redline.generate import _generate_render_and_open

    rung0_generic = (
        "The Service Provider's liability shall not exceed Fees paid by "
        "Customer in the 12 months preceding the first event giving rise "
        "to the liability."
    )
    # The model's own draft rewords the clause so much that rung 2's own
    # hunk context ("Customer in the 24 months preceding") never appears
    # -- not_found, not ambiguous.
    adapted = "Liability is limited as set out in Exhibit B of this Agreement."
    rung2 = _fallback_position(2, rung0_generic.replace("12 months", "24 months"))
    rule = _cap_rule([rung2])

    contract_id = uuid.uuid4()
    flag = _make_flag(contract_id, uuid.uuid4(), rule_key=rule.rule_key)

    batch_canned = RedlineOut(
        replacement_text=adapted,
        alternatives=[],
        explanation="",
        counterparty_comment="ok",
    )
    per_rung_canned = RedlineOut(
        replacement_text="(unused)",
        alternatives=[AlternativeProposal(label="Fallback 2", text="Rung 2, drafted by the LLM.")],
        explanation="",
        counterparty_comment="ok",
    )

    with patch(
        f"{_MODULE}.llm_call.generate_redline",
        side_effect=[batch_canned, per_rung_canned],
    ) as mock_generate:
        out, _render_result, _warnings, _effective_opening, alt_sources = _generate_render_and_open(
            "Counterparty's original liability clause.",
            flag,
            rung0_generic,
            "ctx",
            "balanced",
            [rung2],
            None,
            rule,
            None,
            0,
        )

    assert mock_generate.call_count == 2
    # The second (fallback) call was scoped to exactly the one failed rung.
    assert mock_generate.call_args_list[1].args[5] == [rung2]

    assert alt_sources == {"2": "llm"}
    [alternative] = out.alternatives
    assert alternative.text == "Rung 2, drafted by the LLM."
    assert alternative.position_id == rung2.id


def test_template_transfer_double_match_is_rejected_and_falls_back_to_llm() -> None:
    """§R8: an anchor that matches twice in the rung-0 draft (ambiguous)
    is rejected outright -- never guessed at -- and falls back to the
    same per-rung LLM call as a missing anchor."""
    from app.core.llm.schemas.redline import AlternativeProposal, RedlineOut
    from app.services.redline.generate import _generate_render_and_open

    rung0_generic = (
        "The initial term of this Agreement is 12 months from the "
        "Effective Date and shall renew automatically thereafter."
    )
    # The model's draft repeats the exact same sentence twice (e.g. once
    # in the body, once in a cross-referenced summary) -- the hunk's
    # anchor now matches two spans.
    adapted = rung0_generic + " " + rung0_generic
    rung1 = _fallback_position(1, rung0_generic.replace("12 months", "18 months"))
    rule = _cap_rule([rung1])
    rule.rule_key = "term.initial_term"

    contract_id = uuid.uuid4()
    flag = _make_flag(contract_id, uuid.uuid4(), rule_key=rule.rule_key)

    batch_canned = RedlineOut(
        replacement_text=adapted,
        alternatives=[],
        explanation="",
        counterparty_comment="ok",
    )
    per_rung_canned = RedlineOut(
        replacement_text="(unused)",
        alternatives=[AlternativeProposal(label="Fallback 1", text="Rung 1, drafted by the LLM.")],
        explanation="",
        counterparty_comment="ok",
    )

    with patch(
        f"{_MODULE}.llm_call.generate_redline",
        side_effect=[batch_canned, per_rung_canned],
    ) as mock_generate:
        out, _render_result, _warnings, _effective_opening, alt_sources = _generate_render_and_open(
            "Counterparty's original term clause.",
            flag,
            rung0_generic,
            "ctx",
            "balanced",
            [rung1],
            None,
            rule,
            None,
            0,
        )

    assert mock_generate.call_count == 2
    assert alt_sources == {"1": "llm"}
    [alternative] = out.alternatives
    assert alternative.text == "Rung 1, drafted by the LLM."


def test_verbatim_requires_a_genuinely_nested_n10_target() -> None:
    """Plan §R8's verbatim path ("N10 replaces a whole sub-clause AND N2
    confirms every defined term") is gated on `target_text is not None`
    -- N10/`targeting.find_target_clause` having actually narrowed
    generation down to a real nested sub-clause, not just any clause.
    Today's seed `Clause` rows have no `parent_id` set anywhere, so
    `target_text` is always `None` on the live pipeline and this whole
    path never fires there -- the fail-safe direction (plan §0 item 10).
    This test exercises the pure-function path directly with a
    synthetic nested target, since no real fixture has one yet."""
    from app.core.llm.schemas.redline import AlternativeProposal, RedlineOut
    from app.services.redline.generate import _generate_render_and_open

    target_text = (
        '"Confidential Information" means non-public information disclosed by either party.'
    )
    prefix = "1. DEFINITIONS. "
    suffix = " 2. OBLIGATIONS. The receiving party shall keep it secret."
    clause_text = prefix + target_text + suffix
    target_char_start = len(prefix)
    target_char_end = target_char_start + len(target_text)

    rung1 = _fallback_position(
        1,
        "The parties agree that Confidential Information shall be used "
        "solely for the purposes of this Agreement.",
    )

    contract_id = uuid.uuid4()
    flag = _make_flag(contract_id, uuid.uuid4())

    canned = RedlineOut(
        replacement_text="The receiving party shall keep it strictly confidential.",
        alternatives=[
            AlternativeProposal(
                label="Fallback 1",
                text="model's own (not necessarily term-preserving) draft",
                position_id=rung1.id,
                rung=1,
                zone="yellow",
            )
        ],
        explanation="",
        counterparty_comment="ok",
    )

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=canned):
        out, _render_result, _warnings, _effective_opening, alt_sources = _generate_render_and_open(
            clause_text,
            flag,
            None,
            "ctx",
            "balanced",
            [rung1],
            None,
            None,
            None,
            0,
            target_text=target_text,
            target_char_start=target_char_start,
            target_char_end=target_char_end,
        )

    assert alt_sources == {"1": "verbatim"}
    [alternative] = out.alternatives
    # Spliced back into the full level-1 text at the target's own span.
    assert alternative.text == prefix + rung1.language + suffix


def test_verbatim_never_fires_when_target_is_the_level1_clause_itself() -> None:
    """Same positions/eligibility as above, but `target_text=None` (the
    common case today, per `targeting.find_target_clause`'s own
    docstring) -- the model's own alternative text is left exactly as
    returned, never overridden."""
    from app.core.llm.schemas.redline import AlternativeProposal, RedlineOut
    from app.services.redline.generate import _generate_render_and_open

    clause_text = (
        '"Confidential Information" means non-public information '
        "disclosed by either party. The receiving party shall keep it secret."
    )
    rung1 = _fallback_position(
        1,
        "The parties agree that Confidential Information shall be used "
        "solely for the purposes of this Agreement.",
    )

    contract_id = uuid.uuid4()
    flag = _make_flag(contract_id, uuid.uuid4())

    canned = RedlineOut(
        replacement_text="The receiving party shall keep it strictly confidential.",
        alternatives=[
            AlternativeProposal(
                label="Fallback 1",
                text="model's own draft, left untouched",
                position_id=rung1.id,
                rung=1,
                zone="yellow",
            )
        ],
        explanation="",
        counterparty_comment="ok",
    )

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=canned):
        out, _render_result, _warnings, _effective_opening, alt_sources = _generate_render_and_open(
            clause_text,
            flag,
            None,
            "ctx",
            "balanced",
            [rung1],
            None,
            None,
            None,
            0,
        )

    assert alt_sources == {}
    [alternative] = out.alternatives
    assert alternative.text == "model's own draft, left untouched"


# ---------------------------------------------------------------------------
# Heading-repair fix (upstream of the DOCX-export heading/numbering bug):
# `_generate_render_and_open`'s new `clause_heading_text` parameter. The
# shared classifier itself is covered on its own in
# `tests/unit/test_heading_repair.py` -- these tests only check the real
# `generate.py` wiring: that a headless model response (primary AND
# alternative) gets its heading restored before `render.render` runs, and
# that the D4 Light-stance opening-rung promotion still ends up with a
# headed `replacement_text`.
# ---------------------------------------------------------------------------

_HEADING_CLAUSE_TEXT = (
    "5. Service Levels\n\nSupplier shall maintain at least 99.9% uptime, measured monthly."
)


def test_headless_primary_replacement_restores_heading() -> None:
    from app.services.redline.generate import _generate_render_and_open

    flag = _make_flag(uuid.uuid4(), uuid.uuid4())
    redline_out = _make_redline_out()
    redline_out.replacement_text = (
        "Supplier shall maintain at least 99.99% uptime, measured monthly."
    )

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=redline_out):
        result_out, _render_result, _warnings, *_ = _generate_render_and_open(
            _HEADING_CLAUSE_TEXT,
            flag,
            None,
            "ctx",
            "balanced",
            [],
            None,
            None,
            None,
            0,
            clause_heading_text="5. Service Levels",
        )

    assert result_out.replacement_text.startswith("5. Service Levels")
    assert "99.99% uptime" in result_out.replacement_text


def test_headless_alternative_restores_heading() -> None:
    from app.core.llm.schemas.redline import AlternativeProposal
    from app.services.redline.generate import _generate_render_and_open

    flag = _make_flag(uuid.uuid4(), uuid.uuid4())
    redline_out = _make_redline_out()
    redline_out.replacement_text = (
        "5. Service Levels\n\nSupplier shall maintain at least 99.99% uptime, measured monthly."
    )
    redline_out.alternatives = [
        AlternativeProposal(
            label="Fallback 1",
            text="Supplier shall maintain at least 99.0% uptime, measured monthly.",
            rung=1,
        )
    ]

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=redline_out):
        result_out, _render_result, _warnings, *_ = _generate_render_and_open(
            _HEADING_CLAUSE_TEXT,
            flag,
            None,
            "ctx",
            "balanced",
            [],
            None,
            None,
            None,
            0,
            clause_heading_text="5. Service Levels",
        )

    assert result_out.alternatives[0].text.startswith("5. Service Levels")


def test_warnings_carry_only_the_active_text_heading_code_not_every_alternative() -> None:
    """A deliberately-rewritten heading on an ALTERNATIVE (not the active
    primary text) must not force `record_decision`'s
    `acknowledge_warnings` gate on accepting the primary -- only the
    active `replacement_text`'s own code is raised here (see
    `generate.py`'s own inline comment for why)."""
    from app.core.llm.schemas.redline import AlternativeProposal
    from app.services.redline.generate import _generate_render_and_open

    flag = _make_flag(uuid.uuid4(), uuid.uuid4())
    redline_out = _make_redline_out()
    redline_out.replacement_text = (
        "5. Service Levels\n\nSupplier shall maintain at least 99.99% uptime, measured monthly."
    )
    redline_out.alternatives = [
        AlternativeProposal(
            label="Fallback 1",
            text="Uptime Commitments\n\nSupplier shall maintain at least 99.0% uptime.",
            rung=1,
        )
    ]

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=redline_out):
        _result_out, _render_result, warnings, *_ = _generate_render_and_open(
            _HEADING_CLAUSE_TEXT,
            flag,
            None,
            "ctx",
            "balanced",
            [],
            None,
            None,
            None,
            0,
            clause_heading_text="5. Service Levels",
        )

    codes = [w.get("code") for w in warnings]
    assert "heading_changed" not in codes


def test_light_stance_opening_promotion_restores_heading_on_promoted_text() -> None:
    """D4's own swap (`_generate_render_and_open`'s opening_position
    branch) promotes a fallback rung's alternative text into
    `replacement_text` -- the final heading-repair pass must still catch
    a headless promoted rung."""
    from app.core.llm.schemas.redline import AlternativeProposal
    from app.services.redline.generate import _generate_render_and_open

    flag = _make_flag(uuid.uuid4(), uuid.uuid4())
    redline_out = _make_redline_out()
    redline_out.replacement_text = (
        "5. Service Levels\n\nSupplier shall maintain at least 99.9% uptime, measured monthly."
    )
    opening_id = uuid.uuid4()
    redline_out.alternatives = [
        AlternativeProposal(
            label="Fallback 1",
            text="Supplier shall maintain at least 99.0% uptime, measured monthly.",
            position_id=opening_id,
            rung=1,
        )
    ]
    opening_position = SimpleNamespace(id=opening_id, rung=1)

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=redline_out):
        result_out, _render_result, _warnings, effective_opening, _alt_sources = (
            _generate_render_and_open(
                _HEADING_CLAUSE_TEXT,
                flag,
                None,
                "ctx",
                "light",
                [],
                None,
                None,
                None,
                0,
                clause_heading_text="5. Service Levels",
                opening_position=opening_position,
            )
        )

    assert effective_opening is opening_position
    assert result_out.replacement_text.startswith("5. Service Levels")
    assert "99.0% uptime" in result_out.replacement_text


# ---------------------------------------------------------------------------
# Sub-clause marker check: `targeting.subclause_markers_missing`'s own
# `generate.py` wiring -- a separate, narrower, read-only warning from the
# heading-repair checks above. Pure-function coverage lives in
# `tests/unit/test_subclause_markers.py`; these tests only check that
# `_generate_and_render` surfaces `subclause_marker_missing` for the
# PRIMARY `replacement_text` and never for an untouched alternative.
# ---------------------------------------------------------------------------

_SUBCLAUSE_CLAUSE_TEXT = (
    "6. Confidentiality.\n\n"
    "Each party shall protect Confidential Information as follows:\n\n"
    "(a) Each party shall use reasonable care.\n\n"
    "(b) Each party shall not disclose Confidential Information to third "
    "parties."
)


def test_primary_replacement_missing_subclause_marker_warns() -> None:
    from app.services.redline.generate import _generate_render_and_open

    flag = _make_flag(uuid.uuid4(), uuid.uuid4())
    redline_out = _make_redline_out()
    redline_out.replacement_text = (
        "6. Confidentiality.\n\n"
        "Each party shall protect Confidential Information as follows:\n\n"
        "(a) Each party shall use reasonable care."
    )

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=redline_out):
        _result_out, _render_result, warnings, *_ = _generate_render_and_open(
            _SUBCLAUSE_CLAUSE_TEXT,
            flag,
            None,
            "ctx",
            "balanced",
            [],
            None,
            None,
            None,
            0,
            clause_heading_text="6. Confidentiality.",
        )

    codes = [w.get("code") for w in warnings]
    assert "subclause_marker_missing" in codes


def test_primary_replacement_keeping_all_markers_does_not_warn() -> None:
    from app.services.redline.generate import _generate_render_and_open

    flag = _make_flag(uuid.uuid4(), uuid.uuid4())
    redline_out = _make_redline_out()
    redline_out.replacement_text = (
        "6. Confidentiality.\n\n"
        "Each party shall protect Confidential Information as follows:\n\n"
        "(a) Each party shall use best efforts.\n\n"
        "(b) Each party shall not disclose Confidential Information to any "
        "third party."
    )

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=redline_out):
        _result_out, _render_result, warnings, *_ = _generate_render_and_open(
            _SUBCLAUSE_CLAUSE_TEXT,
            flag,
            None,
            "ctx",
            "balanced",
            [],
            None,
            None,
            None,
            0,
            clause_heading_text="6. Confidentiality.",
        )

    codes = [w.get("code") for w in warnings]
    assert "subclause_marker_missing" not in codes


def test_alternative_missing_marker_is_silent_at_generation() -> None:
    """A dropped marker on an ALTERNATIVE (not the active primary text)
    must not surface a warning at generation time -- mirrors the heading
    checks' own `test_warnings_carry_only_the_active_text_heading_code_
    not_every_alternative` reasoning: that rung isn't the active
    proposal yet, and `operations._apply_rung_change` checks it again,
    correctly, the moment a toggle actually activates it."""
    from app.core.llm.schemas.redline import AlternativeProposal
    from app.services.redline.generate import _generate_render_and_open

    flag = _make_flag(uuid.uuid4(), uuid.uuid4())
    redline_out = _make_redline_out()
    redline_out.replacement_text = _SUBCLAUSE_CLAUSE_TEXT
    redline_out.alternatives = [
        AlternativeProposal(
            label="Fallback 1",
            text=(
                "6. Confidentiality.\n\n"
                "Each party shall protect Confidential Information as follows:\n\n"
                "(a) Each party shall use reasonable care."
            ),
            rung=1,
        )
    ]

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=redline_out):
        _result_out, _render_result, warnings, *_ = _generate_render_and_open(
            _SUBCLAUSE_CLAUSE_TEXT,
            flag,
            None,
            "ctx",
            "balanced",
            [],
            None,
            None,
            None,
            0,
            clause_heading_text="6. Confidentiality.",
        )

    codes = [w.get("code") for w in warnings]
    assert "subclause_marker_missing" not in codes


def test_nested_target_replacement_preserving_trailing_separator_does_not_warn() -> None:
    """A nested-target generation (`target_text`/`target_char_*` set --
    `targeting.find_target_clause` narrowed this flag down to a real
    child clause) whose replacement keeps the trailing separator
    `target_char_end` itself spans (sections.py's own child-span
    convention: a child's `char_end` runs up to its next sibling's own
    `char_start`, so the span includes the blank-line separator between
    them) splices back in cleanly -- the next sibling marker still
    starts its own line/paragraph, so no warning fires."""
    from app.core.llm.schemas.redline import RedlineOut
    from app.services.redline.generate import _generate_render_and_open

    heading = "6. Confidentiality."
    body = "(a) A.\n\n(b) B."
    clause_text = f"{heading}\n\n{body}"
    a_start = clause_text.index("(a)")
    b_start = clause_text.index("(b)")
    target_text = clause_text[a_start:b_start]  # "(a) A.\n\n" -- includes the separator

    flag = _make_flag(uuid.uuid4(), uuid.uuid4())
    canned = RedlineOut(
        replacement_text="(a) Rewritten A.\n\n",  # keeps the trailing separator
        alternatives=[],
        explanation="",
        counterparty_comment="ok",
    )

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=canned):
        result_out, _render_result, warnings, *_ = _generate_render_and_open(
            clause_text,
            flag,
            None,
            "ctx",
            "balanced",
            [],
            None,
            None,
            None,
            0,
            clause_heading_text=heading,
            target_text=target_text,
            target_char_start=a_start,
            target_char_end=b_start,
        )

    assert result_out.replacement_text == f"{heading}\n\n(a) Rewritten A.\n\n(b) B."
    codes = [w.get("code") for w in warnings]
    assert "subclause_marker_missing" not in codes


def test_nested_target_replacement_omitting_trailing_separator_is_restored() -> None:
    """Same nested-target shape as the test above, but the model's own
    replacement for the target OMITS the trailing separator its own span
    included. `targeting.splice_replacement` now always reattaches the
    target span's own original trailing whitespace (stripping the
    replacement's own trailing whitespace first, so there is never a
    double separator) -- so this no longer glues the result onto the
    next sibling's own marker (the bug this fix corrects), "(b)" still starts its own
    paragraph, and no `subclause_marker_missing` warning fires. Also
    covers an alternative with the same missing-separator shape, since
    alternatives are spliced through the exact same function."""
    from app.core.llm.schemas.redline import AlternativeProposal, RedlineOut
    from app.services.redline.generate import _generate_render_and_open

    heading = "6. Confidentiality."
    body = "(a) A.\n\n(b) B."
    clause_text = f"{heading}\n\n{body}"
    a_start = clause_text.index("(a)")
    b_start = clause_text.index("(b)")
    target_text = clause_text[a_start:b_start]

    flag = _make_flag(uuid.uuid4(), uuid.uuid4())
    canned = RedlineOut(
        replacement_text="(a) Rewritten A.",  # drops the trailing separator
        alternatives=[
            AlternativeProposal(
                label="Alt 1",
                rung=1,
                position_id=None,
                text="(a) Alt A.",  # also drops the trailing separator
            )
        ],
        explanation="",
        counterparty_comment="ok",
    )

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=canned):
        result_out, _render_result, warnings, *_ = _generate_render_and_open(
            clause_text,
            flag,
            None,
            "ctx",
            "balanced",
            [],
            None,
            None,
            None,
            0,
            clause_heading_text=heading,
            target_text=target_text,
            target_char_start=a_start,
            target_char_end=b_start,
        )

    assert result_out.replacement_text == f"{heading}\n\n(a) Rewritten A.\n\n(b) B."
    assert result_out.alternatives[0].text == f"{heading}\n\n(a) Alt A.\n\n(b) B."
    codes = [w.get("code") for w in warnings]
    assert "subclause_marker_missing" not in codes


def test_nested_target_replacement_dropping_own_marker_still_warns() -> None:
    """The separator-reattachment fix only restores whitespace -- it can
    never repair content a model reply genuinely dropped. When the
    model's own replacement for the target clause drops ITS OWN marker
    entirely (not merely the trailing separator), `subclause_markers_
    missing` must still fire: this is the "marker genuinely deleted" case
    the fix must not silence."""
    from app.core.llm.schemas.redline import RedlineOut
    from app.services.redline.generate import _generate_render_and_open

    heading = "6. Confidentiality."
    body = "(a) A.\n\n(b) B."
    clause_text = f"{heading}\n\n{body}"
    a_start = clause_text.index("(a)")
    b_start = clause_text.index("(b)")
    target_text = clause_text[a_start:b_start]

    flag = _make_flag(uuid.uuid4(), uuid.uuid4())
    canned = RedlineOut(
        replacement_text="Rewritten A, no marker at all.",  # drops "(a)" itself
        alternatives=[],
        explanation="",
        counterparty_comment="ok",
    )

    with patch(f"{_MODULE}.llm_call.generate_redline", return_value=canned):
        result_out, _render_result, warnings, *_ = _generate_render_and_open(
            clause_text,
            flag,
            None,
            "ctx",
            "balanced",
            [],
            None,
            None,
            None,
            0,
            clause_heading_text=heading,
            target_text=target_text,
            target_char_start=a_start,
            target_char_end=b_start,
        )

    assert result_out.replacement_text == f"{heading}\n\nRewritten A, no marker at all.\n\n(b) B."
    codes = [w.get("code") for w in warnings]
    assert "subclause_marker_missing" in codes
