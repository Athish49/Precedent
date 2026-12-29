"""Redline repository — create and query redline rows."""

from __future__ import annotations

import uuid

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.analysis import Flag
from app.db.models.clause import Clause
from app.db.models.redline import Redline


async def create_redline(session: AsyncSession, redline: Redline) -> Redline:
    """Persist a new Redline row and return it after flush."""
    session.add(redline)
    await session.flush()
    return redline


async def get_redline_for_update(session: AsyncSession, redline_id: uuid.UUID) -> Redline | None:
    """Load one row with ``SELECT ... FOR UPDATE`` (plan P1-D). Every
    toggle/refine/decision handler loads through this, so two concurrent
    decisions on the same redline serialise: the second transaction's load
    blocks until the first commits, then sees ``status`` already moved off
    ``proposed`` and gets
    ``app.services.redline.operations.RedlineNotProposedError``.
    """
    result = await session.execute(
        select(Redline).where(Redline.id == redline_id).with_for_update()
    )
    return result.scalar_one_or_none()


async def get_redlines_for_contract(session: AsyncSession, contract_id: uuid.UUID) -> list[Redline]:
    """Return all redlines for a contract, oldest first.

    Unscoped by run -- kept for ``scripts/backfill_heading_repair.py``,
    which wants every redline ever generated for a contract (it has no
    need for the joined ``Clause`` row that
    ``get_redlines_with_clause_for_contract`` adds for
    ``app/services/intelligence/summarize.py``). Route handlers that mean
    "the current/one run's redlines" use ``get_redlines_for_run`` or
    ``get_redlines_for_review_run`` instead (plan P1-C / §B4: those two
    routes used to return every run's redlines)."""
    result = await session.execute(
        select(Redline).where(Redline.contract_id == contract_id).order_by(Redline.created_at)
    )
    return list(result.scalars().all())


async def get_redlines_with_clause_for_contract(
    session: AsyncSession, contract_id: uuid.UUID
) -> list[tuple[Redline, Clause | None]]:
    """Return all redlines for a contract (oldest first), each paired with
    its ``Clause`` row via a LEFT OUTER JOIN on ``Redline.clause_id``.

    ``Redline`` has no ``clause_type`` column of its own -- the readable
    clause-type string lives on ``Clause.clause_type`` -- so a caller that
    wants it (``app/services/intelligence/summarize.py``) needs this join
    instead of ``get_redlines_for_contract``. The join is LEFT OUTER
    because insertion redlines have ``clause_id IS NULL`` and must still
    come back (with a ``None`` clause) rather than being dropped.
    """
    result = await session.execute(
        select(Redline, Clause)
        .outerjoin(Clause, Clause.id == Redline.clause_id)
        .where(Redline.contract_id == contract_id)
        .order_by(Redline.created_at)
    )
    return [(row[0], row[1]) for row in result.all()]


async def get_redlines_for_run(
    session: AsyncSession, contract_id: uuid.UUID, analysis_run_id: uuid.UUID | None
) -> list[Redline]:
    """Return a contract's redlines scoped to one ``analysis_run_id``
    (task 3.8 / plan P1-C, §B4). ``GET /redlines/{contract_id}`` uses this
    with the contract's current run by default, or an explicit ``?run_id=``.

    ``analysis_run_id=None`` matches rows with a NULL ``analysis_run_id``
    (``IS NULL``, not ``== None``, since SQL NULL never equals NULL) --
    the same grain ``generate_for_flags`` uses for a contract with no
    analysis run yet.
    """
    conditions = [Redline.contract_id == contract_id]
    if analysis_run_id is None:
        conditions.append(Redline.analysis_run_id.is_(None))
    else:
        conditions.append(Redline.analysis_run_id == analysis_run_id)
    result = await session.execute(select(Redline).where(*conditions).order_by(Redline.created_at))
    return list(result.scalars().all())


