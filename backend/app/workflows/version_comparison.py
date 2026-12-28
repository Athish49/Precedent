from __future__ import annotations

import dataclasses
import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError
from app.core.diff import differ as differ_mod
from app.core.diff.aligner import AlignedClause, ClauseNode, align_by_key
from app.db.models.clause import Clause
from app.db.models.contract import ContractVersion
from app.db.repositories import clause_repo, contract_repo

# The only alignment strategy this workflow implements (§R2): matched by
# the DB's stable `clause_key`, never by raw document offset. Surfaced on
# the response so a client can tell this redesigned shape apart from the
# old offset-bucketed one, which this replaces entirely (see
# `_insert_old_positions`/global_changes in the prior revision, git log).
_MATCH_METHOD = "clause_key"


@dataclass
class ClauseSnapshot:
    clause_id: uuid.UUID
    clause_type: str
    heading_text: str | None
    title: str | None
    section_number: str | None
    ordinal: int
    level: int
    text: str
    char_start: int
    char_end: int


@dataclass
class ClauseComparison:
    clause_key: uuid.UUID
    change: str  # "unchanged" | "modified" | "inserted" | "deleted" | "moved"
    renumbered: bool
    old: ClauseSnapshot | None
    new: ClauseSnapshot | None
    parent_key: uuid.UUID | None
    level: int
    changes: list[dict] = field(default_factory=list)


@dataclass
class VersionDiffResult:
    contract_id: uuid.UUID
    v_a: uuid.UUID
    v_b: uuid.UUID
    v_a_number: int
    v_b_number: int
    clauses: list[ClauseComparison]
    match_method: str
    summary_counts: dict[str, int]


def _snapshot(node: ClauseNode) -> ClauseSnapshot:
    return ClauseSnapshot(
        clause_id=node.clause_id,
        clause_type=node.clause_type,
        heading_text=node.heading_text,
        title=node.title,
        section_number=node.section_number,
        ordinal=node.ordinal,
        level=node.level,
        text=node.text,
        char_start=node.char_start,
        char_end=node.char_end,
    )


def _lead_in_text(row: Clause, first_child_start: int | None) -> str:
    """A parent clause's own lead-in text, excluding every descendant's
    text. `document_processing.sections.segment` gives a level-1 (or any)
    parent a `char_end` that reaches all the way to its *next sibling's*
    `char_start` -- i.e. it deliberately spans its whole subtree, not just
    its own lead-in (confirmed by
    `tests/unit/test_dp_sections.py::test_level_one_clauses_partition_the_text`,
    which asserts consecutive level-1 clauses partition the entire
    document with no gap). So `row.text` must be cut back to the first
    child's start here; it is not already lead-in-only the way an earlier
    draft of this module assumed.
    """
    if first_child_start is None:
        return row.text
    cut = first_child_start - row.char_start
    if cut <= 0 or cut > len(row.text):
        # Fail-safe direction: an inconsistent char_start/char_end (should
        # not happen) falls back to the full text rather than silently
        # producing an empty or truncated-wrong lead-in.
        return row.text
    return row.text[:cut]


def _rows_to_nodes(rows: list[Clause]) -> list[ClauseNode]:
    """Build the aligner's pure `ClauseNode` input from real `Clause` rows,
    resolving `parent_key` from `Clause.parent_id` via an id -> clause_key
    map built from *rows* itself (mirrors
    `clause_repo._rows_to_match_input`'s id -> ordinal resolution, same
    reasoning: the row only carries the parent's row id, not its key), and
    trimming each parent's `text` down to its own lead-in (see
    `_lead_in_text`).
    """
    id_to_key = {row.id: row.clause_key for row in rows}

    first_child_start: dict[uuid.UUID, int] = {}
    for row in rows:
        if row.parent_id is None:
            continue
        existing = first_child_start.get(row.parent_id)
        if existing is None or row.char_start < existing:
            first_child_start[row.parent_id] = row.char_start

    return [
        ClauseNode(
            clause_key=row.clause_key,
            ordinal=row.ordinal,
            level=row.level,
            parent_key=(id_to_key.get(row.parent_id) if row.parent_id is not None else None),
            section_number=row.section_number,
            title=row.title,
            heading_text=row.heading_text,
            clause_type=row.clause_type,
            text=_lead_in_text(row, first_child_start.get(row.id)),
            char_start=row.char_start,
            char_end=row.char_end,
            clause_id=row.id,
        )
        for row in rows
    ]


