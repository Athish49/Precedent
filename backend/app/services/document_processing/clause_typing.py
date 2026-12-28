"""Clause typing (task 2.4; plan section 5.4).

Types each clause draft against the ``clause_family`` taxonomy: Extract's
hint wins when it names a valid, non-``other`` family; otherwise the
dictionary (exact synonym match, then a fuzzy match at 80) decides; otherwise
the clause is ``other``. A compound title such as "Governing Law and
Disputes" keeps one primary family and records the others in ``issue_keys``.

No import of the old ``document_processing/clause_types.py`` module: this
file replaces it (plan section 3.4, 5.9).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any

from rapidfuzz import fuzz
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.document_processing.types import ClauseDraft

_FUZZY_CUTOFF = 80

# Clause families that keep the type set by the segmenter, never retyped.
_FIXED_FAMILIES = ("preamble", "signature_block")

# ---------------------------------------------------------------------------
# Title cleaning
# ---------------------------------------------------------------------------

# "Article 7 - ", "Section 9. ", case-insensitive.
_ARTICLE_SECTION_RE = re.compile(r"^(?:article|section)\s+\d+[a-z]?\s*[-:.)]*\s*", re.IGNORECASE)
# "7. ", "7.1.2 ", "12 ".
_NUMERIC_PREFIX_RE = re.compile(r"^\d+(?:\.\d+)*\s*[-:.)]*\s*")
# "(a) ", "(iv) ", case-insensitive. Requires both parens so ordinary words
# starting with "a" or a roman-numeral-looking letter are never touched.
_PAREN_PREFIX_RE = re.compile(r"^\((?:[a-z]{1,3}|[ivxlcdm]+)\)\s*", re.IGNORECASE)
_TRAILING_PUNCT_RE = re.compile(r"[\s.,;:\-]+$")

# Compound title split points: " and ", ";", ",", "/".
_COMPOUND_SPLIT_RE = re.compile(r"\s+and\s+|[;,/]")


def clean_title(title: str | None) -> str:
    """Strip numbering, "Article N"/"Section N" prefixes and trailing
    punctuation from a heading, then lower-case it.
    """
    if not title:
        return ""
    text = title.strip()
    text = _ARTICLE_SECTION_RE.sub("", text)
    text = _NUMERIC_PREFIX_RE.sub("", text)
    text = _PAREN_PREFIX_RE.sub("", text)
    text = _TRAILING_PUNCT_RE.sub("", text)
    return text.strip().lower()


def _split_compound(cleaned: str) -> list[str]:
    if not cleaned:
        return []
    parts = [p.strip() for p in _COMPOUND_SPLIT_RE.split(cleaned) if p.strip()]
    return parts or [cleaned]


# ---------------------------------------------------------------------------
# Family index
# ---------------------------------------------------------------------------


@dataclass
class FamilyIndex:
    """The clause_family taxonomy, as needed to type clauses.

    ``keys`` is every valid ``clause_family.key``. ``synonyms`` maps a
    lower-cased synonym phrase to the family key that owns it.
    ``presence_patterns`` maps a family key to the regex patterns (task
    9.5; migration 035) that would plausibly appear in the first sentence
    of an untitled run-in child belonging to that family -- only the
    handful of families seeded with any are present as keys.
    """

    keys: set[str]
    synonyms: dict[str, str]
    presence_patterns: dict[str, list[str]] = field(default_factory=dict)

    @classmethod
    def from_rows(cls, rows: Any) -> FamilyIndex:
        """Build an index from ``clause_family`` rows.

        Each row may be an ORM ``ClauseFamily`` instance (``.key``,
        ``.synonyms``, ``.presence_patterns``) or a mapping with the same
        keys. ``presence_patterns`` is read with a default so rows/fixtures
        predating migration 035 still work.
        """
        keys: set[str] = set()
        synonyms: dict[str, str] = {}
        presence_patterns: dict[str, list[str]] = {}
        for row in rows:
            if isinstance(row, dict):
                key = row["key"]
                row_synonyms = row.get("synonyms") or ()
                row_patterns = row.get("presence_patterns") or ()
            else:
                key = row.key
                row_synonyms = row.synonyms or ()
                row_patterns = getattr(row, "presence_patterns", None) or ()
            keys.add(key)
            for synonym in row_synonyms:
                synonyms[synonym.strip().lower()] = key
            if row_patterns:
                presence_patterns[key] = list(row_patterns)
        return cls(keys=keys, synonyms=synonyms, presence_patterns=presence_patterns)


_family_index_cache: FamilyIndex | None = None


async def load_family_index(session: AsyncSession) -> FamilyIndex:
    """Load the ``FamilyIndex`` from the ``clause_family`` table.

    Cached per process. Call ``clear_family_index_cache()`` to force a
    reload (e.g. in tests, or after the table changes).
    """
    global _family_index_cache
    if _family_index_cache is not None:
        return _family_index_cache

    # Imported lazily so this module has no hard dependency on the ORM at
    # import time beyond what SQLAlchemy itself needs.
    from app.db.models.taxonomy import ClauseFamily

    result = await session.execute(select(ClauseFamily))
    rows = result.scalars().all()
    _family_index_cache = FamilyIndex.from_rows(rows)
    return _family_index_cache


def clear_family_index_cache() -> None:
    global _family_index_cache
    _family_index_cache = None


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------


def _match_single(text: str, index: FamilyIndex) -> str | None:
    """Exact synonym match, then fuzzy at the cutoff. ``None`` on no match."""
    if not text:
        return None
    exact = index.synonyms.get(text)
    if exact is not None:
        return exact
    best_family: str | None = None
    best_score = -1.0
    for synonym, family in index.synonyms.items():
        score = fuzz.token_sort_ratio(text, synonym)
        if score >= _FUZZY_CUTOFF and score > best_score:
            best_score = score
            best_family = family
    return best_family


def _dictionary_family(cleaned: str, parts: list[str], index: FamilyIndex) -> str | None:
    """The family the dictionary would choose for this cleaned title.

    Tries the whole cleaned title first (so a synonym that is itself a
    compound phrase, e.g. "fees and payment", matches directly); otherwise
    the first compound part that matches anything.
    """
    whole = _match_single(cleaned, index)
    if whole is not None:
        return whole
    for part in parts:
        match = _match_single(part, index)
        if match is not None:
            return match
    return None


# ---------------------------------------------------------------------------
# Run-in orphan matching (task 9.5; plan R5)
#
# A run-in child has no heading of its own (``title`` and ``heading_text``
# are both ``None`` -- ``sections.py``'s numeric/alpha child-node
# construction never fills either), so ``_dictionary_family`` above always
# returns ``None`` for it: there is no title text to match against. Today
# such a child just inherits its parent's type. When the parent itself
# typed to ``other``/``miscellaneous`` (an untitled or unmatched heading
# like "GENERAL PROVISIONS"), that inheritance buries whatever the child's
# own sentence is actually about. This block tries the child's first
# sentence against each family's ``presence_patterns`` before falling back
# to inheritance, but only in that one narrow case -- a titled child, or a
# child of a clause that already has a real family, is left untouched.
# ---------------------------------------------------------------------------

# Parent types eligible for run-in matching. Deliberately only the two
# literal values the plan names, not a general "unmatched" test: this also
# keeps the gate from ever firing under a ``definitions`` or ``preamble``
# parent (per task 9.5 step 3), since neither of those is "other" or
# "miscellaneous".
_RUN_IN_ELIGIBLE_PARENT_TYPES = ("other", "miscellaneous")

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _first_sentence(text: str) -> str:
    """The run-in child's first sentence, numbering/label prefix stripped.

    A run-in child's raw block text still starts with its own number, e.g.
    "17.1 Neither Party may assign ...": the same prefix regexes
    ``clean_title`` uses on headings strip that off here too, so the
    sentence handed to pattern matching is just the operative language.
    """
    stripped = text.strip()
    stripped = _NUMERIC_PREFIX_RE.sub("", stripped)
    stripped = _PAREN_PREFIX_RE.sub("", stripped)
    first, *_ = _SENTENCE_SPLIT_RE.split(stripped, maxsplit=1) or [stripped]
    return first.strip()


def _presence_pattern_family(sentence: str, index: FamilyIndex) -> str | None:
    """The one family whose ``presence_patterns`` match *sentence*.

    Returns ``None`` on zero or on more than one match -- an ambiguous hit
    is exactly the case task 9.5 says to leave alone (fail-safe: don't
    guess), same as the inherit-from-parent fallback already does for an
    unmatched title.
    """
    if not sentence:
        return None
    matched: set[str] = set()
    for family, patterns in index.presence_patterns.items():
        for pattern in patterns:
            try:
                hit = re.search(pattern, sentence, re.IGNORECASE)
            except re.error:
                continue
            if hit:
                matched.add(family)
                break
    if len(matched) == 1:
        return next(iter(matched))
    return None


# ---------------------------------------------------------------------------
# Secondary-evidence body scan (task 9.5 follow-up)
#
# The run-in orphan matching above only fires for an untitled level>=2
# child of an other/miscellaneous parent, and only tries the child's first
# sentence -- real fixtures don't have that shape. What they actually have
# is a single untitled level-1 clause (e.g. "14. General") whose body runs
# several unrelated sentences together (assignment, then notices, then
# entire-agreement-plus-amendment-plus-force-majeure), and a clause with a
# real, confidently-matched primary family (e.g. "7. Data Protection and
# Security" -> data_protection) that still buries a sentence belonging to
# another family entirely (a "within 72 hours" breach-notification
# sentence). Neither case is a child of anything, and in the second case
# the clause's own primary type is correct and must never move.
#
# This block runs for *every* clause, after its primary family is already
# chosen, and scans the clause's *entire* body (not just the first
# sentence) against every other family's presence_patterns. Every family
# that matches is recorded on *that same clause's own* issue_keys --
# additive evidence only, same mechanism compound titles already use
# (models.effective_clause_families), never a second attempt to retype
# clause_type. Unlike the run-in case, an ambiguous body (several other
# families each matching a different sentence) is not a reason to drop
# anything: that is the normal, expected shape of a multi-topic "General"
# clause, and surfacing every match is the whole point. The only
# disambiguation rule kept from the run-in case is per-family: each family
# is recorded at most once per clause, regardless of how many of its
# patterns/sentences hit.
#
# Decision: the clause's own chosen family is always excluded (it is never
# "secondary evidence of itself"), and a clause whose chosen family is
# ``definitions`` is skipped entirely -- a definitions clause's body is a
# list of defined terms ("Force Majeure Event" means ...", ""Subprocessor"
# means ..."), and a defined term naming another family is not evidence
# that family's substantive provision actually appears anywhere in this
# contract. No other primary family is excluded.
# ---------------------------------------------------------------------------

# Primary families whose own body text is definitionally likely to *name*
# other families without actually containing their substantive language
# (see the block comment above) -- excluded from the body scan entirely.
_BODY_SCAN_EXCLUDED_PRIMARY_FAMILIES = frozenset({"definitions"})

# "Section 9", "Clause 14.2", "Article 3", "§5.2", each optionally followed
# immediately by a parenthetical naming what it refers to -- "Section 9
# (Assignment)", "Clause 14.2 (Assignment of this Agreement)". Blanking
# this whole span before pattern matching is what keeps a cross-reference
# to another section from counting as that section's family actually
# appearing in *this* clause's own text (the plan's own example:
# "notwithstanding Section 9 (Assignment)..."). This deliberately mirrors
# the idea of app.services.redline.validators._SECTION_REF_RE (also
# "Section|Clause|§" + a dotted number) without importing it: that module
# sits in a higher layer (redline -> contract_analysis ->
# document_processing) that this one must not depend on, and the fuller
# external-citation handling there (an "of GDPR" tail, etc.) is not needed
# here -- this only ever needs to blank a same-contract cross-reference,
# not classify it.
_CROSS_REF_RE = re.compile(
    r"\b(?:Section|Clause|Article|§)\s*\d+(?:\.\d+)*(?:\s*\([^)]*\))?",
    re.IGNORECASE,
)


def _strip_cross_references(text: str) -> str:
    """*text* with every cross-reference span (see ``_CROSS_REF_RE``)
    blanked out to equal-length whitespace, so later character offsets
    (not currently used here, but cheap to keep correct) are unaffected.
    """
    if not text:
        return text
    return _CROSS_REF_RE.sub(lambda m: " " * len(m.group(0)), text)


def _presence_pattern_families_in_body(
    text: str, index: FamilyIndex, *, exclude: str | None
) -> set[str]:
    """Every family (other than *exclude*) whose ``presence_patterns``
    matches anywhere in *text*, cross-references blanked out first.

    Unlike ``_presence_pattern_family`` (the run-in orphan case above),
    this returns every match, not just a single unambiguous one -- see
    the "Secondary-evidence body scan" block comment for why.
    """
    if not text:
        return set()
    scrubbed = _strip_cross_references(text)
    matched: set[str] = set()
    for family, patterns in index.presence_patterns.items():
        if family == exclude:
            continue
        for pattern in patterns:
            try:
                hit = re.search(pattern, scrubbed, re.IGNORECASE)
            except re.error:
                continue
            if hit:
                matched.add(family)
                break
    return matched


def _add_parent_issue_key(parent: ClauseDraft, family: str) -> None:
    """Record *family* on the parent's ``issue_keys``, in place.

    ``type_clause`` runs once per draft, in document order, through
    ``pipeline.build_result``'s single forward pass: the parent object is
    already stored (by reference, in a dict and in the result list) by the
    time any of its children are typed, and ``ClauseDraft`` is frozen, so
    there is no later call that could rebuild it with ``replace()`` and
    hand the caller the new copy. Mutating the one shared instance via
    ``object.__setattr__`` is what reaches the copy the caller already
    holds; see pipeline.py's ``typed_by_ordinal``/``typed_clauses``.
    """
    if family in parent.issue_keys:
        return
    object.__setattr__(parent, "issue_keys", (*parent.issue_keys, family))


def type_clause(
    draft: ClauseDraft,
    hint_family: str | None,
    index: FamilyIndex,
    *,
    parent: ClauseDraft | None = None,
) -> ClauseDraft:
    """Type one clause draft.

    ``hint_family`` is the family Extract's section list gave this clause
    (looked up by section number, then title), or ``None``. ``parent`` is
    the already-typed parent clause when ``draft.level >= 2``; sub-clauses
    inherit the parent's type and type_source unless their own title maps
    to a family.
    """
    if draft.clause_type in _FIXED_FAMILIES:
        return draft

    title = draft.title if draft.title is not None else draft.heading_text
    cleaned = clean_title(title)
    parts = _split_compound(cleaned)
    dict_family = _dictionary_family(cleaned, parts, index)

    if draft.level >= 2 and parent is not None:
        if dict_family is not None:
            chosen, type_source = dict_family, "dictionary"
        elif draft.title is None and parent.clause_type in _RUN_IN_ELIGIBLE_PARENT_TYPES:
            run_in_family = _presence_pattern_family(_first_sentence(draft.text), index)
            if run_in_family is not None:
                # Reuse "dictionary", not a new type_source value: the
                # ``clause`` table's check constraint
                # (ck_clause_type_source, migration 016) only allows
                # extract|dictionary|none, and this match is dictionary-like
                # (a fixed pattern table), not worth a constraint migration.
                chosen, type_source = run_in_family, "dictionary"
                _add_parent_issue_key(parent, run_in_family)
            else:
                chosen, type_source = parent.clause_type, parent.type_source
        else:
            chosen, type_source = parent.clause_type, parent.type_source
    else:
        if hint_family is not None and hint_family in index.keys and hint_family != "other":
            chosen, type_source = hint_family, "extract"
        elif dict_family is not None:
            chosen, type_source = dict_family, "dictionary"
        else:
            chosen, type_source = "other", "none"

    part_matches = [_match_single(part, index) for part in parts]
    compound_issues = [family for family in part_matches if family is not None and family != chosen]

    body_issues: list[str] = []
    if chosen not in _BODY_SCAN_EXCLUDED_PRIMARY_FAMILIES:
        body_issues = sorted(_presence_pattern_families_in_body(draft.text, index, exclude=chosen))

    issue_keys = tuple(dict.fromkeys([*compound_issues, *body_issues]))

    return replace(draft, clause_type=chosen, type_source=type_source, issue_keys=issue_keys)
