import uuid

from pgvector.sqlalchemy import Vector
from sqlalchemy import CheckConstraint, Float, ForeignKey, Index, Integer, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

# Every value `clause_matching.match_clauses` (task 7.7) can put in a
# `Match.method`, plus "new" for an unmatched clause (replace_clauses'
# default when there is no match). Mirrors the matcher's actual method
# strings exactly -- not the plan's §R2 prose list, which spells three of
# these "fuzzy_type"/"fuzzy_any"/"fuzzy_local" and omits the children's
# plain "fuzzy" (85-threshold) pass; see migration 031's docstring.
_MATCH_METHODS = (
    "new",
    "hash",
    "norm_hash",
    "title",
    "type_fuzzy",
    "any_fuzzy",
    "fuzzy",
    "local",
    "orphan",
)


class Clause(Base):
    __tablename__ = "clause"
    __table_args__ = (
        Index("ix_clause_contract_ordinal", "contract_id", "ordinal"),
        # Added by migration 016 (doc_proc task 1.1).
        CheckConstraint("char_end > char_start", name="ck_clause_char_end_gt_start"),
        CheckConstraint("char_start >= 0", name="ck_clause_char_start_gte_zero"),
        CheckConstraint("level >= 1", name="ck_clause_level_gte_one"),
        CheckConstraint(
            "type_source IN ('extract', 'dictionary', 'none')", name="ck_clause_type_source"
        ),
        # Added by migration 031 (task 7.8; plan §R2), replacing the
        # non-unique ix_clause_contract_clause_key: a clause_key is only
        # unique within one version (two different versions of the same
        # contract can legitimately carry the same key for the same
        # logical clause), never across the whole contract.
        Index(
            "uq_clause_version_clause_key", "contract_version_id", "clause_key", unique=True
        ),
        CheckConstraint(
            "match_method IN (" + ", ".join(f"'{m}'" for m in _MATCH_METHODS) + ")",
            name="ck_clause_match_method",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    contract_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contract.id", name="fk_clause_contract", ondelete="CASCADE"),
        nullable=False,
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    # FK to `clause_family.key` added by migration 012 (task 1.3; plan
    # section 4). `other` is a family, from migration 010, so any clause
    # whose heading did not match a canonical type still resolves.
    clause_type: Mapped[str] = mapped_column(
        Text,
        ForeignKey("clause_family.key", name="fk_clause_clause_family"),
        nullable=False,
        index=True,
    )
    heading_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    char_start: Mapped[int] = mapped_column(Integer, nullable=False)
    char_end: Mapped[int] = mapped_column(Integer, nullable=False)
    # New column (task 1.3; plan section 4), originally meant for issues
    # detected inside the clause, keyed by `clause_issue.key`. Repurposed by
    # Document Processing's `clause_typing.type_clause` (doc_proc task 2.4)
    # to hold `clause_family.key` values instead: a compound heading (e.g.
    # "Governing Law and Disputes") keeps one primary family on
    # `clause_type` and records every other family the title also names
    # here. S2 reads these as secondary families (task 5.1; see
    # `contract_analysis.models.effective_clause_families`) and never
    # writes to this column itself.
    issue_keys: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # New columns (doc_proc task 1.1; migration 016). Made NOT NULL by
    # migration 019 (task 5.2): it was left nullable only so the old
    # pipeline (deleted in task 5.1) could keep writing clauses without a
    # version id. That pipeline no longer exists, and migration 019 deletes
    # every row that still has no contract_version_id, so the column can be
    # tightened.
    contract_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "contract_version.id", name="fk_clause_contract_version", ondelete="CASCADE"
        ),
        nullable=False,
    )
    clause_key: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, default=uuid.uuid4
    )
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("clause.id", name="fk_clause_parent", ondelete="CASCADE"),
        nullable=True,
    )
    level: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1", default=1)
    section_number: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    page_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    page_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    type_source: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="none", default="none"
    )
    text_sha256: Mapped[str | None] = mapped_column(Text, nullable=True)
    # New columns (migration 031; task 7.8; plan §R2 "hook and schema"):
    # how `clause_key` was decided for this row. `match_score` is the
    # matcher's score for that method (0.0 for "new"; NULL only for a row
    # written by a caller that passed no `matches` at all, e.g. an older
    # test double). `split_from_key` is set instead of a match when an
    # unmatched new clause looks like a fragment split out of a longer
    # previous one (`clause_matching.match_clauses`' split-annotation
    # pass); it is a plain UUID, not a FK, since the previous clause's row
    # no longer exists once this version's clauses are replaced.
    match_method: Mapped[str] = mapped_column(
        Text, nullable=False, server_default="new", default="new"
    )
    match_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    split_from_key: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # New column (migration 038; task 7.10; plan §U3, optional): a cached
    # copy of `app.services.redline.glossary.defined_terms(text)`,
    # computed once at ingest time by `pipeline.build_result` and written
    # here by `clause_repo.replace_clauses`, analogous to `text_sha256`
    # just above. Stored as `{term: [span_start, span_end]}` (JSON has no
    # tuple type). Nullable: NULL means "not computed for this row" (a
    # pre-7.10 row, written before this column existed); a clause that
    # *was* run through `build_result` but defines no terms is stored as
    # `{}`, not NULL -- see `clause_repo.replace_clauses`. (A caller that
    # builds a `ClauseDraft` without going through `build_result` --
    # e.g. an older test double -- also gets `{}` here, since
    # `ClauseDraft.defined_terms` itself defaults to empty rather than
    # `None`; in practice every real ingest goes through `build_result`,
    # so this distinction does not arise outside tests.) N2's live
    # glossary lookup (`app/services/redline/glossary.py`, used by
    # `validators.py`/`generate.py`) never reads this column: it remains
    # a from-scratch, on-the-fly, correctness-guaranteeing computation.
    # This column is purely an optional cache for future readers.
    defined_terms: Mapped[dict | None] = mapped_column(JSONB, nullable=True)


class ClauseEmbedding(Base):
    __tablename__ = "clause_embedding"
    __table_args__ = (
        Index(
            "ix_clause_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        # Added by migration 017 (doc_proc task 1.2; plan section 7.3, fixes
        # D15): re-embedding a clause must update its row, not duplicate it.
        UniqueConstraint("clause_id", name="uq_clause_embedding_clause_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    clause_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        # CASCADE added by migration 016 (doc_proc task 1.1).
        ForeignKey("clause.id", name="fk_clause_embedding_clause", ondelete="CASCADE"),
        nullable=False,
    )
    contract_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contract.id", name="fk_clause_embedding_contract", ondelete="CASCADE"),
        nullable=False,
    )
    clause_type: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list[float]] = mapped_column(Vector(384), nullable=False)
    # New column (doc_proc task 1.2; migration 017; plan section 7.3, fixes
    # D15): which embedding model produced the vector. Nullable; nothing
    # writes it yet (task 3.2).
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