async def get_redlines_for_review_run(
    session: AsyncSession,
    contract_id: uuid.UUID,
    review_run_id: uuid.UUID,
    analysis_run_id: uuid.UUID | None = None,
) -> list[Redline]:
    """Return redlines belonging to one ``review_run`` (task 3.8 / plan
    P1-C, §B4 -- ``GET /review/runs/{id}`` used to return every run's
    redlines for the contract).

    Matches ``review_run_id`` directly. A redline with no ``review_run_id``
    of its own (the standalone ``POST /redlines/{contract_id}`` route has
    no review_run to stamp) falls back to a match on ``analysis_run_id``
    when the review run has one, so a manually-generated redline for the
    same analysis still shows up under its review run's GET.
    """
    conditions = [Redline.review_run_id == review_run_id]
    if analysis_run_id is not None:
        conditions.append(
            and_(Redline.review_run_id.is_(None), Redline.analysis_run_id == analysis_run_id)
        )
    result = await session.execute(
        select(Redline)
        .where(Redline.contract_id == contract_id, or_(*conditions))
        .order_by(Redline.created_at)
    )
    return list(result.scalars().all())


async def get_existing_redline_for_clause(
    session: AsyncSession,
    contract_id: uuid.UUID,
    analysis_run_id: uuid.UUID | None,
    clause_id: uuid.UUID,
) -> Redline | None:
    """Return the current redline for ``(contract_id, analysis_run_id,
    clause_id)``, if any (task 3.8 / plan P1-C). This is the "has this
    clause already been decided, or already got a proposed redline in
    this run" check ``generate_for_flags`` runs before it does any LLM
    work, scoped exactly like ``uq_redline_run_clause``.

    ``analysis_run_id=None`` matches ``IS NULL`` (never ``== None``, which
    SQL would never match). ``order_by(created_at.desc()).limit(1)``
    rather than ``scalar_one_or_none()`` so a pre-existing duplicate from
    before this task (the old unfiltered delete could leave more than one
    row matching this scope) can't raise ``MultipleResultsFound`` here --
    this call only ever needs to know about the most recent one.
    """
    conditions = [Redline.contract_id == contract_id, Redline.clause_id == clause_id]
    if analysis_run_id is None:
        conditions.append(Redline.analysis_run_id.is_(None))
    else:
        conditions.append(Redline.analysis_run_id == analysis_run_id)
    result = await session.execute(
        select(Redline).where(*conditions).order_by(Redline.created_at.desc()).limit(1)
    )
    return result.scalars().first()


async def delete_proposed_for_clause_in_run(
    session: AsyncSession,
    contract_id: uuid.UUID,
    analysis_run_id: uuid.UUID | None,
    clause_id: uuid.UUID,
) -> None:
    """Delete only the ``status='proposed'`` redline for ``(contract_id,
    analysis_run_id, clause_id)``, if any (task 3.8 / plan P1-C).

    Replaces the old ``delete_redline_for_flag_in_run``, which deleted by
    ``(analysis_run_id, flag_id)`` with **no status filter** -- an S2
    cache-hit rerun (same run, same flag ids) wiped accepted/rejected
    redlines on every unchanged re-review, and with ``analysis_run_id=
    None`` nothing was ever deleted, so rows piled up without bound. This
    version never touches a non-``proposed`` row (the "never destroy a
    decision" invariant), and ``analysis_run_id=None`` matches ``IS NULL``
    so the no-run case is scoped by contract instead of being a no-op.
    Never touches ``decision_event`` (it has no FK to ``redline``, so
    nothing here can cascade into it).
    """
    conditions = [
        Redline.contract_id == contract_id,
        Redline.clause_id == clause_id,
        Redline.status == "proposed",
    ]
    if analysis_run_id is None:
        conditions.append(Redline.analysis_run_id.is_(None))
    else:
        conditions.append(Redline.analysis_run_id == analysis_run_id)
    await session.execute(delete(Redline).where(*conditions))


