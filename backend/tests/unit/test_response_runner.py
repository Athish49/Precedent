"""Tests for ``app.services.redline.response_runner`` (task 9.3; N14 part 2).

Follows the module-level-monkeypatch pattern used throughout
``test_operations.py`` (e.g. ``ops_module.exception_repo.create_exception``)
rather than threading a fully-wired fake ``AsyncSession`` through every
query shape ``response_runner`` issues: each small DB helper
(``_get_accepted_redlines``, ``_clause_row``, ``_build_key_map``,
``_event_exists``, ...) is monkeypatched directly, and the plain
``AsyncSession`` passed in is never actually touched by the code under
test once every helper it calls is replaced.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.redline import response_runner as rr


def _redline(
    *,
    redline_id: uuid.UUID | None = None,
    clause_key: uuid.UUID | None = None,
    contract_version_id: uuid.UUID | None = None,
    status: str = "accepted",
    replacement_text: str = "Tenant shall pay rent within 15 days.",
    position: str = "preferred",
    stance_mode: str = "balanced",
    position_id: uuid.UUID | None = None,
    flag_id: uuid.UUID | None = None,
    contract_id: uuid.UUID | None = None,
    rationale: dict | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=redline_id or uuid.uuid4(),
        clause_key=clause_key or uuid.uuid4(),
        contract_version_id=contract_version_id or uuid.uuid4(),
        status=status,
        replacement_text=replacement_text,
        position=position,
        stance_mode=stance_mode,
        position_id=position_id,
        flag_id=flag_id,
        contract_id=contract_id or uuid.uuid4(),
        rationale=rationale if rationale is not None else {},
    )


def _patch_common(
    monkeypatch: pytest.MonkeyPatch,
    *,
    redlines: list[SimpleNamespace],
    original_text: str,
    next_text: str,
    key_map: dict[str, str] | None = None,
    event_exists: bool = False,
    counterparty_id: uuid.UUID | None = None,
    rule_key: str | None = None,
    playbook_version_id: uuid.UUID | None = None,
    suspended_exception: SimpleNamespace | None = None,
) -> dict[str, AsyncMock]:
    created_events: list = []

    get_redlines = AsyncMock(return_value=redlines)
    build_key_map = AsyncMock(return_value=key_map or {})
    event_exists_mock = AsyncMock(return_value=event_exists)
    contract_counterparty = AsyncMock(return_value=counterparty_id)
    resolve_rule = AsyncMock(return_value=(rule_key, playbook_version_id))
    suspended_lookup = AsyncMock(return_value=suspended_exception)
    close_suspended = AsyncMock()

    async def _clause_row(session, version_id, clause_key):
        # Parent version holds `original_text`; any other version id (the
        # "new" version in these tests) holds `next_text`. Keyed only by
        # which call this is, since tests use distinct version ids.
        if version_id == _clause_row.parent_version_id:
            return SimpleNamespace(text=original_text, clause_type="payment_terms")
        if next_text is None:
            return None
        return SimpleNamespace(text=next_text, clause_type="payment_terms")

    monkeypatch.setattr(rr, "_get_accepted_redlines", get_redlines)
    monkeypatch.setattr(rr, "_build_key_map", build_key_map)
    monkeypatch.setattr(rr, "_event_exists", event_exists_mock)
    monkeypatch.setattr(rr, "_contract_counterparty_id", contract_counterparty)
    monkeypatch.setattr(rr, "_resolve_rule_key_and_playbook_version", resolve_rule)
    monkeypatch.setattr(rr, "_suspended_exception_for_redline", suspended_lookup)
    monkeypatch.setattr(rr, "_close_suspended_exception", close_suspended)
    monkeypatch.setattr(rr, "_clause_row", _clause_row)

    create_event = AsyncMock(side_effect=lambda _s, e: (created_events.append(e), e)[1])
    monkeypatch.setattr(rr.nms_repo, "create_decision_event", create_event)

    return {
        "get_redlines": get_redlines,
        "build_key_map": build_key_map,
        "event_exists": event_exists_mock,
        "contract_counterparty": contract_counterparty,
        "resolve_rule": resolve_rule,
        "suspended_lookup": suspended_lookup,
        "close_suspended": close_suspended,
        "create_event": create_event,
        "created_events": created_events,
        "_clause_row": _clause_row,
    }


# ---------------------------------------------------------------------------
# Rejected redlines excluded
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rejected_redlines_never_fetched(monkeypatch: pytest.MonkeyPatch) -> None:
    """`_get_accepted_redlines` is the only source of redlines fed into
    classification -- it is queried with status='accepted' baked in (see
    its own implementation), so a rejected redline is excluded before this
    module ever sees it, not filtered out afterwards."""
    patches = _patch_common(monkeypatch, redlines=[], original_text="x", next_text="x")
    contract_id = uuid.uuid4()
    parent_version_id = uuid.uuid4()
    new_version_id = uuid.uuid4()

    created = await rr.detect_and_store_responses(
        AsyncMock(),
        contract_id=contract_id,
        parent_version_id=parent_version_id,
        new_version_id=new_version_id,
    )

    assert created == 0
    patches["create_event"].assert_not_called()
    patches["get_redlines"].assert_awaited_once()


# ---------------------------------------------------------------------------
# Basic classify -> store wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_accepted_redline_creates_counterparty_event(monkeypatch: pytest.MonkeyPatch) -> None:
    parent_version_id = uuid.uuid4()
    new_version_id = uuid.uuid4()
    redline = _redline(contract_version_id=parent_version_id)

    original = "Tenant shall pay rent within 30 days."
    our_final = "Tenant shall pay rent within 15 days."
    next_text = our_final  # counterparty took our text verbatim
    redline.replacement_text = our_final

    patches = _patch_common(
        monkeypatch, redlines=[redline], original_text=original, next_text=next_text
    )
    patches["_clause_row"].parent_version_id = parent_version_id

    created = await rr.detect_and_store_responses(
        AsyncMock(),
        contract_id=redline.contract_id,
        parent_version_id=parent_version_id,
        new_version_id=new_version_id,
    )

    assert created == 1
    assert len(patches["created_events"]) == 1
    event = patches["created_events"][0]
    assert event.actor == "counterparty"
    assert event.outcome == "accepted"
    assert event.response_detail["kind"] == "accepted"
    assert event.redline_id == redline.id
    assert event.response_version_id == new_version_id


@pytest.mark.asyncio
async def test_ignored_kind_maps_to_rejected_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    parent_version_id = uuid.uuid4()
    new_version_id = uuid.uuid4()
    original = "Tenant shall pay rent within 30 days."
    redline = _redline(
        contract_version_id=parent_version_id,
        replacement_text="Tenant shall pay rent within 15 days.",
    )

    patches = _patch_common(
        monkeypatch, redlines=[redline], original_text=original, next_text=original
    )
    patches["_clause_row"].parent_version_id = parent_version_id

    await rr.detect_and_store_responses(
        AsyncMock(),
        contract_id=redline.contract_id,
        parent_version_id=parent_version_id,
        new_version_id=new_version_id,
    )

    event = patches["created_events"][0]
    assert event.response_detail["kind"] == "ignored"
    assert event.outcome == "rejected"


@pytest.mark.asyncio
async def test_countered_kind_maps_to_countered_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    parent_version_id = uuid.uuid4()
    new_version_id = uuid.uuid4()
    original = "Tenant shall pay rent within 30 days."
    redline = _redline(
        contract_version_id=parent_version_id,
        replacement_text="Tenant shall pay rent within 15 days.",
    )
    # Counterparty proposes something unrelated to both original and our_final.
    next_text = (
        "Tenant shall pay rent within 45 days and provide a security deposit "
        "equal to two months rent."
    )

    patches = _patch_common(
        monkeypatch, redlines=[redline], original_text=original, next_text=next_text
    )
    patches["_clause_row"].parent_version_id = parent_version_id

    await rr.detect_and_store_responses(
        AsyncMock(),
        contract_id=redline.contract_id,
        parent_version_id=parent_version_id,
        new_version_id=new_version_id,
    )

    event = patches["created_events"][0]
    assert event.outcome == "countered"


# ---------------------------------------------------------------------------
# D3 gap fix: our_text_edited marker on a counterparty acceptance of an
# edited redline (advisor-reviewed investigation).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_accepted_edited_redline_marks_our_text_edited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A redline whose rationale carries edit_history (set once per
    "modified" decision by operations.record_decision) must have its
    counterparty-acceptance event marked our_text_edited=True -- otherwise
    nms_repo.counterparty_accepted_rung0 cannot tell a clean acceptance of
    our rung-0 proposal apart from a clean acceptance of a reviewer-edited
    rewrite sent at the same rung."""
    parent_version_id = uuid.uuid4()
    new_version_id = uuid.uuid4()
    our_final = "Tenant shall pay rent within 10 days, edited by the reviewer."
    redline = _redline(
        contract_version_id=parent_version_id,
        replacement_text=our_final,
        rationale={
            "edit_history": [{"text": "Tenant shall pay rent within 15 days."}],
            "original_proposal_text": "Tenant shall pay rent within 15 days.",
        },
    )

    patches = _patch_common(
        monkeypatch,
        redlines=[redline],
        original_text="Tenant shall pay rent within 30 days.",
        next_text=our_final,  # counterparty took the edited text verbatim
    )
    patches["_clause_row"].parent_version_id = parent_version_id

    await rr.detect_and_store_responses(
        AsyncMock(),
        contract_id=redline.contract_id,
        parent_version_id=parent_version_id,
        new_version_id=new_version_id,
    )

    event = patches["created_events"][0]
    assert event.outcome == "accepted"
    assert event.response_detail["our_text_edited"] is True