def _build_comparison(pair: AlignedClause) -> ClauseComparison:
    changes: list[dict] = []
    if pair.change == "modified" and pair.old is not None and pair.new is not None:
        # Word-mode diff (task 5.1 / P2-B), clause-relative: `pair.old.text`
        # and `pair.new.text` are each a clause's own lead-in text starting
        # at offset 0 (see `ClauseNode.text`'s docstring), so the `Change`
        # offsets `differ.diff` returns are already clause-relative, not
        # document-absolute -- no further offset translation needed. A
        # parent clause is diffed only on this lead-in text, never its full
        # subtree, so a child's own edit is never reported twice.
        raw_changes = differ_mod.diff(pair.old.text, pair.new.text, mode="word")
        changes = [dataclasses.asdict(c) for c in raw_changes]

    return ClauseComparison(
        clause_key=pair.clause_key,
        change=pair.change,
        renumbered=pair.renumbered,
        old=_snapshot(pair.old) if pair.old is not None else None,
        new=_snapshot(pair.new) if pair.new is not None else None,
        parent_key=pair.parent_key,
        level=pair.level,
        changes=changes,
    )


async def compare_versions(
    session: AsyncSession,
    contract_id: uuid.UUID,
    v_a: uuid.UUID,
    v_b: uuid.UUID,
) -> VersionDiffResult:
    """Compare two contract versions. Returns a clause_key-aligned change set.

    Each version's clauses are loaded independently, by their own
    `version_id` (§R2): the two versions being compared may be any two
    historical versions, not just "the current one vs. something", so
    whatever clause tree each version actually had at the time is what
    gets aligned -- never the current version's clauses used as a stand-in
    for both sides, which is what the pre-redesign implementation did.
    """
    contract = await contract_repo.get_contract(session, contract_id)
    if contract is None:
        raise AppError(404, "contract_not_found", f"Contract {contract_id} not found")

    result_a = await session.execute(
        select(ContractVersion).where(
            ContractVersion.id == v_a,
            ContractVersion.contract_id == contract_id,
        )
    )
    version_a = result_a.scalar_one_or_none()
    if version_a is None:
        msg = f"Version {v_a} not found for contract {contract_id}"
        raise AppError(404, "version_not_found", msg)

    result_b = await session.execute(
        select(ContractVersion).where(
            ContractVersion.id == v_b,
            ContractVersion.contract_id == contract_id,
        )
    )
    version_b = result_b.scalar_one_or_none()
    if version_b is None:
        msg = f"Version {v_b} not found for contract {contract_id}"
        raise AppError(404, "version_not_found", msg)

    clauses_a = await clause_repo.get_clauses_for_contract(
        session, contract_id, level="all", version_id=v_a
    )
    clauses_b = await clause_repo.get_clauses_for_contract(
        session, contract_id, level="all", version_id=v_b
    )

    # Fail-safe direction (working agreement §7): a version with no clauses
    # at all has never been processed by document ingest, so a comparison
    # against it would silently read as "everything inserted/deleted"
    # rather than the real reason -- surface that as a clear 409 instead.
    if not clauses_a or not clauses_b:
        unprocessed = v_a if not clauses_a else v_b
        raise AppError(
            409,
            "version_not_processed",
            f"Version {unprocessed} of contract {contract_id} has no clauses (not yet processed)",
        )

    old_nodes = _rows_to_nodes(clauses_a)
    new_nodes = _rows_to_nodes(clauses_b)

    pairs = align_by_key(old_nodes, new_nodes)
    comparisons = [_build_comparison(p) for p in pairs]

    summary_counts: dict[str, int] = {}
    for comparison in comparisons:
        summary_counts[comparison.change] = summary_counts.get(comparison.change, 0) + 1

    return VersionDiffResult(
        contract_id=contract_id,
        v_a=v_a,
        v_b=v_b,
        v_a_number=version_a.version_number,
        v_b_number=version_b.version_number,
        clauses=comparisons,
        match_method=_MATCH_METHOD,
        summary_counts=summary_counts,
    )
