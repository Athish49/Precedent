from __future__ import annotations

import uuid

from pydantic import BaseModel


class ChangeDTO(BaseModel):
    op: str
    text: str
    old_start: int
    old_end: int
    new_start: int
    new_end: int


class ClauseSnapshotDTO(BaseModel):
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


class ClauseComparisonDTO(BaseModel):
    clause_key: uuid.UUID
    change: str
    renumbered: bool
    old: ClauseSnapshotDTO | None
    new: ClauseSnapshotDTO | None
    parent_key: uuid.UUID | None
    level: int
    changes: list[ChangeDTO]


class VersionDiffResponse(BaseModel):
    contract_id: uuid.UUID
    v_a: uuid.UUID
    v_b: uuid.UUID
    v_a_number: int
    v_b_number: int
    clauses: list[ClauseComparisonDTO]
    match_method: str
    summary_counts: dict[str, int]


class VersionSummaryRequest(BaseModel):
    contract_id: uuid.UUID
    v_a: uuid.UUID
    v_b: uuid.UUID


class VersionSummaryResponse(BaseModel):
    contract_id: uuid.UUID
    v_a: uuid.UUID
    v_b: uuid.UUID
    v_a_number: int
    v_b_number: int
    summary: str
    modified_clause_types: list[str]
