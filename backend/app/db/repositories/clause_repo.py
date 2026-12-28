from __future__ import annotations

import hashlib
import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.clause import Clause
from app.db.models.contract import Contract
from app.db.models.redline import Redline
from app.services.document_processing.clause_matching import ClauseLike, Match

if TYPE_CHECKING:
    from app.services.document_processing.types import ClauseDraft


async def get_clauses_for_contracts(
    session: AsyncSession, contract_ids: list[uuid.UUID], *, level: str = "top"
) -> list[Clause]:
    """Return clauses for multiple contracts, grouped by clause_type.

    Reading rule (doc_proc plan section 7.3): defaults to each contract's
    current version. A clause with a null ``contract_version_id`` (written
    by the old pipeline, before task 5.2 makes the column not null) is
    treated as belonging to the current version, so existing behaviour is
    unchanged until every clause carries a real version id.
    """
    if not contract_ids:
        return []
    stmt = (
        select(Clause)
        .join(Contract, Contract.id == Clause.contract_id)
        .where(
            and_(
                Clause.contract_id.in_(contract_ids),
                or_(
                    Clause.contract_version_id == Contract.current_version_id,
                    Clause.contract_version_id.is_(None),
                ),
            )
        )
    )
    if level != "all":
        stmt = stmt.where(Clause.level == 1)
    stmt = stmt.order_by(Clause.clause_type, Clause.contract_id, Clause.ordinal)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_clauses_for_contract(
    session: AsyncSession,
    contract_id: uuid.UUID,
    *,
    level: str = "top",
    version_id: uuid.UUID | None = None,
) -> list[Clause]:
    """Return clauses for a contract, ordered by ordinal.

    Reading rule (doc_proc plan section 7.3): **current version, level 1**,
    unless asked otherwise. ``level="all"`` returns every level.
    ``version_id`` overrides the default of the contract's current version.
    A null ``contract_version_id`` on a clause is treated as belonging to
    the current version, so callers written against the old pipeline (which
    never set the column) keep seeing exactly what they see today.
    """
    version_clause = (
        version_id
        if version_id is not None
        else select(Contract.current_version_id).where(Contract.id == contract_id).scalar_subquery()
    )
    conditions = [
        Clause.contract_id == contract_id,
        or_(Clause.contract_version_id == version_clause, Clause.contract_version_id.is_(None)),
    ]
    if level != "all":
        conditions.append(Clause.level == 1)
    stmt = select(Clause).where(and_(*conditions)).order_by(Clause.ordinal)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_clause(session: AsyncSession, clause_id: uuid.UUID) -> Clause | None:
    """Fetch a single Clause by its UUID primary key."""
    result = await session.execute(select(Clause).where(Clause.id == clause_id))
    return result.scalar_one_or_none()


async def replace_clauses(
    session: AsyncSession,
    contract_id: uuid.UUID,
    version_id: uuid.UUID,
    drafts: Sequence[ClauseDraft],
    *,
    matches: dict[int, Match] | None = None,
) -> list[Clause]:
    """Delete a version's clauses and insert *drafts* in their place.

    ``parent_ordinal`` on each draft is resolved to the inserted row's
    ``parent_id``: rows are inserted first (parents necessarily come before
    children in ``ordinal`` order, per the draft contract), then parent ids
    are back-filled in a second pass once every row has a primary key.
    ``text_sha256`` is computed here, per plan section 7.3 (D4).

    *matches* (task 7.8; plan §R2 "hook and schema"): a ``draft.ordinal ->
    Match`` map from ``clause_matching.match_clauses``, computed by the
    caller against the right "prev" clause set *before* the delete above
    runs (see ``get_prev_clauses_for_match``). A matched draft reuses the
    previous ``clause_key``; an unmatched one (or ``matches=None``, kept for
    callers/tests that do not care about identity) gets a fresh one, same
    as before this task.
    """
    await session.execute(delete(Clause).where(Clause.contract_version_id == version_id))

    ordered = sorted(drafts, key=lambda d: d.ordinal)
    by_ordinal: dict[int, Clause] = {}
    rows: list[Clause] = []
    for draft in ordered:
        match = matches.get(draft.ordinal) if matches else None
        row = Clause(
            id=uuid.uuid4(),
            contract_id=contract_id,
            contract_version_id=version_id,
            ordinal=draft.ordinal,
            clause_type=draft.clause_type,
            heading_text=draft.heading_text,
            text=draft.text,
            char_start=draft.char_start,
            char_end=draft.char_end,
            issue_keys=list(draft.issue_keys) if draft.issue_keys else None,
            clause_key=match.clause_key if match is not None else uuid.uuid4(),
            match_method=match.method if match is not None else "new",
            match_score=match.score if match is not None else None,
            split_from_key=match.split_from_key if match is not None else None,
            level=draft.level,
            section_number=draft.section_number,
            title=draft.title,
            page_start=draft.page_start,
            page_end=draft.page_end,
            type_source=draft.type_source,
            text_sha256=hashlib.sha256(draft.text.encode("utf-8")).hexdigest(),
            # Task 7.10 (plan §U3, optional): persist the ingest-time
            # defined-terms cache computed in `pipeline.build_result`.
            # Always a dict (never None) once a draft carries this field,
            # so an empty result is stored as `{}`, distinguishable from
            # `NULL` (a row written before this task).
            defined_terms={term: [start, end] for term, start, end in draft.defined_terms},
        )
        session.add(row)
        rows.append(row)
        by_ordinal[draft.ordinal] = row

    await session.flush()

    for draft in ordered:
        if draft.parent_ordinal is not None:
            parent = by_ordinal.get(draft.parent_ordinal)
            if parent is not None:
                by_ordinal[draft.ordinal].parent_id = parent.id

    await session.flush()
    return rows