@pytest.mark.asyncio
async def test_accepted_unedited_redline_omits_our_text_edited_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plain (never-edited) acceptance must never carry the
    our_text_edited key at all -- not even as False -- so existing
    exact-match assertions on response_detail (e.g. {**detail, "kind":
    kind}) keep holding for the common case."""
    parent_version_id = uuid.uuid4()
    new_version_id = uuid.uuid4()
    our_final = "Tenant shall pay rent within 15 days."
    redline = _redline(contract_version_id=parent_version_id, replacement_text=our_final)

    patches = _patch_common(
        monkeypatch,
        redlines=[redline],
        original_text="Tenant shall pay rent within 30 days.",
        next_text=our_final,
    )
    patches["_clause_row"].parent_version_id = parent_version_id

    await rr.detect_and_store_responses(
        AsyncMock(),
        contract_id=redline.contract_id,
        parent_version_id=parent_version_id,
        new_version_id=new_version_id,
    )

    event = patches["created_events"][0]
    assert event.outcome == "accepted"
    assert "our_text_edited" not in event.response_detail


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_idempotent_rerun_creates_no_duplicate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Running the hook twice must produce one event, not two: the second
    run's `_event_exists` check (backed for real by migration 036's partial
    unique index) must short-circuit before classify/insert."""
    parent_version_id = uuid.uuid4()
    new_version_id = uuid.uuid4()
    redline = _redline(contract_version_id=parent_version_id)

    patches = _patch_common(
        monkeypatch,
        redlines=[redline],
        original_text="A",
        next_text="A",
        event_exists=True,  # simulates the second run
    )
    patches["_clause_row"].parent_version_id = parent_version_id

    created = await rr.detect_and_store_responses(
        AsyncMock(),
        contract_id=redline.contract_id,
        parent_version_id=parent_version_id,
        new_version_id=new_version_id,
    )

    assert created == 0
    patches["create_event"].assert_not_called()