async def get_decided_redline_for_carry_forward(
    session: AsyncSession,
    contract_id: uuid.UUID,
    contract_version_id: uuid.UUID | None,
    exclude_analysis_run_id: uuid.UUID | None,
    clause_key: uuid.UUID | None,
    rule_key: str | None,
    red_line_id: uuid.UUID | None,
    text_sha256: str | None,
) -> Redline | None:
    """Return a decided redline from a *previous* run of the same contract
    version that exact-matches ``(clause_key, rule_key, red_line_id)`` and
    whose clause had the same ``text_sha256`` (task 3.9 / plan N13).

    On a real S2 rerun the flags are new rows (new ids), so without this
    lookup a clause a human already decided on the previous run would be
    regenerated from scratch by the LLM every time. ``clause_key`` is
    stable across reruns of the same version (task 7.8's real matcher), so
    it is safe to match on directly; ``rule_key``/``red_line_id`` come off
    the *old* redline's own flag (``Flag.rule_key``/``Flag.red_line_id`` --
    the redline row itself doesn't carry them), joined by
    ``Redline.flag_id``. The clause text hash is the belt-and-suspenders
    check: a clause whose text changed between runs (e.g. the counterparty
    edited it, or the matcher mapped the key onto a genuinely different
    clause) must never silently inherit a stale decision -- exact match
    only, no fuzzy fallback, per plan §0 item 10's fail-safe direction.

    ``clause_key``/``text_sha256`` of ``None`` never matches anything (an
    unknown identity must not carry forward a decision) -- this is checked
    by the caller, which skips the lookup entirely in that case, but the
    conditions below are written to fail closed either way: a NULL
    ``clause_key`` or ``text_sha256`` compares false against itself in SQL,
    so passing ``None`` here can only ever return no rows, never a stray
    match built from two NULLs.

    Only ``status != 'proposed'`` rows (actual decisions: accepted,
    rejected, auto_applied, escalated) are eligible, and only rows from a
    run other than ``exclude_analysis_run_id`` (the run currently being
    generated) -- a decided row already present in *this* run is handled
    by ``get_existing_redline_for_clause`` before this is ever called.
    ``order_by(created_at.desc()).limit(1)`` picks the most recent decided
    redline when more than one prior run has one.

    ``rule_key``/``red_line_id`` legitimately are ``None`` on one side of
    the match (a rule-governed flag has no ``red_line_id``; an ungoverned
    red-line flag has no ``rule_key``), and a plain ``==`` would turn a
    genuine NULL-to-NULL match into SQL ``NULL`` (never true), so both are
    compared with ``is_(None)`` on that side instead -- unlike
    ``clause_key``/``text_sha256`` above, where a ``None`` must never
    match (an unknown identity never carries a decision forward).
    """
    conditions = [
        Redline.contract_id == contract_id,
        Redline.status != "proposed",
        Redline.clause_key == clause_key,
        Flag.rule_key.is_(None) if rule_key is None else Flag.rule_key == rule_key,
        Flag.red_line_id.is_(None) if red_line_id is None else Flag.red_line_id == red_line_id,
        Clause.text_sha256 == text_sha256,
    ]
    if contract_version_id is None:
        conditions.append(Redline.contract_version_id.is_(None))
    else:
        conditions.append(Redline.contract_version_id == contract_version_id)
    if exclude_analysis_run_id is None:
        conditions.append(Redline.analysis_run_id.isnot(None))
    else:
        conditions.append(Redline.analysis_run_id != exclude_analysis_run_id)
    result = await session.execute(
        select(Redline)
        .join(Flag, Flag.id == Redline.flag_id)
        .join(Clause, Clause.id == Redline.clause_id)
        .where(*conditions)
        .order_by(Redline.created_at.desc())
        .limit(1)
    )
    return result.scalars().first()