# ---------------------------------------------------------------------------
# Clause identity (task 7.8; plan §R2 "hook and schema")
# ---------------------------------------------------------------------------


def drafts_to_match_input(drafts: Sequence[ClauseDraft]) -> list[ClauseLike]:
    """Build the matcher's pure ``ClauseLike`` input from this ingest's new
    ``ClauseDraft`` rows (the "new" side of ``match_clauses``). Drafts carry
    no ``text_sha256``/``clause_key``; the matcher computes its own hash
    from ``text`` when ``text_sha256`` is ``None`` and only ever mints a
    fresh key for an unmatched new clause, never reads one from this side.
    """
    return [
        ClauseLike(
            ordinal=d.ordinal,
            level=d.level,
            parent_ordinal=d.parent_ordinal,
            section_number=d.section_number,
            title=d.title,
            text=d.text,
            clause_type=d.clause_type,
        )
        for d in drafts
    ]


def _rows_to_match_input(rows: Sequence[Clause]) -> list[ClauseLike]:
    """Build the matcher's pure ``ClauseLike`` input from real ``Clause``
    rows (the "prev" side). ``parent_ordinal`` is derived from
    ``parent_id`` via an id->ordinal map built from *rows* itself -- the
    matcher requires it (it groups children by parent ordinal) but the DB
    row only carries the parent's row id. Every row here necessarily has a
    ``clause_key`` (NOT NULL on the table), which the matcher requires and
    reuses for prev clauses it is only ever allowed to raise, never mint,
    for.
    """
    id_to_ordinal = {row.id: row.ordinal for row in rows}
    return [
        ClauseLike(
            ordinal=row.ordinal,
            level=row.level,
            parent_ordinal=(
                id_to_ordinal.get(row.parent_id) if row.parent_id is not None else None
            ),
            section_number=row.section_number,
            title=row.title,
            text=row.text,
            clause_type=row.clause_type,
            text_sha256=row.text_sha256,
            clause_key=row.clause_key,
        )
        for row in rows
    ]


async def _version_clause_rows(session: AsyncSession, version_id: uuid.UUID) -> list[Clause]:
    stmt = select(Clause).where(Clause.contract_version_id == version_id).order_by(Clause.ordinal)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_prev_clauses_for_match(
    session: AsyncSession,
    version_id: uuid.UUID,
    parent_version_id: uuid.UUID | None,
) -> list[ClauseLike]:
    """The "prev" side to match this ingest's new drafts against (plan §R2
    "hook and schema"): this version's OWN current rows when any exist (a
    same-version reprocess reuses its own keys), else the ``parent_version_id``
    rows, so a stable ``clause_key`` carries forward transitively across
    versions. Must be called (and awaited) before ``replace_clauses`` --
    which deletes this version's own rows -- runs in the same transaction.
    """
    own_rows = await _version_clause_rows(session, version_id)
    if own_rows:
        return _rows_to_match_input(own_rows)
    if parent_version_id is None:
        return []
    parent_rows = await _version_clause_rows(session, parent_version_id)
    return _rows_to_match_input(parent_rows)


async def relink_redlines(session: AsyncSession, contract_version_id: uuid.UUID) -> None:
    """Re-link ``redline.clause_id`` by ``(contract_version_id, clause_key)``
    after a reprocess has rewritten this version's clause rows (plan §R2
    "Recovery for C9"): a stable ``clause_key`` means a redline that
    pointed at the now-deleted old clause row for this version can be
    re-pointed at the new row carrying the same key, so toggle/refine
    recover instead of returning 409. One ``UPDATE redline ... FROM
    clause ...`` statement; a redline with no ``clause_key`` (NULL) is left
    alone, since NULL never equals NULL in the join condition.
    """
    await session.execute(
        update(Redline)
        .where(
            Redline.contract_version_id == contract_version_id,
            Clause.contract_version_id == contract_version_id,
            Clause.clause_key == Redline.clause_key,
        )
        .values(clause_id=Clause.id)
    )