@pytest.mark.asyncio
async def test_clause_key_none_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A redline with no clause_key has no stable identity to resolve the
    new version's clause by -- skipped, never guessed at."""
    parent_version_id = uuid.uuid4()
    new_version_id = uuid.uuid4()
    redline = _redline(contract_version_id=parent_version_id)
    redline.clause_key = None

    patches = _patch_common(monkeypatch, redlines=[redline], original_text="A", next_text="A")

    created = await rr.detect_and_store_responses(
        AsyncMock(),
        contract_id=redline.contract_id,
        parent_version_id=parent_version_id,
        new_version_id=new_version_id,
    )
    assert created == 0
    patches["create_event"].assert_not_called()


# ---------------------------------------------------------------------------
# Closing suspended requests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_accepted_with_suspended_exception_calls_withdraw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent_version_id = uuid.uuid4()
    new_version_id = uuid.uuid4()
    final_text = "Tenant shall pay rent within 15 days."
    redline = _redline(contract_version_id=parent_version_id, replacement_text=final_text)
    suspended = SimpleNamespace(id=uuid.uuid4(), suspended_at="2026-01-01", status="requested")

    patches = _patch_common(
        monkeypatch,
        redlines=[redline],
        original_text="Tenant shall pay rent within 30 days.",
        next_text=final_text,
        suspended_exception=suspended,
    )
    patches["_clause_row"].parent_version_id = parent_version_id

    await rr.detect_and_store_responses(
        AsyncMock(),
        contract_id=redline.contract_id,
        parent_version_id=parent_version_id,
        new_version_id=new_version_id,
    )

    patches["close_suspended"].assert_awaited_once()
    args = patches["close_suspended"].call_args.args
    assert args[1] is suspended


