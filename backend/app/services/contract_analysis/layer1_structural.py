"""S2 Layer 1 — deterministic structural analysis (T-040; task 4.3).

Two checks, no LLM:
  - missing-clause: required clause types absent from the contract, reported
    once per clause *family* (``clause_type``) even when several required
    rule_keys in that family are all missing (``playbook_plan.md`` section
    5.2: "A required rule with no matching clause is a `missing` finding").
  - red-line: clause text matches a ``phrase`` or ``regex`` red line at rule,
    playbook or global scope (task 4.3 item 1). This replaces the old
    ``prohibited_terms`` substring loop, which had no scoping and no
    negation handling (``playbook_status.md`` section 5).

Red lines whose ``condition_type`` is ``parameter`` or ``semantic`` are not
evaluated here: ``parameter`` conditions need an extracted structured value
(``evaluator.zone_for_parameter`` handles that, fed by Layer 2 — task 4.4),
and ``semantic`` conditions need an LLM judgement. All 12 of the seeded
global red lines (``authority.yaml``) are ``semantic``, so — on today's seed
content — the global scope here matches nothing yet; the mechanism is in
place for any ``phrase``/``regex`` global red line added later.

Negation guard (task 4.3 item 2; hardened in task 1.10): a phrase or regex
match is discarded when a negation word ("not", "no", "nothing", "neither",
"never", "without", "cannot", "none", "nor", "exclude"/"excluding", or a
contraction like "n't") appears earlier in the same sentence, within 40
characters of the match, stopping at the nearest comma. This is what makes
"Nothing in this Agreement shall impose unlimited liability..." stop
matching a red line written as "unlimited liability" — see
``playbook_status.md`` section 5 for the four probe sentences this guards.

Task 1.10 additionally fixed three false suppressions the plain word-list
guard produced: benign idioms ("not later than", "no less than", "without
limitation", ...) are blanked out of the search window before it looks for
a negation word, since they are not negations themselves; the sentence
boundary no longer breaks on a decimal/section number like "6.1" or a
numbered-list prefix like "2." (only a real `.`/`!`/`?` followed by
whitespace, or a `;`/newline, ends a sentence); and a short leading heading
line ("No Waiver\n\n...") is stripped from the negation scope so it cannot
suppress the paragraph that follows it.

Assumption: clause.text is the verbatim contract slice [char_start:char_end].
If segmentation normalises whitespace the citation offsets will drift; verify
against real segmentation output before trusting char_start/char_end in T-044.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence

from app.schemas.playbook import RedLineResponse, ResolvedRule
from app.services.contract_analysis import match_text, regex_safety
from app.services.contract_analysis.models import AnalysisFlag, effective_clause_families

logger = logging.getLogger(__name__)

# Regex red lines are matched against at most this many leading characters of
# a clause, so a pathologically large clause can't turn an otherwise-safe
# pattern into a long scan (task 1.9 item 3).
MAX_REGEX_SCAN_CHARS = 20_000

# ---------------------------------------------------------------------------
# Negation guard (task 4.3 item 2; hardened in task 1.10)
# ---------------------------------------------------------------------------

_NEGATION_WORDS = (
    "not",
    "no",
    "nothing",
    "neither",
    "never",
    "without",
    "cannot",
    "none",
    "nor",
    "exclude",
    "excluding",
)
_NEGATION_WORD_RE = re.compile(r"\b(?:" + "|".join(_NEGATION_WORDS) + r")\b", re.IGNORECASE)
# "n't" (don't, can't, won't, ...) has no word boundary on its left (the
# preceding letter is a word character too), so it is matched separately.
_NEGATION_CONTRACTION_RE = re.compile(r"n't\b", re.IGNORECASE)
_NEGATION_GUARD_WINDOW = 40

# Idioms that contain a negation word but are not themselves negating the
# clause (task 1.10 item 2). Blanked out of the search window (same length,
# so this never shifts any offset) before the negation-word search runs.
# Sorted longest-first so "including without limitation" is blanked whole
# rather than leaving "without limitation" to match a second time.
_BENIGN_IDIOMS = (
    "not later than",
    "no later than",
    "no less than",
    "not less than",
    "no more than",
    "not more than",
    "not earlier than",
    "without limitation",
    "without prejudice",
    "including without limitation",
)
_BENIGN_IDIOM_RE = re.compile(
    "|".join(re.escape(p) for p in sorted(_BENIGN_IDIOMS, key=len, reverse=True)),
    re.IGNORECASE,
)

# A '.'/'!'/'?' only ends a sentence when followed by whitespace (or end of
# text); ';' and a newline always end one. A trailing '.'/'!'/'?' is also
# never a boundary when it caps a standalone digit/dot token such as "6.1"
# or a numbered-list prefix like "2." (``_is_sentence_boundary`` below).
_SENTENCE_BOUNDARY_CANDIDATE_RE = re.compile(r"[.!?;]|\n")
_SECTION_NUMBER_TOKEN_RE = re.compile(r"[0-9.]+$")

# A heading line ("No Waiver", "Section 5 — Confidentiality") is excluded
# from the negation search scope (task 1.10 item 5) only when it is short
# and contains no sentence punctuation of its own.
_HEADING_MAX_LEN = 60

# Red-line condition types this deterministic layer can evaluate without an
# LLM. ``parameter`` needs an extracted value (evaluator.py); ``semantic``
# needs a model judgement (Layer 2 / task 4.4).
_DETERMINISTIC_CONDITION_TYPES = frozenset({"phrase", "regex"})

# 'x' (VERBOSE) is deliberately absent: regex_safety.validate_pattern
# rejects it before a pattern ever reaches here (task 1.9).
_REGEX_FLAG_CHARS = {
    "i": re.IGNORECASE,
    "m": re.MULTILINE,
    "s": re.DOTALL,
}


def _is_sentence_boundary(text: str, pos: int) -> bool:
    """Is ``text[pos]`` (one of ``.``, ``!``, ``?``) a real sentence end?

    Requires whitespace (or end of text) immediately after; a period glued
    to the next character ("6.1", "$1.5M") is never a boundary. Even when
    followed by whitespace, a standalone digit/dot token right before the
    mark ("Section 2.", "clause 6.1.") is a section or list reference, not
    a sentence end.
    """
    after = text[pos + 1 : pos + 2]
    if after and not after.isspace():
        return False
    before = text[:pos]
    m = _SECTION_NUMBER_TOKEN_RE.search(before)
    if m:
        prev = before[m.start() - 1] if m.start() > 0 else ""
        if prev == "" or prev.isspace() or prev in "([":
            return False
    return True


def _hard_boundary_end(ch: str) -> bool:
    return ch == ";" or ch == "\n"


def _heading_end(text: str) -> int:
    """If *text* opens with a short, punctuation-free heading line followed
    by a blank line, return the offset just after that blank line; else 0.
    """
    newline_idx = text.find("\n")
    if newline_idx == -1:
        return 0
    first_line = text[:newline_idx]
    if not first_line.strip() or len(first_line) > _HEADING_MAX_LEN:
        return 0
    if any(ch in first_line for ch in ".!?;"):
        return 0
    blank = re.match(r"\n[ \t]*\n", text[newline_idx:])
    if not blank:
        return 0
    return newline_idx + blank.end()


def _sentence_start(text: str, pos: int) -> int:
    """Return the offset where the sentence containing *pos* begins.

    Scans for the last real sentence boundary before *pos* — a ``.``/``!``/
    ``?`` that passes ``_is_sentence_boundary``, or an unconditional ``;``/
    newline — and starts just after it (leading whitespace trimmed). With
    none, the sentence starts at 0 (further narrowed by ``_heading_end`` in
    ``negation_guard``).
    """
    start = 0
    for m in _SENTENCE_BOUNDARY_CANDIDATE_RE.finditer(text, 0, pos):
        ch = m.group()
        if _hard_boundary_end(ch) or _is_sentence_boundary(text, m.start()):
            start = m.end()
    while start < pos and text[start].isspace():
        start += 1
    return start


def _negation_present(window_text: str) -> bool:
    return bool(
        _NEGATION_WORD_RE.search(window_text) or _NEGATION_CONTRACTION_RE.search(window_text)
    )


def negation_guard(text: str, match_start: int, window: int = _NEGATION_GUARD_WINDOW) -> bool:
    """Should a match at *match_start* in *text* be discarded as negated?

    True when a negation word appears earlier in the same sentence, within
    *window* characters of the match and not past the nearest comma (task
    4.3 item 2; task 1.10 narrows the window, adds the comma stop, excludes
    a leading heading line from the scope, and blanks benign idioms — "not
    later than", "without limitation", ... — before searching).
    """
    sentence_start = _sentence_start(text, match_start)
    heading_end = _heading_end(text)
    if heading_end and sentence_start < heading_end:
        sentence_start = min(heading_end, match_start)

    window_start = max(sentence_start, match_start - window)
    preceding = text[window_start:match_start]
    comma_idx = preceding.rfind(",")
    if comma_idx != -1:
        preceding = preceding[comma_idx + 1 :]

    preceding = _BENIGN_IDIOM_RE.sub(lambda m: " " * len(m.group()), preceding)
    return _negation_present(preceding)


# ---------------------------------------------------------------------------
# Phrase / regex matching
# ---------------------------------------------------------------------------


def _compile_regex_flags(flag_letters: str) -> int:
    flags = 0
    for ch in flag_letters or "":
        flags |= _REGEX_FLAG_CHARS.get(ch, 0)
    return flags


def _find_red_line_matches(clause_text: str, red_line: RedLineResponse) -> list[re.Match]:
    """Every surviving (non-negated) match of *red_line* in *clause_text*.

    ``phrase`` conditions are ``{"any": [phrase, ...], "negation_guard": bool}``
    (default ``True``); ``regex`` conditions are
    ``{"pattern": <regex>, "flags": "<letters from imsx>"}`` and always run
    the guard, since the condition shape has no per-rule opt-out for it.
    """
    condition = red_line.condition or {}

    if red_line.condition_type == "phrase":
        phrases = [p for p in (condition.get("any") or []) if p]
        guard_enabled = condition.get("negation_guard", True)
        # Matched against the length-invariant matching view (task 1.10
        # item 1), so curly quotes, double spaces and line breaks inside a
        # phrase don't prevent a match; offsets are still valid in
        # ``clause_text`` because the view never changes string length.
        view = match_text.matching_view(clause_text)
        matches: list[re.Match] = []
        for phrase in phrases:
            pattern = match_text.phrase_pattern(phrase)
            for m in pattern.finditer(view):
                if guard_enabled and negation_guard(clause_text, m.start()):
                    continue
                matches.append(m)
        return matches

    if red_line.condition_type == "regex":
        pattern = condition.get("pattern")
        if not pattern:
            return []
        flag_letters = condition.get("flags", "")
        unsafe_reasons = regex_safety.validate_pattern(pattern, flag_letters)
        if unsafe_reasons:
            # Not silently dropped (task 1.9 item 2): logged so an unsafe
            # authored pattern is visible, not just invisibly inert. Full
            # needs_review flag plumbing depends on AnalysisFlag gaining that
            # field (task 1.0/4.1) — see this task's report to the owner.
            logger.warning(
                "layer1.regex_red_line_rejected",
                extra={
                    "red_line_id": str(red_line.id),
                    "red_line_key": red_line.key,
                    "reasons": unsafe_reasons,
                },
            )
            return []
        try:
            compiled = re.compile(pattern, _compile_regex_flags(flag_letters))
        except re.error:
            return []
        scan_text = clause_text[:MAX_REGEX_SCAN_CHARS]
        return [m for m in compiled.finditer(scan_text) if not negation_guard(scan_text, m.start())]

    # 'parameter' and 'semantic' conditions are not evaluated here.
    return []


def _normalise_families(
    resolved_rules: Mapping[str, ResolvedRule | Sequence[ResolvedRule]],
) -> dict[str, list[ResolvedRule]]:
    """Coerce *resolved_rules* to ``{clause_type: [every rule in that family]}``.

    The canonical input is one list per clause family (``service.analyze``
    builds it from every rule in ``resolved.rules``). A bare ``ResolvedRule``
    value (the old ``routing.rules_by_clause_type`` one-rule-per-family
    shape) is still accepted and treated as a one-rule family, so older
    callers and fixtures keep working.
    """
    families: dict[str, list[ResolvedRule]] = {}
    for clause_type, value in resolved_rules.items():
        if isinstance(value, (list, tuple)):
            families[clause_type] = list(value)
        else:
            families[clause_type] = [value]  # type: ignore[list-item]
    return families


def group_rules_by_clause_type(rules: Iterable[ResolvedRule]) -> dict[str, list[ResolvedRule]]:
    """Group *every* resolved rule by ``clause_type`` (one list per family),
    preserving input order (``resolved.rules`` is rule_key-sorted).

    Unlike ``routing.rules_by_clause_type``, nothing is collapsed: a family
    with several rule_keys keeps all of them, which is what both checks in
    this module need (task 4.3).
    """
    families: dict[str, list[ResolvedRule]] = {}
    for rule in rules:
        families.setdefault(rule.clause_type, []).append(rule)
    return families


def run_layer1(
    contract_id: uuid.UUID,
    clauses: list,
    resolved_rules: Mapping[str, ResolvedRule | Sequence[ResolvedRule]],
    playbook_red_lines: list[RedLineResponse] | None = None,
    global_red_lines: list[RedLineResponse] | None = None,
    unanchored_families: set[str] = frozenset(),
    synonyms_by_family: Mapping[str, Sequence[str]] | None = None,
    all_clauses: list | None = None,
    descendant_families_by_clause: Mapping[uuid.UUID, frozenset[str]] | None = None,
) -> list[AnalysisFlag]:
    """Run both structural checks and return the combined flag list.

    Args:
        contract_id:    UUID of the contract being analysed.
        clauses:        All level-1 Clause ORM objects for the contract --
                        the only ones ever matched against rule/red-line
                        text (task 5.1 / C4).
        resolved_rules: Clause-type-keyed map of *every* resolved rule in each
                        clause family (``group_rules_by_clause_type``). A
                        bare ``ResolvedRule`` per key is still accepted as a
                        one-rule family (see ``_normalise_families``). Every
                        rule's own rule-scope red lines are checked against
                        every clause of its family.
        playbook_red_lines: Red lines with ``scope == "playbook"``
                        (``playbook_repo.list_red_lines_for_playbook``). A
                        playbook's red lines apply only when that playbook
                        contributed at least one rule to this resolution;
                        when it did, they are checked against *every* clause
                        in the contract (a playbook-scope red line is not
                        tied to any one clause family). Optional.
        global_red_lines: Red lines with ``scope == "global"``
                        (``playbook_repo.list_global_red_lines``). Checked
                        against every clause regardless of clause type, since
                        a global red line applies document-wide. Optional.
        unanchored_families: Family keys a later ingest-warning signal (task
                        5.3) has flagged as plausibly present but not
                        confidently segmented. Treated the same as an
                        evidence-backed "other" clause by ``_check_missing``:
                        downgrades a would-be red ``missing`` to yellow
                        ``unverified_missing``. Empty until 5.3 fills it in.
        synonyms_by_family: Real ``clause_family.synonyms`` for each family
                        key, e.g. ``{"subprocessors": ["subcontractors",
                        "sub-processors", ...]}`` (pending_fixes.md #4).
                        Widens the "other" clause evidence check beyond the
                        bare family key, since several real synonyms share
                        no token with it. Optional — bare-key-only matching
                        when omitted, same as before this fix.
        all_clauses:    Task 5.1: every Clause for the contract regardless
                        of level, for the missing-clause presence check
                        (``_check_missing``) -- a family that only shows up
                        as a level>=2 child's ``clause_type``/``issue_keys``
                        still counts as present. Defaults to *clauses* when
                        omitted, so an existing caller that only has the
                        level-1 list keeps today's behaviour unchanged.
        descendant_families_by_clause: Task 5.1: ``{clause.id: {family,
                        ...}}`` from
                        ``service._descendant_families_by_top_clause`` --
                        every level>=2 descendant's own family, folded onto
                        its level-1 ancestor, for the red-line check too
                        (``_check_red_lines``). Safe because a level-1
                        clause's own text already contains every
                        descendant's text verbatim -- confirmed against
                        real segmenter output, see
                        ``models.effective_clause_families``'s docstring.
                        Optional; omitted behaves exactly as before this
                        task.

    Playbook- and global-scope hits are not attributed to any rule
    (``matched_rule_id``/``rule_key`` are ``None``); ``red_line_id`` and
    ``detail["red_line_scope"]`` identify them, the same shape
    ``layer2_content._global_red_line_flags`` uses for semantic ones.
    """
    families = _normalise_families(resolved_rules)
    flags: list[AnalysisFlag] = []
    flags.extend(
        _check_missing(
            contract_id,
            families,
            clauses,
            unanchored_families,
            synonyms_by_family,
            all_clauses=all_clauses,
        )
    )
    flags.extend(
        _check_red_lines(
            contract_id,
            clauses,
            families,
            playbook_red_lines,
            global_red_lines,
            descendant_families_by_clause=descendant_families_by_clause,
        )
    )
    return flags


def rule_scope_red_line_hits(
    flags: Iterable[AnalysisFlag],
) -> dict[tuple[uuid.UUID, uuid.UUID], set[uuid.UUID]]:
    """``{(clause_id, rule_id): {red_line_id, ...}}`` for every rule-scope
    red-line flag Layer 1 produced.

    This is the Layer 1 -> Layer 2 join (``layer2_content.run_layer2``'s
    ``layer1_red_line_hits``): a clause+rule pair already decided red here
    is folded into the evaluator's ``matched_red_lines`` there, so Layer 2
    does not emit a second, possibly contradictory, flag for the same pair.
    Playbook/global-scope hits carry no rule and are deliberately excluded:
    they do not decide any one rule's zone.
    """
    hits: dict[tuple[uuid.UUID, uuid.UUID], set[uuid.UUID]] = {}
    for f in flags:
        if (
            f.flag_type != "prohibited"
            or f.clause_id is None
            or f.matched_rule_id is None
            or f.red_line_id is None
            or (f.detail or {}).get("red_line_scope") != "rule"
        ):
            continue
        hits.setdefault((f.clause_id, f.matched_rule_id), set()).add(f.red_line_id)
    return hits


# ---------------------------------------------------------------------------
# Missing-clause check
# ---------------------------------------------------------------------------


def _family_token_set(clause_type: str) -> set[str]:
    """Split a ``clause_family.key`` like ``data_transfers`` into the bare
    word tokens (``{"data", "transfers"}``) checked against an unclassified
    clause's heading/text (task 2.5 fallback evidence check).
    """
    return {tok for tok in clause_type.replace("_", " ").split() if tok}


def _synonym_token_set(synonym: str) -> set[str]:
    """Tokenize one ``clause_family.synonyms`` phrase the same way
    ``_family_token_set`` tokenizes a bare key — splitting on whitespace,
    underscore and hyphen so a phrase like ``"sub-processors"`` or
    ``"no-hire"`` still yields word tokens, not one hyphenated blob.
    """
    return {tok for tok in re.split(r"[\s_-]+", synonym.lower()) if tok}


def _family_evidence_token_sets(clause_type: str, synonyms: Iterable[str] = ()) -> list[set[str]]:
    """Every token set that counts as evidence *clause_type* is present:
    the bare key's own words, plus each real ``clause_family.synonym``
    phrase's words (pending_fixes.md #4).

    Before this, the fallback checked only the bare key — e.g.
    ``subprocessors`` tokenizes to ``{"subprocessors"}``, which shares no
    token with that family's real synonym ``"subcontractors"``, so a
    clause titled "Use of Subcontractors" was never recognised as evidence
    and the family was wrongly graded hard-red ``missing`` instead of the
    safer yellow ``unverified_missing``. *synonyms* defaults to empty (no
    DB access, same bare-key-only behaviour as before) for any caller that
    doesn't have them wired in yet.
    """
    sets = [_family_token_set(clause_type)]
    sets.extend(_synonym_token_set(syn) for syn in synonyms)
    return [s for s in sets if s]


def _matches_any_token_set(haystack: str, token_sets: list[set[str]]) -> bool:
    return any(all(tok in haystack for tok in tokens) for tokens in token_sets)


def unanchored_families_from_warnings(
    warnings: Iterable[str],
    candidate_families: Iterable[str],
    synonyms_by_family: Mapping[str, Sequence[str]] | None = None,
) -> set[str]:
    """Task 5.3: map Document Processing's ingest warnings to clause-family
    keys for ``run_layer1``'s ``unanchored_families`` hook.

    The plan assumed a structured ``{code, section_number, family}``
    warning shape; the real ``ingest_run.warnings`` are plain strings
    (``app/services/document_processing/sections.py::_anchor_hints``):
    ``f"section_not_anchored:{section_number} {title}"``. There is no
    ``family`` field to read, so this reuses the same token-containment
    check ``_other_clause_evidences_family`` uses against an unclassified
    clause's own heading/text — now including real synonyms, not just the
    bare family key (pending_fixes.md #4) — against the warning's
    free-text label instead, for every family this contract's resolved
    rules actually cover (*candidate_families*). *synonyms_by_family* is
    optional and defaults to bare-key-only matching when omitted.
    """
    labels = [
        w.removeprefix("section_not_anchored:").lower()
        for w in warnings
        if w.startswith("section_not_anchored:")
    ]
    if not labels:
        return set()
    synonyms_by_family = synonyms_by_family or {}
    matched: set[str] = set()
    for family in candidate_families:
        token_sets = _family_evidence_token_sets(family, synonyms_by_family.get(family, ()))
        if token_sets and any(_matches_any_token_set(label, token_sets) for label in labels):
            matched.add(family)
    return matched


def _other_clause_evidences_family(
    clause: object, clause_type: str, synonyms: Iterable[str] = ()
) -> bool:
    """True if an unclassified ("other", ``type_source == "none"``) clause's
    heading or text plausibly belongs to *clause_type*.

    ``document_processing.clause_typing.type_clause`` already tried every
    synonym in the ``clause_family`` dictionary against this clause's title
    and found nothing — that dictionary isn't reachable from here (it needs
    an ``AsyncSession``, Layer 1 is synchronous and deliberately has no DB
    access). This is a *cheaper, independent* fallback signal on top of
    that: a token-containment match of the family key's own words, or any
    real synonym the caller passes in (pending_fixes.md #4 — ``service.py``
    now fetches the real ``clause_family.synonyms`` and threads them
    through, rather than this function only ever seeing the bare key), hit
    against the clause's heading or text. It exists only so a required
    family is never silently red-flagged "missing" when the contract
    plainly has a same-named (or synonymously named) section that
    classification simply didn't resolve — see ``_check_missing``.
    """
    token_sets = _family_evidence_token_sets(clause_type, synonyms)
    if not token_sets:
        return False
    haystack = " ".join(
        filter(None, (getattr(clause, "title", None), getattr(clause, "heading_text", None)))
    )
    if not haystack:
        haystack = getattr(clause, "text", "") or ""
    haystack = haystack.lower()
    return _matches_any_token_set(haystack, token_sets)


def _check_missing(
    contract_id: uuid.UUID,
    families: dict[str, list[ResolvedRule]],
    clauses: list,
    unanchored_families: set[str] = frozenset(),
    synonyms_by_family: Mapping[str, Sequence[str]] | None = None,
    *,
    all_clauses: list | None = None,
) -> list[AnalysisFlag]:
    """Flag required clause families that are absent from the contract.

    A family is reported at most once (task 4.3 item 3), and only when it
    has at least one required rule and *none* of its rules is matched by a
    clause. Every rule in a family shares its ``clause_type``, so "no
    clause of that type is present" is exactly "all of its required rules
    are unmatched". The flag is attributed to the family's first required
    rule (rule_key order); every required rule_key is listed in
    ``detail["required_rule_keys"]``.

    Before this fix only the family's *first* rule (by rule_key) was seen,
    so a family whose first rule was optional but whose later rules were
    required was never reported missing at all.

    Task 2.5 (graded by evidence): a family absent from ``present_types``
    is still red ``missing`` by default, but downgrades to yellow
    ``unverified_missing`` when either (a) an unclassified clause
    (``clause_type == "other"``, i.e. ``type_source == "none"`` —
    ``clause_typing.type_clause`` sets both together) plausibly names this
    family in its heading/text (``_other_clause_evidences_family``), or (b)
    the family key is in *unanchored_families*, a hook a later task (5.3)
    fills from structured Document Processing ingest warnings. Either way
    this is "we aren't sure it's really missing", not "it's compliant" —
    the clause still needs a human look, just not at red severity.

    Task 5.1: ``present_types`` is every family any clause -- at any level,
    via *all_clauses* -- carries as its primary ``clause_type`` or lists on
    ``issue_keys`` (``effective_clause_families``), not just the level-1
    list's primary types. A family that only shows up as a compound
    heading's secondary family, or only as a level>=2 child's type, still
    genuinely proves the family is present in the document (whether or not
    ``_check_red_lines`` also matches that family's rules against the
    clause's text -- see ``models.effective_clause_families``'s docstring
    for that separate question).
    """
    all_clauses = all_clauses if all_clauses is not None else clauses
    present_types: set[str] = set()
    for c in all_clauses:
        present_types |= effective_clause_families(c)
    other_clauses = [c for c in clauses if getattr(c, "clause_type", None) == "other"]
    synonyms_by_family = synonyms_by_family or {}
    flags: list[AnalysisFlag] = []
    for clause_type, family in families.items():
        if clause_type in present_types:
            continue
        required = [r for r in family if r.required]
        if not required:
            continue
        rule = required[0]
        synonyms = synonyms_by_family.get(clause_type, ())
        unverified = clause_type in unanchored_families or any(
            _other_clause_evidences_family(c, clause_type, synonyms) for c in other_clauses
        )
        detail: dict[str, object] = {
            "playbook_rule_id": str(rule.id),
            "required_rule_keys": [r.rule_key for r in required],
        }
        if unverified:
            detail["reason"] = "no_classified_clause"
        flags.append(
            AnalysisFlag(
                contract_id=contract_id,
                flag_type="unverified_missing" if unverified else "missing",
                severity="medium" if unverified else "high",
                source="deterministic",
                clause_type=clause_type,
                clause_id=None,
                char_start=None,
                char_end=None,
                detail=detail,
                matched_rule_id=rule.id,
                rule_key=rule.rule_key,
                zone="yellow" if unverified else "red",
            )
        )
    return flags


# ---------------------------------------------------------------------------
# Red-line check (rule / playbook / global scope)
# ---------------------------------------------------------------------------


def _red_line_flag(
    contract_id: uuid.UUID,
    clause: object,
    red_line: RedLineResponse,
    scope: str,
    matches: list[re.Match],
    rule: ResolvedRule | None,
) -> AnalysisFlag:
    """One flag for every match of *red_line* against *clause* (task 1.1 /
    X0): previously this built one flag per ``re.Match``, which meant two
    occurrences of the same red line in one clause produced two rows with
    the same ``(analysis_run_id, clause_key, rule_key, red_line_id)`` --
    exactly the collision ``uq_flag_run_dedup_key`` (migration M1) now
    forbids. The first match's offsets/text stay the flag's own
    ``char_start``/``char_end``/``matched_text`` for backward compatibility;
    every match (including the first) is also recorded in
    ``detail["spans"]`` when there is more than one, so no occurrence is
    lost.
    """
    text = clause.text  # type: ignore[attr-defined]
    char_start = clause.char_start  # type: ignore[attr-defined]
    first = matches[0]
    detail: dict[str, object] = {
        "red_line_key": red_line.key,
        "red_line_scope": scope,
        "action": red_line.action,
        "matched_text": text[first.start() : first.end()],
        "clause_excerpt": text[max(0, first.start() - 50) : first.end() + 50],
    }
    if len(matches) > 1:
        detail["spans"] = [
            {
                "char_start": char_start + m.start(),
                "char_end": char_start + m.end(),
                "matched_text": text[m.start() : m.end()],
            }
            for m in matches
        ]
    return AnalysisFlag(
        contract_id=contract_id,
        flag_type="prohibited",
        severity="high",
        source="deterministic",
        clause_type=clause.clause_type,  # type: ignore[attr-defined]
        clause_id=clause.id,  # type: ignore[attr-defined]
        char_start=char_start + first.start(),
        char_end=char_start + first.end(),
        detail=detail,
        matched_rule_id=rule.id if rule is not None else None,
        rule_key=rule.rule_key if rule is not None else None,
        zone="red",
        red_line_id=red_line.id,
    )


def _check_red_lines(
    contract_id: uuid.UUID,
    clauses: list,
    families: dict[str, list[ResolvedRule]],
    playbook_red_lines: list[RedLineResponse] | None,
    global_red_lines: list[RedLineResponse] | None,
    descendant_families_by_clause: Mapping[uuid.UUID, frozenset[str]] | None = None,
) -> list[AnalysisFlag]:
    """Flag every surviving phrase/regex red-line match, at every scope.

    - Rule scope: every rule in the clause's family, each with its own red
      lines; a hit is attributed to the rule that owns the red line.
    - Playbook scope: red lines of any playbook that contributed a rule to
      this resolution, checked against every clause; unattributed to a rule.
    - Global scope: checked against every clause; unattributed to a rule.

    A red line object reachable through more than one path (e.g. the same
    row passed in twice) is only evaluated once per clause.

    Task 5.1: rule-scope red lines come from every family in the clause's
    effective family set -- ``clause_type``, any secondary family on
    ``issue_keys``, and any family a level>=2 descendant carries via
    *descendant_families_by_clause* -- not just ``clause_type``. All three
    are checked against this one clause's text, since it is genuinely the
    same text in every case (``effective_clause_families``).
    """
    contributing_playbooks = {
        r.source_playbook_id for family in families.values() for r in family
    }
    scope_wide: list[tuple[str, RedLineResponse]] = []
    for rl in playbook_red_lines or []:
        if (
            rl.scope == "playbook"
            and rl.playbook_id is not None
            and rl.playbook_id in contributing_playbooks
            and rl.condition_type in _DETERMINISTIC_CONDITION_TYPES
        ):
            scope_wide.append(("playbook", rl))
    for rl in global_red_lines or []:
        if rl.scope == "global" and rl.condition_type in _DETERMINISTIC_CONDITION_TYPES:
            scope_wide.append(("global", rl))

    descendant_families_by_clause = descendant_families_by_clause or {}
    flags: list[AnalysisFlag] = []
    for clause in clauses:
        seen: set[object] = set()

        effective = effective_clause_families(
            clause, descendant_families_by_clause.get(clause.id, frozenset())
        )
        clause_rules = [rule for fam in effective for rule in families.get(fam, [])]
        for rule in clause_rules:
            for red_line in rule.red_lines:
                if red_line.condition_type not in _DETERMINISTIC_CONDITION_TYPES:
                    continue
                if red_line.id in seen:
                    continue
                seen.add(red_line.id)
                matches = _find_red_line_matches(clause.text, red_line)
                if matches:
                    flags.append(
                        _red_line_flag(contract_id, clause, red_line, "rule", matches, rule)
                    )

        for scope, red_line in scope_wide:
            if red_line.id in seen:
                continue
            seen.add(red_line.id)
            matches = _find_red_line_matches(clause.text, red_line)
            if matches:
                flags.append(_red_line_flag(contract_id, clause, red_line, scope, matches, None))
    return flags


# Public alias (task 8.1 / U5): other pillars need the red-line matcher
# without importing a name that looks private.
find_red_line_matches = _find_red_line_matches
