"""NMS (Negotiation Memory Store) repository — append-only writes, pattern reads."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import qualified
from app.db.models.nms import DecisionEvent

# The views live in the project schema; never rely on the session search path.
#
# Task 9.4 / plan P1-F step 2: migration 037 finished the actor split
# migration 036 (task 9.3) started. `counterparty_pattern` now filters
# `actor='counterparty'` -- it is the counterparty's own response history.
# `reviewer_pattern` is new: it carries the 4.1 numbers (our reviewer's own
# accept/reject log, `actor='reviewer'`) under its own name instead of
# under `counterparty_pattern`'s name, where 036 put them temporarily while
# this task was blocked.
_PATTERN_VIEW = qualified("counterparty_pattern")
_REVIEWER_PATTERN_VIEW = qualified("reviewer_pattern")


@dataclass
class CounterpartyPattern:
    """Row returned by the ``counterparty_pattern`` or ``reviewer_pattern``
    SQL view -- both views share this exact column shape (task 9.4), so one
    dataclass serves either side; which population a given instance
    describes is determined entirely by which query function produced it
    (``get_counterparty_pattern``/``get_patterns_for_counterparty`` for the
    counterparty's own responses, ``get_reviewer_pattern`` for our
    reviewer's accept/reject log)."""

    counterparty_id: uuid.UUID
    clause_type: str
    accept_rate: float | None
    last_closed_text: str | None
    # Count of decided events (accepted/rejected/countered — excludes
    # pending) backing accept_rate. Added migration 032 (task 4.1 / plan
    # P1-F step 1) so callers can gate on sample size instead of trusting a
    # rate computed from a single event.
    decided_count: int = 0


# ---------------------------------------------------------------------------
# NOTE (task 4.6): a zero/nil UUID (``uuid.UUID(int=0)``) was previously used
# throughout ``app/workflows/review_pipeline.py`` and ``app/api/routes/
# redlines.py`` as a placeholder for "unknown counterparty". That has been
# removed in favour of passing ``None`` through, which is why
# ``get_counterparty_pattern`` below accepts ``counterparty_id: uuid.UUID |
# None`` and short-circuits to "no pattern" rather than querying the view
# with a fabricated id.
# ---------------------------------------------------------------------------


async def create_decision_event(session: AsyncSession, event: DecisionEvent) -> DecisionEvent:
    """Append a new decision event.  Never updates an existing row."""
    session.add(event)
    await session.flush()
    return event


async def get_events_for_contract(
    session: AsyncSession, contract_id: uuid.UUID
) -> list[DecisionEvent]:
    """Return all decision events for a contract, oldest first."""
    result = await session.execute(
        select(DecisionEvent)
        .where(DecisionEvent.contract_id == contract_id)
        .order_by(DecisionEvent.created_at)
    )
    return list(result.scalars().all())


async def get_closed_events_for_contract(
    session: AsyncSession, contract_id: uuid.UUID
) -> list[DecisionEvent]:
    """Return decided (non-pending) decision events for a contract, oldest
    first. ``created_at, id`` ordering gives a deterministic tie-break for
    events written in the same transaction."""
    result = await session.execute(
        select(DecisionEvent)
        .where(DecisionEvent.contract_id == contract_id)
        .where(DecisionEvent.outcome != "pending")
        .order_by(DecisionEvent.created_at, DecisionEvent.id)
    )
    return list(result.scalars().all())


async def get_counterparty_pattern(
    session: AsyncSession,
    counterparty_id: uuid.UUID | None,
    clause_type: str,
) -> CounterpartyPattern | None:
    """Return the pattern for a (counterparty, clause_type) pair, or None if no history.

    Queries the ``counterparty_pattern`` SQL view directly. Returns None when
    the GROUP BY emits no row for that combination (no prior decision events),
    and also when ``counterparty_id`` is None (unknown counterparty — there is
    by definition no negotiation history to look up).
    """
    if counterparty_id is None:
        return None

    stmt = text(
        f"""
        SELECT counterparty_id, clause_type, decided_count, accept_rate, last_closed_text
        FROM {_PATTERN_VIEW}
        WHERE counterparty_id = :counterparty_id
          AND clause_type = :clause_type
        """
    )
    result = await session.execute(
        stmt,
        {"counterparty_id": str(counterparty_id), "clause_type": clause_type},
    )
    row = result.first()
    if row is None:
        return None
    return CounterpartyPattern(
        counterparty_id=uuid.UUID(str(row.counterparty_id)),
        clause_type=row.clause_type,
        accept_rate=row.accept_rate,
        last_closed_text=row.last_closed_text,
        decided_count=row.decided_count or 0,
    )


async def get_reviewer_pattern(
    session: AsyncSession,
    counterparty_id: uuid.UUID | None,
    clause_type: str,
) -> CounterpartyPattern | None:
    """Return OUR reviewer's own accept/reject pattern (task 9.4) for a
    (counterparty, clause_type) pair, or None if no history.

    Queries the ``reviewer_pattern`` SQL view (``actor='reviewer'`` only --
    the 4.1 numbers migration 037 moved out from under
    ``counterparty_pattern``'s name). Same None semantics as
    ``get_counterparty_pattern``: no rows for the combination, or an
    unknown counterparty.
    """
    if counterparty_id is None:
        return None

    stmt = text(
        f"""
        SELECT counterparty_id, clause_type, decided_count, accept_rate, last_closed_text
        FROM {_REVIEWER_PATTERN_VIEW}
        WHERE counterparty_id = :counterparty_id
          AND clause_type = :clause_type
        """
    )
    result = await session.execute(
        stmt,
        {"counterparty_id": str(counterparty_id), "clause_type": clause_type},
    )
    row = result.first()
    if row is None:
        return None
    return CounterpartyPattern(
        counterparty_id=uuid.UUID(str(row.counterparty_id)),
        clause_type=row.clause_type,
        accept_rate=row.accept_rate,
        last_closed_text=row.last_closed_text,
        decided_count=row.decided_count or 0,
    )


async def counterparty_accepted_rung0(
    session: AsyncSession,
    counterparty_id: uuid.UUID | None,
    rule_key: str | None,
) -> bool:
    """D3 (task 9.4): has this counterparty ever ``accepted`` the preferred
    (rung 0) position for *rule_key*?

    Backs ``eligibility.counterparty_accepted_rung0``, which was a
    deliberate always-``False`` stub (task 6.1) until this task's
    ``actor='counterparty'`` events existed to query. Queries
    ``decision_event`` directly (an existence check, not an aggregate --
    no view needed) for a row with ``actor='counterparty'``,
    ``outcome='accepted'``, ``position_offered='preferred'`` (the string
    ``redline.position``/this table's own ``position_offered`` use for
    rung 0 -- see ``response_detection``/``ladder.PREFERRED_POSITION``),
    the given ``rule_key``, and this ``counterparty_id``.

    Fail-safe (plan §0 item 10): returns ``False`` without querying when
    either argument is ``None`` -- an unknown counterparty or an
    unresolved rule key can never have a matching acceptance, so there is
    nothing to look up.

    Excludes a row whose ``response_detail`` carries
    ``"our_text_edited": true`` (``response_runner.py``, D3 gap fix,
    advisor-reviewed): ``position_offered`` only ever names the rung, not
    the wording, so without this a counterparty's clean acceptance of a
    reviewer-edited redline is indistinguishable here from accepting the
    rung's own unedited, canonical language. The comparison uses
    ``astext.is_distinct_from("true")`` rather than ``!=`` specifically to
    stay null-safe -- ``response_detail`` is always set for a
    ``actor='counterparty'`` row, but the key itself is present only when
    the redline was actually edited, and a plain ``!=`` against a missing
    key reads SQL ``NULL`` (dropping the row) rather than ``NULL``'s
    intended "not marked edited" meaning.
    """
    if counterparty_id is None or rule_key is None:
        return False

    stmt = (
        select(DecisionEvent.id)
        .where(DecisionEvent.actor == "counterparty")
        .where(DecisionEvent.outcome == "accepted")
        .where(DecisionEvent.position_offered == "preferred")
        .where(DecisionEvent.rule_key == rule_key)
        .where(DecisionEvent.counterparty_id == counterparty_id)
        .where(DecisionEvent.response_detail["our_text_edited"].astext.is_distinct_from("true"))
        .limit(1)
    )
    result = await session.execute(stmt)
    return result.first() is not None


async def get_patterns_for_counterparty(
    session: AsyncSession,
    counterparty_id: uuid.UUID,
) -> list[CounterpartyPattern]:
    """Return all patterns for a counterparty across all clause types."""
    stmt = text(
        f"""
        SELECT counterparty_id, clause_type, decided_count, accept_rate, last_closed_text
        FROM {_PATTERN_VIEW}
        WHERE counterparty_id = :counterparty_id
        ORDER BY clause_type
        """
    )
    result = await session.execute(stmt, {"counterparty_id": str(counterparty_id)})
    return [
        CounterpartyPattern(
            counterparty_id=uuid.UUID(str(row.counterparty_id)),
            clause_type=row.clause_type,
            accept_rate=row.accept_rate,
            last_closed_text=row.last_closed_text,
            decided_count=row.decided_count or 0,
        )
        for row in result.all()
    ]