@pytest.mark.asyncio
async def test_non_accepted_kind_never_checks_suspension(monkeypatch: pytest.MonkeyPatch) -> None:
    parent_version_id = uuid.uuid4()
    new_version_id = uuid.uuid4()
    original = "Tenant shall pay rent within 30 days."
    redline = _redline(
        contract_version_id=parent_version_id,
        replacement_text="Tenant shall pay rent within 15 days.",
    )

    # ignored: next_text == original
    patches = _patch_common(
        monkeypatch, redlines=[redline], original_text=original, next_text=original
    )
    patches["_clause_row"].parent_version_id = parent_version_id

    await rr.detect_and_store_responses(
        AsyncMock(),
        contract_id=redline.contract_id,
        parent_version_id=parent_version_id,
        new_version_id=new_version_id,
    )

    patches["suspended_lookup"].assert_not_called()
    patches["close_suspended"].assert_not_called()


@pytest.mark.asyncio
async def test_close_suspended_exception_sets_decision_note_and_withdraws(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_close_suspended_exception` sets `decision_note` (the close reason —
    `workflow.withdraw_exception` has no `reason` kwarg to pass it through)
    before calling `workflow.withdraw_exception`."""
    session = AsyncMock()
    exception = SimpleNamespace(id=uuid.uuid4(), status="requested", decision_note=None)

    withdraw_mock = AsyncMock()
    monkeypatch.setattr(rr.workflow, "withdraw_exception", withdraw_mock)

    await rr._close_suspended_exception(session, exception)

    assert exception.decision_note == rr._WITHDRAW_REASON
    withdraw_mock.assert_awaited_once()
    call = withdraw_mock.call_args
    assert call.args[1] == exception.id
    assert call.kwargs["decided_by"] == rr._DECIDED_BY_SYSTEM


@pytest.mark.asyncio
async def test_close_suspended_exception_swallows_invalid_transition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A suspended row in a status `withdraw_exception` refuses (e.g.
    `approved`) must not blow up the ingest hook -- fail-safe: leave it
    suspended."""
    from app.api.errors import AppError

    session = AsyncMock()
    exception = SimpleNamespace(id=uuid.uuid4(), status="approved", decision_note=None)

    async def _raise(*args, **kwargs):
        raise AppError(409, "invalid_transition", "nope")

    monkeypatch.setattr(rr.workflow, "withdraw_exception", AsyncMock(side_effect=_raise))

    await rr._close_suspended_exception(session, exception)  # must not raise


@pytest.mark.asyncio
async def test_close_suspended_exception_reraises_other_app_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.errors import AppError

    session = AsyncMock()
    exception = SimpleNamespace(id=uuid.uuid4(), status="requested", decision_note=None)

    async def _raise(*args, **kwargs):
        raise AppError(404, "not_found", "nope")

    monkeypatch.setattr(rr.workflow, "withdraw_exception", AsyncMock(side_effect=_raise))

    with pytest.raises(AppError):
        await rr._close_suspended_exception(session, exception)


# ---------------------------------------------------------------------------
# run_post_ingest_hook
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hook_is_noop_without_parent_version(monkeypatch: pytest.MonkeyPatch) -> None:
    detect_mock = AsyncMock()
    monkeypatch.setattr(rr, "detect_and_store_responses", detect_mock)

    session_factory = AsyncMock()
    await rr.run_post_ingest_hook(
        session_factory,
        contract_id=uuid.uuid4(),
        new_version_id=uuid.uuid4(),
        parent_version_id=None,
    )
    detect_mock.assert_not_called()
    session_factory.assert_not_called()


@pytest.mark.asyncio
async def test_hook_calls_detect_and_commits(monkeypatch: pytest.MonkeyPatch) -> None:
    detect_mock = AsyncMock(return_value=1)
    monkeypatch.setattr(rr, "detect_and_store_responses", detect_mock)

    session = AsyncMock()

    class _Ctx:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *exc):
            return False

    session_factory = lambda: _Ctx()  # noqa: E731

    contract_id = uuid.uuid4()
    new_version_id = uuid.uuid4()
    parent_version_id = uuid.uuid4()

    await rr.run_post_ingest_hook(
        session_factory,
        contract_id=contract_id,
        new_version_id=new_version_id,
        parent_version_id=parent_version_id,
    )

    detect_mock.assert_awaited_once_with(
        session,
        contract_id=contract_id,
        parent_version_id=parent_version_id,
        new_version_id=new_version_id,
    )
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_hook_swallows_exceptions(monkeypatch: pytest.MonkeyPatch) -> None:
    """An error in detection must never propagate out of the hook -- the
    ingest it's attached to has already succeeded."""

    async def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(rr, "detect_and_store_responses", _boom)

    session = AsyncMock()

    class _Ctx:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *exc):
            return False

    session_factory = lambda: _Ctx()  # noqa: E731

    await rr.run_post_ingest_hook(
        session_factory,
        contract_id=uuid.uuid4(),
        new_version_id=uuid.uuid4(),
        parent_version_id=uuid.uuid4(),
    )  # must not raise


# ---------------------------------------------------------------------------
# exception_dedup.dedup_key_for_redline: the one shared dedup-key formula,
# used identically by response_runner._suspended_exception_for_redline and
# operations._suspend_exception_for_acceptance.
# ---------------------------------------------------------------------------


def test_dedup_key_for_redline_prefers_flag_rule_key_over_fallback() -> None:
    from app.db.models.analysis import Flag
    from app.services.approvals import resolver
    from app.services.redline.exception_dedup import dedup_key_for_redline

    redline = _redline(flag_id=uuid.uuid4())
    flag = Flag(id=redline.flag_id, rule_key="clause.flag_rule", red_line_id=uuid.uuid4())

    key = dedup_key_for_redline(redline, flag, "clause.fallback_rule")

    expected = resolver.dedup_key(
        # exception_id only ever reaches the key's head when rule_key,
        # red_line_id AND flag_id are all None -- not the case here, so a
        # fresh random id below still produces the same key.
        exception_id=uuid.uuid4(),
        rule_key="clause.flag_rule",
        red_line_id=flag.red_line_id,
        flag_id=redline.flag_id,
        clause_key=redline.clause_key,
    )
    assert key == expected


def test_dedup_key_for_redline_rule_key_absent_falls_back_to_red_line_id() -> None:
    """No rule_key anywhere (flag nor fallback), but the flag has a
    red_line_id -- the key's head must be the ``rl:`` branch, not ``exc:``."""
    from app.db.models.analysis import Flag
    from app.services.approvals import resolver
    from app.services.redline.exception_dedup import dedup_key_for_redline

    redline = _redline(flag_id=uuid.uuid4())
    flag = Flag(id=redline.flag_id, rule_key=None, red_line_id=uuid.uuid4())

    key = dedup_key_for_redline(redline, flag, None)

    expected = resolver.dedup_key(
        exception_id=uuid.uuid4(),
        rule_key=None,
        red_line_id=flag.red_line_id,
        flag_id=redline.flag_id,
        clause_key=redline.clause_key,
    )
    assert key == expected
    assert key.startswith(f"rl:{flag.red_line_id}")


def test_dedup_key_for_redline_falls_back_when_flag_has_no_rule_key() -> None:
    from app.db.models.analysis import Flag
    from app.services.approvals import resolver
    from app.services.redline.exception_dedup import dedup_key_for_redline

    redline = _redline(flag_id=uuid.uuid4())
    flag = Flag(id=redline.flag_id, rule_key=None, red_line_id=None)

    key = dedup_key_for_redline(redline, flag, "clause.fallback_rule")

    expected = resolver.dedup_key(
        exception_id=uuid.uuid4(),
        rule_key="clause.fallback_rule",
        red_line_id=None,
        flag_id=redline.flag_id,
        clause_key=redline.clause_key,
    )
    assert key == expected


def test_dedup_key_for_redline_no_flag_uses_fallback_only() -> None:
    from app.services.approvals import resolver
    from app.services.redline.exception_dedup import dedup_key_for_redline

    redline = _redline(flag_id=None)

    key = dedup_key_for_redline(redline, None, "clause.fallback_rule")

    expected = resolver.dedup_key(
        exception_id=uuid.uuid4(),
        rule_key="clause.fallback_rule",
        red_line_id=None,
        flag_id=None,
        clause_key=redline.clause_key,
    )
    assert key == expected
