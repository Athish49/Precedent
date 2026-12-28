"""Tests for the §R3 exception approval state machine (task 8.3).

All DB access is mocked -- ``exception_repo.get_exception_for_update`` and
``authority_repo.get_approver_role*`` are patched with ``AsyncMock``, and
``resolver.resolve_for_flag`` is patched directly so these tests exercise
the workflow's own state-machine/role-rule logic, not the resolver's
internal chain (already covered by ``test_approval_resolver.py``).
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from app.api.errors import AppError
from app.db.models.analysis import Flag
from app.db.models.authority import ApproverRole
from app.db.models.exception import PlaybookException
from app.services.approvals import workflow
from app.services.approvals.resolver import Approver

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _role(key: str, function: str, level: int, sla: int = 24) -> ApproverRole:
    return ApproverRole(
        id=uuid.uuid4(),
        key=key,
        name=key,
        function=function,
        level=level,
        default_sla_hours=sla,
    )


GC = _role("general_counsel", "legal", 4)
COMMERCIAL_COUNSEL = _role("commercial_counsel", "legal", 2)
CFO = _role("cfo", "finance", 4)
PRIVACY_LEAD = _role("privacy_lead", "privacy", 2)
PRIVACY_DIRECTOR = _role("privacy_director", "privacy", 3)

_ROLES = {r.key: r for r in (GC, COMMERCIAL_COUNSEL, CFO, PRIVACY_LEAD, PRIVACY_DIRECTOR)}


def _flag(flag_id: uuid.UUID, **kwargs) -> Flag:
    defaults = {
        "id": flag_id,
        "contract_id": uuid.uuid4(),
        "clause_id": None,
        "flag_type": "deviation",
        "severity": "medium",
        "source": "llm",
        "char_start": None,
        "char_end": None,
        "detail": {},
        "matched_rule_id": None,
        "rule_key": "rule.x",
        "position_id": None,
        "red_line_id": None,
        "zone": "yellow",
        "parameter_values": None,
        "analysis_run_id": uuid.uuid4(),
        "contract_version_id": None,
        "clause_key": None,
        "playbook_version_id": None,
        "clause_type": None,
        "approver_role_id": None,
        "needs_review": False,
        "non_negotiable": False,
        "needs_judgment": False,
    }
    defaults.update(kwargs)
    return Flag(**defaults)


def _row(**kwargs) -> PlaybookException:
    defaults = {
        "id": uuid.uuid4(),
        "contract_id": uuid.uuid4(),
        "review_run_id": None,
        "rule_id": None,
        "rule_key": "rule.x",
        "position_id": None,
        "flag_id": None,
        "clause_key": None,
        "rung": None,
        "dedup_key": "rule.x|contract",
        "zone": "yellow",
        "agreed_text": None,
        "parameter_values": {},
        "approver_role_id": None,
        "approved_by": None,
        "approved_at": None,
        "decided_by": None,
        "decided_at": None,
        "decided_role_key": None,
        "decision_note": None,
        "floor_role_key": None,
        "suspended_at": None,
        "suspended_reason": None,
        "requested_by": None,
        "sla_due_at": None,
        "required_info": [],
        "rationale": "deviation requires approval",
        "give_get_obtained": None,
        "expires_at": None,
        "status": "requested",
    }
    defaults.update(kwargs)
    return PlaybookException(**defaults)


def _session(
    row: PlaybookException | None, flags: dict[uuid.UUID, Flag] | None = None
) -> AsyncMock:
    session = AsyncMock()
    session.execute = AsyncMock()
    flags = flags or {}

    async def _get(model, pk):
        if model is Flag:
            return flags.get(pk)
        return None

    session.get = AsyncMock(side_effect=_get)
    return session


def _patch_repo(monkeypatch: pytest.MonkeyPatch, row: PlaybookException | None) -> None:
    monkeypatch.setattr(
        workflow.exception_repo, "get_exception_for_update", AsyncMock(return_value=row)
    )


def _patch_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _by_key(session, key):
        return _ROLES.get(key)

    async def _by_id(session, role_id):
        for role in _ROLES.values():
            if role.id == role_id:
                return role
        return None

    monkeypatch.setattr(workflow.authority_repo, "get_approver_role_by_key", _by_key)
    monkeypatch.setattr(workflow.authority_repo, "get_approver_role", _by_id)


def _patch_floor(monkeypatch: pytest.MonkeyPatch, approver: Approver) -> None:
    """Short-circuit the resolver chain with a canned :class:`Approver`."""
    monkeypatch.setattr(workflow.resolver, "resolve_for_flag", AsyncMock(return_value=approver))


@pytest.fixture(autouse=True)
def _roles_patched(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_roles(monkeypatch)


# ---------------------------------------------------------------------------
# approve
# ---------------------------------------------------------------------------


async def test_approve_requested_sets_expiry_12_months_out(monkeypatch):
    row = _row(status="requested", approver_role_id=COMMERCIAL_COUNSEL.id)
    _patch_repo(monkeypatch, row)
    _patch_floor(
        monkeypatch,
        Approver(role_key="commercial_counsel", role_id=COMMERCIAL_COUNSEL.id, sla_hours=24),
    )
    row.flag_id = uuid.uuid4()
    session = _session(row, {row.flag_id: _flag(row.flag_id)})
    now = datetime(2026, 1, 15, tzinfo=UTC)

    result = await workflow.approve_exception(
        session, row.id, decided_by="alice", acting_role_key="commercial_counsel", now=now
    )

    assert result.status == "approved"
    assert result.expires_at == date(2027, 1, 15)
    assert result.decided_by == "alice"
    assert result.decided_role_key == "commercial_counsel"
    session.flush.assert_called()


async def test_approve_respects_explicit_expiry_override(monkeypatch):
    row = _row(status="requested", flag_id=uuid.uuid4(), approver_role_id=COMMERCIAL_COUNSEL.id)
    _patch_repo(monkeypatch, row)
    _patch_floor(
        monkeypatch,
        Approver(role_key="commercial_counsel", role_id=COMMERCIAL_COUNSEL.id, sla_hours=24),
    )
    session = _session(row, {row.flag_id: _flag(row.flag_id)})
    override = date(2030, 6, 1)

    result = await workflow.approve_exception(
        session,
        row.id,
        decided_by="alice",
        acting_role_key="commercial_counsel",
        expires_at=override,
    )

    assert result.expires_at == override


async def test_approve_unassigned_is_no_approver(monkeypatch):
    row = _row(status="unassigned")
    _patch_repo(monkeypatch, row)
    session = _session(row)

    with pytest.raises(AppError) as exc_info:
        await workflow.approve_exception(
            session, row.id, decided_by="alice", acting_role_key="general_counsel"
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "no_approver"


async def test_double_approve_is_invalid_transition(monkeypatch):
    row = _row(status="approved", decided_at=datetime(2026, 1, 1, tzinfo=UTC))
    _patch_repo(monkeypatch, row)
    session = _session(row)

    with pytest.raises(AppError) as exc_info:
        await workflow.approve_exception(
            session, row.id, decided_by="bob", acting_role_key="general_counsel"
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "invalid_transition"


async def test_concurrent_approvals_one_succeeds_one_409(monkeypatch):
    """Simulates FOR UPDATE serialisation: both calls share the same locked
    row object; the first call's commit (mutating ``row.status`` in place)
    is visible to the second call's load, which then hits the terminal
    check instead of racing past it."""
    row = _row(status="requested", flag_id=uuid.uuid4(), approver_role_id=COMMERCIAL_COUNSEL.id)
    _patch_repo(monkeypatch, row)
    _patch_floor(
        monkeypatch,
        Approver(role_key="commercial_counsel", role_id=COMMERCIAL_COUNSEL.id, sla_hours=24),
    )
    session = _session(row, {row.flag_id: _flag(row.flag_id)})

    first = await workflow.approve_exception(
        session, row.id, decided_by="alice", acting_role_key="commercial_counsel"
    )
    assert first.status == "approved"

    with pytest.raises(AppError) as exc_info:
        await workflow.approve_exception(
            session, row.id, decided_by="bob", acting_role_key="commercial_counsel"
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "invalid_transition"


async def test_approve_missing_required_info_is_422(monkeypatch):
    row = _row(
        status="requested",
        flag_id=uuid.uuid4(),
        approver_role_id=COMMERCIAL_COUNSEL.id,
        required_info=["dpa_signed", "insurance_cert"],
    )
    _patch_repo(monkeypatch, row)
    _patch_floor(
        monkeypatch,
        Approver(role_key="commercial_counsel", role_id=COMMERCIAL_COUNSEL.id, sla_hours=24),
    )
    session = _session(row, {row.flag_id: _flag(row.flag_id)})

    with pytest.raises(AppError) as exc_info:
        await workflow.approve_exception(
            session,
            row.id,
            decided_by="alice",
            acting_role_key="commercial_counsel",
            provided_info={"dpa_signed": "yes", "insurance_cert": "   "},
        )

    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "missing_required_info"
    assert exc_info.value.detail["missing"] == ["insurance_cert"]


async def test_approve_required_info_dict_shape_normalised(monkeypatch):
    """resolver.py's override paths still write required_info={} (dict);
    a legacy/mismatched row carrying that shape with real keys must behave
    like a list of those keys, not crash."""
    row = _row(
        status="requested",
        flag_id=uuid.uuid4(),
        approver_role_id=COMMERCIAL_COUNSEL.id,
        required_info={"dpa_signed": True},
    )
    _patch_repo(monkeypatch, row)
    _patch_floor(
        monkeypatch,
        Approver(role_key="commercial_counsel", role_id=COMMERCIAL_COUNSEL.id, sla_hours=24),
    )
    session = _session(row, {row.flag_id: _flag(row.flag_id)})

    with pytest.raises(AppError) as exc_info:
        await workflow.approve_exception(
            session,
            row.id,
            decided_by="alice",
            acting_role_key="commercial_counsel",
        )
    assert exc_info.value.code == "missing_required_info"
    assert exc_info.value.detail["missing"] == ["dpa_signed"]


async def test_suspended_row_can_be_approved_and_suspension_clears(monkeypatch):
    row = _row(
        status="requested",
        flag_id=uuid.uuid4(),
        approver_role_id=COMMERCIAL_COUNSEL.id,
        suspended_at=datetime(2026, 1, 1, tzinfo=UTC),
        suspended_reason="residual risk",
    )
    _patch_repo(monkeypatch, row)
    _patch_floor(
        monkeypatch,
        Approver(role_key="commercial_counsel", role_id=COMMERCIAL_COUNSEL.id, sla_hours=24),
    )
    session = _session(row, {row.flag_id: _flag(row.flag_id)})

    result = await workflow.approve_exception(
        session, row.id, decided_by="alice", acting_role_key="commercial_counsel"
    )

    assert result.status == "approved"
    assert result.suspended_at is None
    assert result.suspended_reason is None


# ---------------------------------------------------------------------------
# Role rules: block / non-negotiable floor
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("acting_role_key", ["commercial_counsel", "cfo"])
async def test_block_floor_denies_non_gc(monkeypatch, acting_role_key):
    row = _row(status="requested", flag_id=uuid.uuid4(), approver_role_id=GC.id)
    _patch_repo(monkeypatch, row)
    _patch_floor(
        monkeypatch,
        Approver(
            role_key="general_counsel",
            role_id=GC.id,
            sla_hours=24,
            floor_role_key="general_counsel",
        ),
    )
    session = _session(row, {row.flag_id: _flag(row.flag_id)})

    with pytest.raises(AppError) as exc_info:
        await workflow.approve_exception(
            session, row.id, decided_by="x", acting_role_key=acting_role_key
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "insufficient_authority"


async def test_block_floor_allows_general_counsel(monkeypatch):
    row = _row(status="requested", flag_id=uuid.uuid4(), approver_role_id=GC.id)
    _patch_repo(monkeypatch, row)
    _patch_floor(
        monkeypatch,
        Approver(
            role_key="general_counsel",
            role_id=GC.id,
            sla_hours=24,
            floor_role_key="general_counsel",
        ),
    )
    session = _session(row, {row.flag_id: _flag(row.flag_id)})

    result = await workflow.approve_exception(
        session, row.id, decided_by="gc", acting_role_key="general_counsel"
    )
    assert result.status == "approved"


@pytest.mark.parametrize("acting_role_key", ["commercial_counsel", "cfo"])
async def test_non_negotiable_floor_denies_non_gc(monkeypatch, acting_role_key):
    row = _row(status="requested", flag_id=uuid.uuid4(), approver_role_id=GC.id)
    _patch_repo(monkeypatch, row)
    _patch_floor(
        monkeypatch,
        Approver(
            role_key="general_counsel",
            role_id=GC.id,
            sla_hours=24,
            floor_role_key="general_counsel",
        ),
    )
    session = _session(row, {row.flag_id: _flag(row.flag_id, non_negotiable=True)})

    with pytest.raises(AppError) as exc_info:
        await workflow.approve_exception(
            session, row.id, decided_by="x", acting_role_key=acting_role_key
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "insufficient_authority"


async def test_non_negotiable_floor_allows_general_counsel(monkeypatch):
    row = _row(status="requested", flag_id=uuid.uuid4(), approver_role_id=GC.id)
    _patch_repo(monkeypatch, row)
    _patch_floor(
        monkeypatch,
        Approver(
            role_key="general_counsel",
            role_id=GC.id,
            sla_hours=24,
            floor_role_key="general_counsel",
        ),
    )
    session = _session(row, {row.flag_id: _flag(row.flag_id, non_negotiable=True)})

    result = await workflow.approve_exception(
        session, row.id, decided_by="gc", acting_role_key="general_counsel"
    )
    assert result.status == "approved"


# ---------------------------------------------------------------------------
# Role rules: yellow / escalate -- same function higher level, cross-function, GC
# ---------------------------------------------------------------------------


async def test_yellow_same_function_higher_level_passes(monkeypatch):
    row = _row(status="requested", flag_id=uuid.uuid4(), approver_role_id=PRIVACY_LEAD.id)
    _patch_repo(monkeypatch, row)
    _patch_floor(
        monkeypatch, Approver(role_key="privacy_lead", role_id=PRIVACY_LEAD.id, sla_hours=24)
    )
    session = _session(row, {row.flag_id: _flag(row.flag_id)})

    result = await workflow.approve_exception(
        session, row.id, decided_by="dir", acting_role_key="privacy_director"
    )
    assert result.status == "approved"
    assert result.decided_role_key == "privacy_director"


async def test_yellow_cross_function_higher_level_denied(monkeypatch):
    """D6: cfo (level 4) must not clear a privacy_lead (level 2) row just
    because 4 > 2 -- level is not a total order across functions."""
    row = _row(status="requested", flag_id=uuid.uuid4(), approver_role_id=PRIVACY_LEAD.id)
    _patch_repo(monkeypatch, row)
    _patch_floor(
        monkeypatch, Approver(role_key="privacy_lead", role_id=PRIVACY_LEAD.id, sla_hours=24)
    )
    session = _session(row, {row.flag_id: _flag(row.flag_id)})

    with pytest.raises(AppError) as exc_info:
        await workflow.approve_exception(session, row.id, decided_by="cfo", acting_role_key="cfo")
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "insufficient_authority"


async def test_yellow_general_counsel_override_passes(monkeypatch):
    row = _row(status="requested", flag_id=uuid.uuid4(), approver_role_id=PRIVACY_LEAD.id)
    _patch_repo(monkeypatch, row)
    _patch_floor(
        monkeypatch, Approver(role_key="privacy_lead", role_id=PRIVACY_LEAD.id, sla_hours=24)
    )
    session = _session(row, {row.flag_id: _flag(row.flag_id)})

    result = await workflow.approve_exception(
        session, row.id, decided_by="gc", acting_role_key="general_counsel"
    )
    assert result.status == "approved"


async def test_resolve_floor_uses_row_zone_not_stale_flag_zone(monkeypatch):
    """Bug fix companion test (approval-time half of this task's "approver
    routing uses the flag's original zone" fix): the exception row's own
    persisted ``zone`` -- here ``"red"``, an escalation written at
    creation/update time by ``operations._create_exception_for_acceptance``
    for an edit that degraded past the flag's original zone -- must govern
    who can approve, not the flag's own stale (lower) ``"yellow"`` zone.

    Without the ``_resolve_floor`` fix, re-resolving straight off the
    flag's own zone would let whatever role the ORIGINAL yellow zone
    resolved to (``commercial_counsel``) still approve a request that
    creation time already escalated to a stricter approver
    (``general_counsel``) for the real (red) risk -- this is the exact
    "second half" gap the advisor flagged.
    """
    flag_id = uuid.uuid4()
    row = _row(status="requested", flag_id=flag_id, zone="red", approver_role_id=GC.id)
    _patch_repo(monkeypatch, row)

    async def _resolve_for_flag_by_zone(session, flag_dto, context):
        if flag_dto.zone == "red":
            return Approver(role_key="general_counsel", role_id=GC.id, sla_hours=4)
        return Approver(role_key="commercial_counsel", role_id=COMMERCIAL_COUNSEL.id, sla_hours=24)

    monkeypatch.setattr(workflow.resolver, "resolve_for_flag", _resolve_for_flag_by_zone)
    # The flag itself still carries its own GENERATION-time zone
    # ("yellow") -- only the row's own `zone` column reflects the real,
    # escalated risk.
    session = _session(row, {flag_id: _flag(flag_id, zone="yellow")})

    with pytest.raises(AppError) as exc_info:
        await workflow.approve_exception(
            session, row.id, decided_by="bob", acting_role_key="commercial_counsel"
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "insufficient_authority"

    # The stricter role the row's own "red" zone actually resolves to can
    # still approve it.
    row.status = "requested"
    result = await workflow.approve_exception(
        session, row.id, decided_by="gc", acting_role_key="general_counsel"
    )
    assert result.status == "approved"


async def test_per_row_floor_independent_of_sibling_block_row(monkeypatch):
    """One contract, one block flag + one yellow flag: the yellow row's
    floor must be computed from its own flag, not inherit the block row's
    GC-only floor."""
    contract_id = uuid.uuid4()
    block_flag_id = uuid.uuid4()
    yellow_flag_id = uuid.uuid4()
    block_row = _row(
        contract_id=contract_id, status="requested", flag_id=block_flag_id, approver_role_id=GC.id
    )
    yellow_row = _row(
        contract_id=contract_id,
        status="requested",
        flag_id=yellow_flag_id,
        approver_role_id=PRIVACY_LEAD.id,
    )

    async def _resolve(session, flag_dto, context):
        if flag_dto.id == block_flag_id:
            return Approver(
                role_key="general_counsel",
                role_id=GC.id,
                sla_hours=24,
                floor_role_key="general_counsel",
            )
        return Approver(role_key="privacy_lead", role_id=PRIVACY_LEAD.id, sla_hours=24)

    monkeypatch.setattr(workflow.resolver, "resolve_for_flag", _resolve)

    flags = {block_flag_id: _flag(block_flag_id), yellow_flag_id: _flag(yellow_flag_id)}

    # The yellow row's own (privacy) team can approve it...
    monkeypatch.setattr(
        workflow.exception_repo, "get_exception_for_update", AsyncMock(return_value=yellow_row)
    )
    session = _session(yellow_row, flags)
    result = await workflow.approve_exception(
        session, yellow_row.id, decided_by="lead", acting_role_key="privacy_lead"
    )
    assert result.status == "approved"

    # ...while the block row still refuses a non-GC role.
    monkeypatch.setattr(
        workflow.exception_repo, "get_exception_for_update", AsyncMock(return_value=block_row)
    )
    session2 = _session(block_row, flags)
    with pytest.raises(AppError) as exc_info:
        await workflow.approve_exception(
            session2, block_row.id, decided_by="pl", acting_role_key="privacy_lead"
        )
    assert exc_info.value.code == "insufficient_authority"


# ---------------------------------------------------------------------------
# reject
# ---------------------------------------------------------------------------


async def test_reject_requires_note(monkeypatch):
    row = _row(status="requested", flag_id=uuid.uuid4(), approver_role_id=COMMERCIAL_COUNSEL.id)
    _patch_repo(monkeypatch, row)
    session = _session(row)

    with pytest.raises(AppError) as exc_info:
        await workflow.reject_exception(
            session,
            row.id,
            decided_by="alice",
            acting_role_key="commercial_counsel",
            decision_note="  ",
        )
    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "note_required"


async def test_reject_requested_succeeds(monkeypatch):
    row = _row(status="requested", flag_id=uuid.uuid4(), approver_role_id=COMMERCIAL_COUNSEL.id)
    _patch_repo(monkeypatch, row)
    _patch_floor(
        monkeypatch,
        Approver(role_key="commercial_counsel", role_id=COMMERCIAL_COUNSEL.id, sla_hours=24),
    )
    session = _session(row, {row.flag_id: _flag(row.flag_id)})

    result = await workflow.reject_exception(
        session,
        row.id,
        decided_by="alice",
        acting_role_key="commercial_counsel",
        decision_note="not aligned with policy",
    )
    assert result.status == "rejected"
    assert result.decision_note == "not aligned with policy"


async def test_reject_terminal_is_invalid_transition(monkeypatch):
    row = _row(status="withdrawn")
    _patch_repo(monkeypatch, row)
    session = _session(row)

    with pytest.raises(AppError) as exc_info:
        await workflow.reject_exception(
            session,
            row.id,
            decided_by="alice",
            acting_role_key="general_counsel",
            decision_note="no",
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "invalid_transition"


# ---------------------------------------------------------------------------
# reassign
# ---------------------------------------------------------------------------


async def test_reassign_unassigned_to_requested(monkeypatch):
    row = _row(status="unassigned", flag_id=uuid.uuid4())
    _patch_repo(monkeypatch, row)
    _patch_floor(monkeypatch, Approver(role_key=None, role_id=None, sla_hours=None))
    session = _session(row, {row.flag_id: _flag(row.flag_id)})

    result = await workflow.reassign_exception(
        session, row.id, role_key="commercial_counsel", decided_by="ops"
    )
    assert result.status == "requested"
    assert result.approver_role_id == COMMERCIAL_COUNSEL.id
    assert result.sla_due_at is not None


async def test_reassign_requested_recomputes_sla(monkeypatch):
    row = _row(
        status="requested",
        flag_id=uuid.uuid4(),
        approver_role_id=COMMERCIAL_COUNSEL.id,
        sla_due_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    _patch_repo(monkeypatch, row)
    _patch_floor(
        monkeypatch,
        Approver(role_key="commercial_counsel", role_id=COMMERCIAL_COUNSEL.id, sla_hours=24),
    )
    session = _session(row, {row.flag_id: _flag(row.flag_id)})
    now = datetime(2026, 3, 1, tzinfo=UTC)

    result = await workflow.reassign_exception(
        session, row.id, role_key="general_counsel", decided_by="ops", now=now
    )
    assert result.approver_role_id == GC.id
    assert result.sla_due_at == now + timedelta(hours=GC.default_sla_hours)


async def test_reassign_below_floor_is_409(monkeypatch):
    row = _row(status="requested", flag_id=uuid.uuid4(), approver_role_id=GC.id)
    _patch_repo(monkeypatch, row)
    _patch_floor(
        monkeypatch,
        Approver(
            role_key="general_counsel",
            role_id=GC.id,
            sla_hours=24,
            floor_role_key="general_counsel",
        ),
    )
    session = _session(row, {row.flag_id: _flag(row.flag_id)})

    with pytest.raises(AppError) as exc_info:
        await workflow.reassign_exception(
            session, row.id, role_key="commercial_counsel", decided_by="ops"
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "below_floor"


async def test_reassign_unknown_role_is_422(monkeypatch):
    row = _row(status="requested", flag_id=uuid.uuid4(), approver_role_id=COMMERCIAL_COUNSEL.id)
    _patch_repo(monkeypatch, row)
    _patch_floor(
        monkeypatch,
        Approver(role_key="commercial_counsel", role_id=COMMERCIAL_COUNSEL.id, sla_hours=24),
    )
    session = _session(row, {row.flag_id: _flag(row.flag_id)})

    with pytest.raises(AppError) as exc_info:
        await workflow.reassign_exception(session, row.id, role_key="not_a_role", decided_by="ops")
    assert exc_info.value.status_code == 422


async def test_reassign_terminal_is_invalid_transition(monkeypatch):
    row = _row(status="rejected")
    _patch_repo(monkeypatch, row)
    session = _session(row)

    with pytest.raises(AppError) as exc_info:
        await workflow.reassign_exception(
            session, row.id, role_key="general_counsel", decided_by="ops"
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "invalid_transition"


# ---------------------------------------------------------------------------
# withdraw
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["unassigned", "requested"])
async def test_withdraw_from_open_states(monkeypatch, status):
    row = _row(status=status)
    _patch_repo(monkeypatch, row)
    session = _session(row)

    result = await workflow.withdraw_exception(session, row.id, decided_by="alice")
    assert result.status == "withdrawn"


async def test_withdraw_clears_suspension(monkeypatch):
    row = _row(
        status="requested",
        suspended_at=datetime(2026, 1, 1, tzinfo=UTC),
        suspended_reason="residual risk",
    )
    _patch_repo(monkeypatch, row)
    session = _session(row)

    result = await workflow.withdraw_exception(session, row.id, decided_by="alice")
    assert result.suspended_at is None
    assert result.suspended_reason is None


async def test_withdraw_terminal_is_invalid_transition(monkeypatch):
    row = _row(status="expired")
    _patch_repo(monkeypatch, row)
    session = _session(row)

    with pytest.raises(AppError) as exc_info:
        await workflow.withdraw_exception(session, row.id, decided_by="alice")
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "invalid_transition"


# ---------------------------------------------------------------------------
# Expiry materialisation / effective_status
# ---------------------------------------------------------------------------


async def test_approved_past_expiry_reads_as_expired():
    row = _row(status="approved", expires_at=date(2026, 1, 1))
    assert workflow.effective_status(row, now=datetime(2026, 6, 1, tzinfo=UTC)) == "expired"


async def test_approved_not_yet_expired_reads_as_approved():
    row = _row(status="approved", expires_at=date(2026, 12, 1))
    assert workflow.effective_status(row, now=datetime(2026, 6, 1, tzinfo=UTC)) == "approved"


async def test_effective_status_does_not_mutate_row():
    row = _row(status="approved", expires_at=date(2026, 1, 1))
    workflow.effective_status(row, now=datetime(2026, 6, 1, tzinfo=UTC))
    assert row.status == "approved"  # plain read never mutates


async def test_expired_approved_row_materialises_on_next_transition(monkeypatch):
    row = _row(status="approved", expires_at=date(2026, 1, 1))
    _patch_repo(monkeypatch, row)
    session = _session(row)

    with pytest.raises(AppError) as exc_info:
        await workflow.withdraw_exception(
            session, row.id, decided_by="alice", now=datetime(2026, 6, 1, tzinfo=UTC)
        )

    # Materialised to "expired" under lock, then withdrawal on it is
    # rejected as a transition out of a terminal state.
    assert row.status == "expired"
    assert exc_info.value.code == "invalid_transition"


# ---------------------------------------------------------------------------
# overdue / overdue_by (frozen clock)
# ---------------------------------------------------------------------------


async def test_overdue_true_past_sla():
    row = _row(status="requested", sla_due_at=datetime(2026, 1, 1, tzinfo=UTC))
    now = datetime(2026, 1, 3, tzinfo=UTC)
    assert workflow.is_overdue(row, now=now) is True
    assert workflow.overdue_by(row, now=now) == timedelta(days=2)


async def test_overdue_false_before_sla():
    row = _row(status="requested", sla_due_at=datetime(2026, 1, 10, tzinfo=UTC))
    now = datetime(2026, 1, 3, tzinfo=UTC)
    assert workflow.is_overdue(row, now=now) is False
    assert workflow.overdue_by(row, now=now) is None


async def test_overdue_false_for_decided_row():
    row = _row(status="approved", sla_due_at=datetime(2026, 1, 1, tzinfo=UTC))
    now = datetime(2026, 1, 3, tzinfo=UTC)
    assert workflow.is_overdue(row, now=now) is False


async def test_is_suspended():
    assert workflow.is_suspended(_row(suspended_at=datetime(2026, 1, 1, tzinfo=UTC))) is True
    assert workflow.is_suspended(_row()) is False
