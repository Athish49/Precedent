"""Pure functions for N10 (plan §B4): locate the deepest clause-tree node
whose own ``[char_start, char_end]`` span fully contains a flag's span, and
splice that node's generated replacement text back into the full level-1
clause text the rest of the pipeline persists against.

``Clause`` rows form a ``parent_id`` tree -- a document can have level-1
clauses with level-2/3+ children nested under them, every level carrying
its own whole-contract ``char_start``/``char_end`` offsets. Flags (Contract
Analysis) also carry whole-contract offsets. ``redline.clause_id`` must
always stay the level-1 clause a flag belongs to (what the redline
"belongs to" never changes) -- these functions only decide which node's
*text* is sent to the LLM for generating/rewriting, and where its reply
gets spliced back into the level-1 text, never what the redline is
attached to.

A flat clause tree (no clause anywhere with a ``parent_id`` set -- true of
some synthetic/seed test fixtures) makes every call here a no-op, since
there is no child to walk down into. Real ingested documents with inline
sub-items (e.g. "2(a)", "10(b)") do get genuine ``parent_id`` trees via
``document_processing/sections.py``'s own child-clause creation, and this
module's walk is a live, reachable path on those documents today, not a
future-only feature.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class TargetClause:
    """A plain snapshot of the clause-tree node chosen as the generation
    target -- never the ORM row itself, mirroring this pipeline's existing
    worker-thread-safe snapshot pattern (``generate._LLMPrepared``'s own
    docstring: phase 2 never touches a live ORM/session object).
    """

    id: uuid.UUID
    text: str
    char_start: int | None
    char_end: int | None


def _snapshot(clause: Any) -> TargetClause:
    # getattr, not plain attribute access: a caller's own clause stand-in
    # (a test double built before this task existed, with no reason to set
    # char_end -- `Clause.char_end` is NOT NULL on every real row) must
    # never raise just because this function was asked to describe it as
    # a (non-nested) target. Every real `Clause` row always has these set.
    return TargetClause(
        id=clause.id,
        text=clause.text,
        char_start=getattr(clause, "char_start", None),
        char_end=getattr(clause, "char_end", None),
    )


def find_target_clause(
    level1_clause: Any,
    all_clauses: list[Any],
    flag_char_start: int | None,
    flag_char_end: int | None,
) -> TargetClause:
    """Walk *level1_clause*'s ``parent_id`` subtree (within *all_clauses*,
    the contract's full ``level="all"`` clause set) down to the deepest
    descendant whose own span fully contains
    ``[flag_char_start, flag_char_end]``.

    At each level, among the current node's direct children, only a child
    whose own ``[char_start, char_end]`` fully contains the flag's span is
    a candidate to descend into:

    - Exactly one such child: descend into it and repeat.
    - Zero: the current node (``level1_clause`` itself, on the first
      iteration, or whichever ancestor the walk already reached) is
      already the deepest fully-containing node -- stop.
    - More than one: the flag's span crosses two (or more) children,
      fully contained by neither. Picking either one would silently drop
      part of the flagged span from what the model is shown, so the
      fail-safe direction (plan §0 item 10) is to stop here and use the
      current node (the smallest common ancestor that *does* fully
      contain the span) instead of guessing which child -- this is the
      plan's own "a span across two children uses the parent".

    Missing flag offsets (``None`` -- a flag with no anchored span at all)
    return *level1_clause* unchanged; there is nothing to rebase against.

    This never reads ``level1_clause``'s own ``char_start``/``char_end``
    except inside ``_snapshot`` on the way out -- there is nothing to
    check them against until a candidate child shows up, so a clause tree
    with no ``parent_id`` set anywhere (today's seed data) returns
    ``level1_clause`` straight back without touching its span at all.
    """
    if flag_char_start is None or flag_char_end is None:
        return _snapshot(level1_clause)

    children_by_parent: dict[Any, list[Any]] = {}
    for clause in all_clauses:
        parent_id = getattr(clause, "parent_id", None)
        if parent_id is not None:
            children_by_parent.setdefault(parent_id, []).append(clause)

    current = level1_clause
    while True:
        children = children_by_parent.get(current.id, [])
        containing = [
            child
            for child in children
            if child.char_start <= flag_char_start and flag_char_end <= child.char_end
        ]
        if len(containing) == 1:
            current = containing[0]
            continue
        return _snapshot(current)


def splice_replacement(
    level1_text: str,
    level1_char_start: int,
    target_char_start: int,
    target_char_end: int,
    target_replacement_text: str,
) -> str:
    """Splice *target_replacement_text* -- generated against only the
    target clause's own span -- back into *level1_text* at that span's
    position, producing the full level-1-clause-scoped text the rest of
    the pipeline expects (``redline.replacement_text``, unchanged from
    before this task).

    Raises ``ValueError`` on an out-of-range span rather than silently
    producing a corrupted splice. A caller only ever reaches this with a
    span ``find_target_clause`` itself derived from walking this same
    clause tree, so an out-of-range span here means stale/inconsistent
    data, not a normal input to paper over (plan §0 item 10: fail safe,
    never guess).

    Trailing-separator reattachment (sections.py's own child-span
    convention -- a non-last child's ``char_end`` runs up to its NEXT
    SIBLING's own ``char_start``, so the ORIGINAL span this function
    splices out always carries that trailing whitespace/separator as
    part of its own text, e.g. the ``"\\n\\n"`` between ``"(a) A."`` and
    ``"(b) B."``): before splicing, this function reads that trailing
    whitespace straight back off ``level1_text[start:end]`` -- never off
    *target_replacement_text* -- and, if there is any, always reattaches
    it after *target_replacement_text*'s own trailing whitespace is
    stripped first. This is unconditional in both directions: a
    replacement that already reproduced the separator never ends up
    doubled (its own trailing whitespace is discarded before the real
    one is reattached), and a replacement that dropped the separator
    entirely (the bug this fixes -- gluing ``"...Rewritten A."``
    straight onto ``"(b) B."`` with nothing in between) always gets it
    back. When the original span has no trailing whitespace at all (the
    last child of the last section, with nothing left after it, or any
    span that simply doesn't end in whitespace) this is a no-op and
    *target_replacement_text* is spliced in exactly as given -- including
    when it is blank/empty, which is left untouched either way (an empty
    string "rstrip-and-append-a-separator" would otherwise manufacture a
    bare trailing separator with no content in front of it).
    """
    start = target_char_start - level1_char_start
    end = target_char_end - level1_char_start
    if not (0 <= start <= end <= len(level1_text)):
        raise ValueError(
            f"target span [{start}, {end}) does not fit level-1 clause text "
            f"of length {len(level1_text)}"
        )
    original = level1_text[start:end]
    separator = original[len(original.rstrip()) :]
    if separator and target_replacement_text.strip():
        target_replacement_text = target_replacement_text.rstrip() + separator
    return level1_text[:start] + target_replacement_text + level1_text[end:]


# ---------------------------------------------------------------------------
# Heading repair (upstream fix for the DOCX-export heading/numbering bug:
# a full-clause rewrite whose generated `replacement_text` drops the
# clause's own heading/number makes the export delete the heading paragraph
# and replace it with unlabeled body text, shifting/losing the clause's
# auto-number. `Clause.heading_text` is always a literal prefix of
# `Clause.text` for a level-1 clause that has one (see `sections.py`), so
# the repair below only ever has to compare against that one known-good
# prefix -- never re-derive a heading from scratch.
# ---------------------------------------------------------------------------

# A leading clause/section number, e.g. "5." / "5.2" / "5.2)" / "5.2-" /
# "Article 5." / "Section 5.2", at the start of `heading_text` -- stripped
# off to recover the "bare title" a model sometimes writes back without
# its number (case 2 below), and also stripped off a candidate *new_text*
# that merely repeats the clause's own number with no title at all (see
# `_classify_heading` below). Mirrors the number shapes `sections.py`'s
# own fallback/anchor detectors already use
# (`_NO_NUMBER_FALLBACK_RE`/`_NUMERIC_EXT_RE`/`_build_anchor_regex`'s own
# optional "article|section" prefix), not a new convention.
_NUMBER_PREFIX_RE = re.compile(
    r"^\s*(?:(?:article|section)\s+)?\d+(?:\.\d+)*[.\-):]*\s*", re.IGNORECASE
)

# A sub-clause's own opener -- "5.1 ...", "5.1. ...", "(a) ...", "(iv) ...".
# When `new_text` starts with one of these, it is not a rewritten TOP-LEVEL
# heading at all (deliberate or otherwise) -- it is straight into the
# clause's own existing sub-structure, with the level-1 heading simply
# missing. Checked before the bare-title/heading-shaped classifiers below
# so "5.1 Uptime. ..." is never mistaken for a changed heading "5.1
# Uptime" -- it is routed straight to the restore branch (case 4).
_SUBCLAUSE_OPENER_RE = re.compile(
    r"^\s*(?:\d+(?:\.\d+)+[.\-):]*\s|\([a-zA-Z]{1,3}\)\s*|\([ivxlcdmIVXLCDM]{1,6}\)\s*)"
)

# Like `_SUBCLAUSE_OPENER_RE`, but for `_heading_boundary_ok`'s own
# bare-space fallback -- deliberately NARROWER: a short ALL-CAPS
# parenthetical like "(SLA)" is an acronym, not a sub-clause marker, so
# the alpha form here is lowercase-only (while Roman numerals, which
# are conventionally upper OR lower case in real documents, stay
# case-insensitive).
_PLAIN_SUBCLAUSE_OPENER_RE = re.compile(
    r"^(?:\d+(?:\.\d+)+[.\-):]*\s|\([a-z]{1,3}\)\s*|\([ivxlcdmIVXLCDM]{1,6}\)\s*)"
)

# A blank-line paragraph break, or a sentence-ending terminator followed by
# whitespace -- either marks the end of a candidate "first line"/"run-in
# title" when deciding whether `new_text` starts with something
# heading-shaped (case 3) or is the start of an ordinary sentence (not a
# heading at all).
_PARA_BREAK_RE = re.compile(r"\n\s*\n")
_SENTENCE_END_RE = re.compile(r"[.!?:]\s")

# Words ignored when deciding whether a candidate run-in title is
# "Title Case" (every significant word capitalised) -- common
# prepositions/articles/conjunctions a real heading legitimately leaves
# lowercase (e.g. "Term and Renewal", "Limitation of Liability").
_TITLE_CASE_STOPWORDS = {
    "a", "an", "the", "and", "or", "of", "to", "in", "on", "for",
    "with", "by", "at", "as", "vs", "&", "-", "–", "—",
}  # fmt: skip

_STRIP_PUNCT = ".,:;!?\"'“”‘’()[]"

# Defense-in-depth veto for case 3, alongside the title-case/all-caps
# checks: a run of words containing one of these, even if every word
# happens to be capitalised (e.g. a contract drafted in Boilerplate
# Caps), reads as a clause of operative text, not a title.
_SENTENCE_VERB_RE = re.compile(
    r"\b(?:shall|will|may|must|is|are|was|were|has|have|had|can|could|"
    r"should|would|does|do|did)\b",
    re.IGNORECASE,
)


def _is_all_caps(text: str) -> bool:
    """Mirrors `sections.py`'s own ALL-CAPS heuristic: true when *text*
    has at least one letter and every letter in it is uppercase. Used to
    veto long ALL-CAPS boilerplate ("IN NO EVENT SHALL ... DAMAGES.") from
    being mistaken for a deliberately-rewritten Title Case heading -- an
    all-uppercase word is trivially "every letter uppercase" but is not
    evidence of a *title*, it is evidence of shouting."""
    letters = [c for c in text if c.isalpha()]
    return bool(letters) and all(c.isupper() for c in letters)


def _is_title_case(words: list[str]) -> bool:
    """Positive evidence a short run of words looks like a heading's own
    title, rather than absence-of-a-verb (too easy to fool -- "Supplier
    retains all rights" has no verb from any fixed blacklist either, but
    is plainly a sentence, not a title). Every word that isn't a common
    lowercase-in-titles stopword must start with an uppercase letter."""
    significant = [w for w in words if w.lower().strip(_STRIP_PUNCT) not in _TITLE_CASE_STOPWORDS]
    if not significant:
        return False
    for word in significant:
        core = word.strip(_STRIP_PUNCT)
        if not core:
            continue
        if not core[0].isupper():
            return False
    return True


def _looks_heading_shaped(text: str) -> bool:
    """Case 3's own test: does *text* start with something that is
    positively heading-shaped, as opposed to merely "short and ending
    somewhere"? Two genuine shapes, mirroring the two real separator
    styles this module's own module docstring describes:

    - **Own-paragraph form**: a run of <= 12 words, with no sentence-
      ending punctuation of its own, immediately followed by a paragraph
      break (``"\\n\\n"``) and then more text. A heading line never
      contains a mid-sentence period; requiring the paragraph break
      itself (not just "ends somewhere within 12 words") is what tells
      "This Agreement commences on the Effective Date.\\n\\n(nothing
      after)" (a single full sentence, not a heading) apart from "Uptime
      Commitments\\n\\nSupplier shall ..." (a genuine heading line).
    - **Run-in form**: a run of <= 12 words up to the first sentence
      terminator, which is Title Case (``_is_title_case``) -- NOT merely
      "has no verb from a fixed list", which "Supplier retains all
      rights in the Software." or '"Affiliate" means any entity ...'
      would also pass -- AND the text immediately after the terminator
      starts with something that looks like the start of a new sentence
      (a capital letter, a quote, a digit, or "("), not a lowercase
      word continuing the same sentence (ruling out "Acme Inc. shall
      provide the Services." -- "Inc." reads as an abbreviation, not a
      heading's own terminator, because what follows is lowercase).
    """
    para = _PARA_BREAK_RE.search(text)
    if para is not None and para.start() > 0:
        candidate = text[: para.start()]
        after_break = text[para.end() :]
        trailing = candidate.rstrip()[-1:]
        words = candidate.split()
        if (
            not any(ch in candidate for ch in ".!?:")
            and trailing not in ",;-–—"
            and words
            and len(words) <= 12
            and after_break.strip()
            and not (_is_all_caps(candidate) and len(words) > 8)
            and not _SENTENCE_VERB_RE.search(candidate)
        ):
            return True
        # Own-paragraph shape didn't hold (internal punctuation, dangling
        # comma/dash, nothing after the break, ALL-CAPS boilerplate, or an
        # operative verb) -- fall through and try the run-in shape on the
        # whole text instead of assuming "not heading-shaped": a genuine
        # run-in heading ("Uptime Commitments. Supplier shall ...") can
        # legitimately be followed by its own later paragraph break too.

    sentence = _SENTENCE_END_RE.search(text)
    if sentence is None:
        return False
    candidate = text[: sentence.start()]
    words = candidate.split()
    if not words or len(words) > 12:
        return False
    if _is_all_caps(candidate) and len(words) > 8:
        return False
    if _SENTENCE_VERB_RE.search(candidate):
        return False
    if not _is_title_case(words):
        return False
    # `.lstrip()`: `_SENTENCE_END_RE` only consumes ONE whitespace char
    # after the terminator, so a run-in heading immediately followed by
    # its own paragraph break ("Uptime Commitments.\n\nSupplier
    # shall...") would otherwise leave a leading "\n" in `after`, which
    # is neither upper/digit/quote/"(" -- a false negative, not evidence
    # of a lowercase sentence continuation.
    after = text[sentence.end() :].lstrip()
    if not after:
        return True
    first = after[0]
    return first.isupper() or first.isdigit() or first in "\"'“‘("


def _derive_separator(heading_text: str, old_full_text: str) -> str:
    """The exact run of whitespace/connector-punctuation `old_full_text`
    itself uses right after its own `heading_text`, e.g. ``"\\n\\n"`` for
    a heading that is its own paragraph, ``". "`` for a run-in heading --
    never hardcoded, always read back off the real clause so this works on
    whatever separator shape a given document actually uses.
    """
    after = old_full_text[len(heading_text) :]
    # Deliberately narrow -- whitespace plus at most one connecting
    # terminator (including an en/em dash, as a heading/body divider),
    # never a run of arbitrary non-alnum characters: the body right after
    # a heading can legitimately start with its own punctuation (e.g. a
    # sub-clause's own "(a) ..."/"(iv) ..." opener), which must stay part
    # of the body, not get folded into "the separator". `\W*` would
    # swallow a leading "(" or '"' from the body.
    if heading_text and heading_text[-1:].isspace():
        # `heading_text` itself already carries its own trailing
        # whitespace (e.g. a bare numbered heading like "5. ") -- don't
        # also add a derived separator on top of it, or a restore would
        # produce a double space.
        return ""
    match = re.match(r"^[ \t\n\r]*[.:;\-–—]?[ \t\n\r]*", after)
    separator = match.group(0) if match is not None else ""
    return separator or " "


def _bare_title_repair(heading_text: str, candidate: str) -> str | None:
    """Case 2: *candidate* starts with `heading_text` minus its own
    leading clause number (the model wrote the bare title but dropped the
    number) -- immediately followed by end-of-string or a paragraph/
    sentence terminator, never mid-word (so "Term" never matches inside
    "Termination ..."), and never matched against ordinary body prose that
    merely happens to start with the same word(s) as the title followed by
    a plain space (the terminator requirement, not just a word boundary,
    is what tells "Payment. Supplier shall ..." -- a genuine run-in
    heading -- apart from "Payment shall be due ..." -- an ordinary
    sentence that starts with the same word). Returns the repaired text
    (number restored) or ``None`` when this case does not apply.
    """
    bare = _NUMBER_PREFIX_RE.sub("", heading_text, count=1).strip().rstrip(".:;")
    if not bare or len(candidate) < len(bare):
        return None
    if candidate[: len(bare)].lower() != bare.lower():
        return None
    boundary = candidate[len(bare) : len(bare) + 1]
    if boundary != "" and boundary not in ".:;\n":
        return None
    # When `heading_text` itself already ends with ITS OWN terminator
    # (the run-in shape, e.g. "5. Service Levels."), that one character
    # is already supplied by `heading_text` -- any terminator `boundary`
    # itself names is consumed here so the two are never both kept
    # ("...Levels.: " would otherwise result from a body that used ":"
    # where the heading itself used ".").
    skip = len(bare)
    if boundary in ".:;" and heading_text.rstrip()[-1:] in ".:;":
        skip += 1
    return heading_text + candidate[skip:]


def _heading_boundary_ok(heading_text: str, old_full_text: str, rest: str) -> bool:
    """Is *rest* (whatever immediately follows a literal `heading_text`
    match at the start of some text) real evidence that the match IS the
    clause's own heading, rather than a coincidental literal prefix (e.g.
    heading_text ``"Payment"`` is a literal prefix of the ordinary
    sentence ``"Payment shall be due ..."``, with nothing structural
    about the boundary at all)? End-of-string, a newline, or one of
    ``.:;`` always counts -- as does `heading_text` itself already ending
    with its own terminator (``.:;``), the run-in shape where the
    separator after it is legitimately just a space.

    Otherwise, fall back to the real separator `old_full_text` itself
    uses right after this heading (`_derive_separator`): a dash/newline
    separator (``" - "``, ``"\\n\\n"``) must be matched verbatim, since
    its own punctuation is real structure, not coincidence. A plain-
    whitespace separator with no punctuation of its own is the weakest
    evidence, checked in order:

    1. *rest* starts with a plain numeric or lowercase-letter/Roman-
       numeral sub-clause opener (``"5.1 ..."``, ``"(a) ..."``,
       ``"(iv) ..."``) -- real substructure, not a coincidence, but NOT
       a short ALL-CAPS parenthetical like ``"(SLA)"`` (an acronym, not
       a sub-clause marker).
    2. The very next word in *rest* matches the real next word in
       `old_full_text` (i.e. *rest* literally reproduces the clause's
       own existing shape) -- UNLESS *rest* itself looks heading-shaped
       while the clause's own real continuation does not (a coincidental
       word match followed by what looks like an appended subtitle is
       not reproduction of the clause's real shape).
    3. Otherwise: only an unambiguous new-sentence start
       (`_UNAMBIGUOUS_NEW_SENTENCE_START_RE` -- upper-case letter,
       digit, quote, or ``"("``) that is ALSO not itself heading-shaped
       counts -- whether or not `heading_text` carries its own number. A
       lowercase next word, or one that merely reads as a continuation,
       is never accepted on the number alone -- that shape ("6.
       Confidentiality shall be...") reads as ordinary prose directly
       describing the clause's own subject, not evidence the heading
       survived.
    """
    if rest == "" or rest[0] in ".:;\n":
        return True
    if heading_text.rstrip()[-1:] in ".:;":
        return True
    separator = _derive_separator(heading_text, old_full_text)
    if separator.strip() or "\n" in separator:
        return rest.startswith(separator)
    if not rest[:1].isspace():
        return False
    rest_trimmed = rest.lstrip()
    if _PLAIN_SUBCLAUSE_OPENER_RE.match(rest_trimmed) is not None:
        return True
    after_old = old_full_text[len(heading_text) :]
    rest_words = rest.split(None, 1)
    old_words = after_old.split(None, 1)
    if bool(rest_words) and bool(old_words) and rest_words[0] == old_words[0]:
        if _looks_heading_shaped(rest_trimmed) and not _looks_heading_shaped(after_old.lstrip()):
            return False
        return True
    if _UNAMBIGUOUS_NEW_SENTENCE_START_RE.match(rest_trimmed) and not _looks_heading_shaped(
        rest_trimmed
    ):
        return True
    return False


def _is_ambiguous_bare_space_boundary_failure(
    heading_text: str, old_full_text: str, rest: str
) -> bool:
    """Is *rest* -- whatever follows a literal `heading_text` match that
    `_heading_boundary_ok` just rejected -- a case where the clause's
    own real separator is plain whitespace with no punctuation/newline
    of its own (the genuinely AMBIGUOUS shape), as opposed to a STRICT
    separator (dash/newline) that simply didn't match verbatim (which
    means *rest* never really had the real separator at all -- not
    ambiguous, just absent)?

    Only the ambiguous bare-space shape is unsafe to fall through to
    case 4's restore on: `heading_text` is already verbatim at the very
    front of the candidate, so prepending it again would always double
    it. The strict-separator case is safe to fall through on, exactly
    as before -- a literal-prefix match with no real separator evidence
    behind it at all is simply a coincidental prefix of ordinary body
    text, correctly handled by the normal case 2/3/4 dispatch.
    """
    if rest == "" or rest[0] in ".:;\n":
        return False
    if heading_text.rstrip()[-1:] in ".:;":
        return False
    separator = _derive_separator(heading_text, old_full_text)
    if separator.strip() or "\n" in separator:
        return False
    if not rest[:1].isspace():
        return False
    return not _heading_boundary_ok(heading_text, old_full_text, rest)


# Markdown emphasis markers a model sometimes wraps a heading in
# (`**bold**`, `__bold__`, `*italic*`, `_italic_`) -- cosmetic, never part
# of the actual title, stripped before comparing words.
_MD_EMPHASIS_RE = re.compile(r"[*_]+")

# A candidate that opens with markdown HEADING/EMPHASIS syntax wrapping
# something other than whitespace or another marker right after it --
# used by `_classify_heading`'s final fallback to catch a markdown-
# wrapped DELIBERATE rename whose title words never matched the
# clause's own at all (so `_match_reformatted_heading` already
# returned `None`), before it would otherwise be blindly prepended
# over, leaving the stray markers in real contract text. Deliberately
# requires a non-marker/non-whitespace character right after the run,
# so an ordinary blank-signature line ("____") or a markdown bullet
# ("* Item") is never matched.
_MARKDOWN_WRAPPED_START_RE = re.compile(r"^(?:#+\s|\*{1,3}[^\s*]|__[^\s_])")

# An optional leading "Section"/"Article"/"Clause"/"Exhibit"/"Appendix"
# word before the number -- a model sometimes spells this out where
# `heading_text` itself doesn't (or vice versa); stripped before
# comparing, same reasoning as `_NUMBER_PREFIX_RE`'s own optional
# "article|section" prefix.
_LEADING_SECTION_WORD_RE = re.compile(
    r"^\s*(?:section|article|clause|exhibit|appendix)\s+", re.IGNORECASE
)

# A bare leading number with no required trailing punctuation at all
# (unlike `_NUMBER_PREFIX_RE`, which this mirrors otherwise) -- "5", "5.",
# "5)", "5 " are all the same number to a human reader even though only
# some of them match `_NUMBER_PREFIX_RE`'s own stricter shape.
_BARE_NUMBER_PREFIX_RE = re.compile(r"^\s*\d+(?:\.\d+)*[.\-):]*\s*")


def _normalize_title_prefix(text: str) -> str:
    """Strip markdown emphasis, an optional leading "Section"/"Article"/
    etc. word, and a leading number (in any of its common spellings) off
    *text* -- the first step of deciding whether two differently-
    formatted strings are naming the SAME heading, not different text
    that merely starts the same way."""
    stripped = _MD_EMPHASIS_RE.sub("", text)
    stripped = _LEADING_SECTION_WORD_RE.sub("", stripped)
    number_match = _BARE_NUMBER_PREFIX_RE.match(stripped)
    if number_match:
        stripped = stripped[number_match.end() :]
    return stripped


# A Roman-numeral token (e.g. "V", "IV") immediately followed by its own
# connecting punctuation/whitespace -- only stripped right after an
# ALREADY-matched "Section "/"Article "/etc. word (never on its own),
# since only in that position is "V" unambiguously a numeral rather
# than an ordinary title word.
_LEADING_ROMAN_OR_DASH_RE = re.compile(r"^[ivxlcdmIVXLCDM]{1,6}\b[ \t]*[.\-–—):]*[ \t]*")


def _bare_title_for_designated_heading(heading_text: str) -> str:
    """Like `_normalize_title_prefix`, but ALSO strips a leading Roman
    numeral (plus its own connecting dash/punctuation) right after a
    "Section "/"Article "/etc. word -- e.g. "ARTICLE V -- TERM" ->
    "TERM". `_normalize_title_prefix` only ever strips a bare DIGIT
    number, never a Roman numeral, so a heading whose own "number" is
    Roman (common for "ARTICLE"-style headings) would otherwise keep
    "V" and its dash as permanent, required "title words".
    """
    stripped = _MD_EMPHASIS_RE.sub("", heading_text)
    section_match = _LEADING_SECTION_WORD_RE.match(stripped)
    if section_match:
        stripped = stripped[section_match.end() :]
        roman_match = _LEADING_ROMAN_OR_DASH_RE.match(stripped)
        if roman_match:
            stripped = stripped[roman_match.end() :]
    number_match = _BARE_NUMBER_PREFIX_RE.match(stripped)
    if number_match:
        stripped = stripped[number_match.end() :]
    return stripped


def _normalize_dashes(text: str) -> str:
    """A hyphen, en dash, and em dash are all "the same word" when a
    heading's own title carries one as one of its words (e.g. "ARTICLE
    V - TERM" -> title word ``"-"``) -- a model rewrite using a
    DIFFERENT dash character for the exact same dash must never, by
    itself, make the title-word comparison fail and route this into the
    doubling-restore path as if the words hadn't matched at all.
    """
    return text.replace("–", "-").replace("—", "-")


def _number_components(number_text: str) -> tuple[int, ...]:
    """Parse a leading clause/section number's dotted components as a
    tuple of ints, e.g. ``"12."`` -> ``(12,)``, ``"1.2"`` -> ``(1, 2)``.

    NEVER compare clause numbers as a concatenated-digit string (the
    original bug here): stripping all non-digit characters from ``"12."``
    and from ``"1.2"`` both produce ``"12"``, wrongly treating two
    different section numbers as the same one. Comparing the actual
    dotted components keeps ``12`` and ``1.2`` distinct.
    """
    return tuple(int(group) for group in re.findall(r"\d+", number_text))


def _skip_ws_and_markdown(text: str, pos: int) -> tuple[int, int]:
    """Advance *pos* past any MIX of whitespace and markdown emphasis
    marker characters (``*``/``_``) -- e.g. ``"**5.** **Service"`` has
    its number and title each wrapped in their OWN separate emphasis
    run, with a plain space between the two runs, not one single run
    around the whole thing. Returns ``(new_pos, marker_runs_consumed)``,
    counting each MAXIMAL contiguous run of marker characters as one
    unit (never per-character) toward the open/close parity a caller
    tracks across the whole match.
    """
    runs = 0
    while pos < len(text):
        if text[pos].isspace():
            pos += 1
            continue
        if text[pos] in "*_":
            runs += 1
            while pos < len(text) and text[pos] in "*_":
                pos += 1
            continue
        break
    return pos, runs


def _skip_markdown_only(text: str, pos: int) -> tuple[int, int]:
    """Like `_skip_ws_and_markdown`, but consumes ONLY a run of marker
    characters immediately at *pos* -- never whitespace. Used right
    after the title's last word, where consuming whitespace too would
    wrongly swallow the real separator's own leading space into "this
    was markdown".
    """
    if pos < len(text) and text[pos] in "*_":
        runs = 1
        while pos < len(text) and text[pos] in "*_":
            pos += 1
        return pos, runs
    return pos, 0


def _heading_number_components(heading_text: str) -> tuple[int, ...]:
    """Parse `heading_text`'s own leading number, recognizing the SAME
    optional designator word `_LEADING_SECTION_WORD_RE` recognizes on
    the candidate side ("Section "/"Article "/"Clause "/"Exhibit "/
    "Appendix ") -- not just the narrower "article|section" prefix
    `_NUMBER_PREFIX_RE` matches. Without this, a heading like "Clause 5.
    Payment" would be treated as having NO number at all, silently
    skipping the number-mismatch check against a candidate that changed
    it to "Clause 7. Payment...".
    """
    stripped = _MD_EMPHASIS_RE.sub("", heading_text)
    stripped = _LEADING_SECTION_WORD_RE.sub("", stripped)
    number_match = _BARE_NUMBER_PREFIX_RE.match(stripped)
    if number_match and number_match.end() > 0:
        return _number_components(stripped[: number_match.end()])
    return ()


def _dash_break_is_genuine(heading_text: str, old_full_text: str, rest: str) -> bool:
    """*rest* begins with whitespace then a dash (``" - "``/``" – "``/
    ``" — "``) right after a matched title -- is that really just the
    clause's own dash separator, or does the text right after the dash
    look like a genuine appended subtitle (e.g. ``"5. Service Levels –
    Credits\\n\\nSupplier..."``)? Only at risk when the clause's OWN
    real separator (`_derive_separator`) does NOT itself use a dash --
    when it does, a dash here is simply normal structure, not evidence
    of anything appended.
    """
    own_separator = _derive_separator(heading_text, old_full_text)
    if re.search(r"[-–—]", own_separator):
        return True
    dash_match = re.match(r"^[ \t]+[-–—]\s*", rest)
    if dash_match is None:
        return True  # not actually a dash-break -- caller already filtered
    after_dash = rest[dash_match.end() :]
    return not _looks_heading_shaped(after_dash)


# Only these count as real evidence a closing markdown marker right at
# a title's boundary is a genuine structural break -- an upper-case
# letter, digit, opening quote, or "(" starting an unambiguous NEW
# sentence/clause reference. Anything else (a lowercase continuation,
# or a connector like "&" that is neither upper/digit/quote/"(") is
# NOT itself evidence: "**Service Levels** & Credits" must not be
# mistaken for a real break just because "&" happens to not be
# lowercase.
_UNAMBIGUOUS_NEW_SENTENCE_START_RE = re.compile("^[A-Z0-9\"'“‘(]")


def _real_structural_break(
    rest: str,
    closing_markdown_run_here: bool,
    heading_text: str | None = None,
    old_full_text: str | None = None,
) -> bool:
    """Is there genuine evidence, right where a matched heading/title
    ends, that something structural (not just more of the same running
    text, nor an appended subtitle) follows -- end-of-string, a newline,
    an immediate ``.``/``:``/``;``, or a dash preceded by whitespace
    (unless `_dash_break_is_genuine` says that dash actually introduces
    a subtitle rather than the clause's own body)?

    ``closing_markdown_run_here`` must mean ONLY "a markdown emphasis
    run was consumed immediately at this exact boundary" (the title's
    very last word closing its own ``**``/``__``), never "markdown was
    used anywhere in the match" -- a leading ``"##"`` or an EARLIER
    per-word run like ``"**5.**"`` closing well before the title ends
    is not itself evidence about THIS boundary. Even then, closing
    emphasis only counts as a break when what immediately follows is an
    unambiguous new sentence/reference start (upper-case letter, digit,
    quote, or ``"("`` -- never a lowercase continuation, nor a
    connector like ``"&"`` that is neither upper-case nor lower-case).
    """
    if rest == "" or rest[0] == "\n" or rest[0] in ".:;":
        return True
    if re.match(r"^[ \t]+[-–—]", rest):
        if heading_text is not None and old_full_text is not None:
            return _dash_break_is_genuine(heading_text, old_full_text, rest)
        return True
    if closing_markdown_run_here:
        after = rest.lstrip()
        if not after or (
            _UNAMBIGUOUS_NEW_SENTENCE_START_RE.match(after) and not _looks_heading_shaped(after)
        ):
            return True
    return False


def _next_word_reproduces_old(heading_text: str, old_full_text: str, rest: str) -> bool:
    """Does *rest*'s own first word literally match the word that really
    follows `heading_text` in `old_full_text`, AND does *rest* overall
    NOT itself look heading-shaped (`_looks_heading_shaped`)? Real
    evidence the candidate reproduces the clause's existing shape (not
    just a coincidental prefix of different text) even when there is no
    punctuation/newline break to lean on -- mirrors
    `_heading_boundary_ok`'s own same-idea fallback.

    The `_looks_heading_shaped` guard matters even when the next word
    DOES match: ``"5. Service Levels Supplier Obligations\\n\\nSupplier
    shall..."`` against a clause whose own next word is ALSO
    "Supplier" would otherwise pass this check on word-match alone,
    while "Supplier Obligations" sitting on its own short line before a
    paragraph break is exactly as suspicious a subtitle as "and
    Credits" -- never accept it just because the first word happens to
    coincide.
    """
    after_old = old_full_text[len(heading_text) :]
    rest_words = rest.split(None, 1)
    old_words = after_old.split(None, 1)
    if not rest_words or not old_words:
        return False
    if rest_words[0].strip(_STRIP_PUNCT).lower() != old_words[0].strip(_STRIP_PUNCT).lower():
        return False
    return not _looks_heading_shaped(rest.lstrip())


def _match_reformatted_heading(
    heading_text: str, old_full_text: str, candidate_text: str
) -> tuple[str, str] | None:
    """Is *candidate_text* the SAME heading as `heading_text`, just
    reformatted -- and if so, is its own NUMBER actually the same one?

    Second-round fix for a coordinator-found bug in the first version of
    this check (word-casing of the next word was used as "proof" the
    title was present -- but an ordinary body sentence that happens to
    share the title's words, followed by a capitalized proper noun or a
    new sentence, e.g. "Intellectual Property Rights in the
    Deliverables..." against heading "8. Intellectual Property", passed
    that test too and silently lost its heading with no warning at all,
    which is strictly worse than the original doubling bug). The
    evidence used here instead: a real NUMBER (matching or not), or a
    real structural break -- never word casing alone.

    Walks past an optional leading "Section "/"Article " word, then an
    optional leading number (any spelling), then matches the heading's
    own title words one at a time (skipping markdown emphasis chars
    around/between them, case-insensitively). If the title words don't
    match at all, returns ``None`` -- not evidence of anything, caller
    falls through to case 3/4 as usual.

    If they DO match:
    - A number was found before the title and it's the SAME one as
      `heading_text`'s own, compared by NUMERIC COMPONENT
      (`_number_components`: "12." -> (12,), "1.2" -> (1, 2)) -- never by
      concatenated-digit string, which would wrongly treat "12" and "1.2"
      as the same number. If the components differ, this is a real,
      deliberate-looking change to the clause's own number: returns
      ``("changed", "")``.
    - Numbers agree (or the heading has none to compare), AND there is
      a genuine structural break right after the matched title (or
      "designated" text), OR the text right after reproduces the
      clause's own real next word (`_next_word_reproduces_old`) -- the
      heading is genuinely present. Returns ``("ok", ...)`` with the
      markdown stripped out if any was found (never pass literal
      ``**``/``__`` through into the real contract text).
    - A leading number OR a "Section "/"Article " word was found (the
      candidate is "designated" -- it is carrying *some* copy of the
      clause's own identity, not just its bare title), but there is
      NEITHER a real break NOR a reproduced next word after the matched
      title: this is genuinely ambiguous -- the extra trailing text could
      be ordinary body prose directly describing the subject the title
      names ("4. Payment shall be due...") or a real subtitle/content
      addition ("5. Service Levels and Credits..."). Guessing either way
      (silently losing the heading, or silently accepting the addition)
      is unsafe, so this returns ``("changed", "")`` -- left untouched,
      warned, a human must look.
    - No leading number AND no "Section "/"Article " word at all (not
      designated): only a genuine structural break right after the
      matched title counts as evidence this is the heading with its
      number simply missing -- restored via the clause's own separator
      (``("ok", ...)``). Anything else (the title words just run
      straight into more ordinary prose that never names the clause's
      own number/section word at all, e.g. "Termination Notices must be
      in writing.") is NOT evidence of a heading at all: returns
      ``None``, so the caller's existing case 4 restore applies and the
      real heading (with its number) is prepended, exactly as if these
      words had never matched anything.
    """
    # `.match(text, pos)` would NOT work anywhere below -- `^` only
    # matches the real start of the string (position 0), not an
    # arbitrary `pos`, unless the regex uses `re.MULTILINE` and `pos`
    # sits right after a newline. Slicing first, then matching from the
    # start of the slice, sidesteps that entirely.
    pos = 0
    markdown_runs = 0

    # A leading markdown HEADING marker ("## ") -- unpaired, stripped
    # once up front, never counted toward the emphasis open/close parity
    # below (there is nothing for it to "close"), but still tracked so
    # the final result reconstructs through the clause's own separator
    # rather than returning `candidate_text` with "## " still attached.
    had_hashes = False
    hashes_match = re.match(r"^\s*#+[ \t]*", candidate_text)
    if hashes_match:
        pos = hashes_match.end()
        had_hashes = True

    pos, runs = _skip_ws_and_markdown(candidate_text, pos)
    markdown_runs += runs

    section_match = _LEADING_SECTION_WORD_RE.match(candidate_text[pos:])
    is_designated = False
    if section_match:
        pos += section_match.end()
        is_designated = True
        pos, runs = _skip_ws_and_markdown(candidate_text, pos)
        markdown_runs += runs

    candidate_number_text: str | None = None
    number_match = _BARE_NUMBER_PREFIX_RE.match(candidate_text[pos:])
    if number_match and number_match.end() > 0:
        candidate_number_text = candidate_text[pos : pos + number_match.end()]
        pos += number_match.end()
        is_designated = True
        pos, runs = _skip_ws_and_markdown(candidate_text, pos)
        markdown_runs += runs

    heading_title = _normalize_title_prefix(heading_text).strip(" \t\n\r.:;-–—")
    heading_words = [
        _normalize_dashes(w.lower().strip(_STRIP_PUNCT)) for w in heading_title.split()
    ]
    heading_words = [w for w in heading_words if w]
    if not heading_words:
        return None

    cursor = pos
    last_token_has_terminator = False
    for target_word in heading_words:
        cursor, runs = _skip_ws_and_markdown(candidate_text, cursor)
        markdown_runs += runs
        start = cursor
        while cursor < len(candidate_text) and not (
            candidate_text[cursor].isspace() or candidate_text[cursor] in "*_"
        ):
            cursor += 1
        token = candidate_text[start:cursor]
        # Dashes normalized before comparing: a heading's own title can
        # carry an en/em dash as one of its "words" (e.g. "ARTICLE V -
        # TERM" -> heading_words includes "-"), and a model rewrite may
        # use a plain hyphen (or vice versa) for the exact same dash --
        # never let that alone make the title words "not match at all".
        if not token or _normalize_dashes(token.lower().strip(_STRIP_PUNCT)) != target_word:
            return None
        # Does THIS token (the last one, once the loop ends) carry its
        # own trailing terminator (e.g. "Levels." for a run-in heading)?
        # Never back the cursor up to "un-swallow" it into `rest` --
        # that would strand a markdown close marker that comes right
        # after it (`"Levels.**"` -> backing up would leave `"."` stuck
        # between the title and `**`). Instead just remember the fact:
        # a token ending in one of these IS itself a real break, no
        # matter what `rest` turns out to start with.
        last_token_has_terminator = token[-1:] in ".:;" if token else False
    cursor, closing_runs = _skip_markdown_only(candidate_text, cursor)
    markdown_runs += closing_runs
    # A markdown run closing EXACTLY at the title's own boundary (not an
    # earlier one, like a leading "##" or a per-word "**5.**" closed
    # well before the title ended) is the only kind that can itself
    # count as evidence of a break right here.
    closing_markdown_run_here = closing_runs > 0

    had_markdown = markdown_runs > 0 or had_hashes
    markdown_still_open = had_markdown and (markdown_runs % 2) == 1
    if markdown_still_open:
        # An ODD number of marker runs means some emphasis opened before
        # or around the title was never closed by the time the title's
        # own words ended -- e.g. "**5. Service Levels and Credits**"
        # only closes AFTER "and Credits", so the "**" wraps the
        # subtitle too, not just the title. That is itself evidence of
        # an appended subtitle, not a plain reformatted heading -- never
        # guess at the break location by closing it early.
        return "changed", ""

    rest = candidate_text[cursor:]
    heading_digits = _heading_number_components(heading_text)

    def _rebuild(rest_text: str) -> str:
        # Strip at most one connector `rest_text` itself already starts
        # with before appending the clause's own separator -- otherwise
        # a candidate whose own terminator survived into `rest` (e.g.
        # ". Supplier..." after a run-in heading) would double up with
        # the separator `_derive_separator` supplies on top of it
        # ("Levels. . Supplier...").
        after_break = re.sub(r"^[ \t]*[.:;\-–—]?", "", rest_text, count=1)
        separator = _derive_separator(heading_text, old_full_text)
        return heading_text + separator + after_break.lstrip()

    if candidate_number_text is not None:
        candidate_digits = _number_components(candidate_number_text)
        if heading_digits and candidate_digits != heading_digits:
            return "changed", ""
        has_break = last_token_has_terminator or _real_structural_break(
            rest, closing_markdown_run_here, heading_text, old_full_text
        )
        if has_break or _next_word_reproduces_old(heading_text, old_full_text, rest):
            if had_markdown:
                return "ok", _rebuild(rest)
            return "ok", candidate_text
        # Designated (carries the clause's own number) but genuinely
        # ambiguous after that -- no structural break, and the text
        # doesn't reproduce the clause's own real next word either. This
        # is exactly the shape of both "4. Payment shall be due..."
        # (ordinary prose directly describing "Payment") and "5. Service
        # Levels and Credits..." (a real subtitle addition) -- never
        # guess which; leave untouched and let the caller warn.
        return "changed", ""

    if not is_designated:
        has_break = last_token_has_terminator or _real_structural_break(
            rest, closing_markdown_run_here, heading_text, old_full_text
        )
        if has_break:
            return "ok", _rebuild(rest)
        if had_markdown or re.match(r"^[ \t]+[-–—]", rest):
            # Markdown was used, or a dash follows, but it didn't
            # qualify as a genuine break (e.g. the dash introduces what
            # looks like a subtitle, or the emphasis closed somewhere
            # ambiguous) -- undesignated AND suspicious is still too
            # risky to silently restore-by-doubling (which is exactly
            # where this would otherwise land, since there is no number
            # of its own to warn about a mismatch on): flag it instead.
            return "changed", ""
        return None

    # Designated via a "Section "/"Article " word but with no digit
    # number found at all (e.g. "ARTICLE V - TERM", where "V" is simply
    # one of the title's own words, not a number this function parses
    # specially) -- same ambiguity rule as the numbered case above: a
    # real break or a reproduced next word confirms the heading is
    # genuinely present; otherwise this is too ambiguous to guess
    # ("ARTICLE V - TERM shall continue..." could be the heading kept
    # with no break, or ordinary prose that happens to restate the
    # clause's own designator) -- `"changed"`, not a silent double.
    has_break = last_token_has_terminator or _real_structural_break(
        rest, closing_markdown_run_here, heading_text, old_full_text
    )
    if has_break or _next_word_reproduces_old(heading_text, old_full_text, rest):
        return "ok", _rebuild(rest)
    return "changed", ""


def _looks_designated(candidate_text: str) -> bool:
    """A cheap, standalone check for whether *candidate_text* starts
    with SOME copy of a clause's own identity -- a leading number (any
    spelling) or a "Section "/"Article "/etc. word, markdown emphasis
    and a leading "#" heading marker aside. Mirrors the
    ``is_designated`` bookkeeping inside `_match_reformatted_heading`
    without needing a specific `heading_text` to match against -- used
    to require a real designator (not just any title-shaped short line)
    before treating a LATER line in some text as "the real heading,
    found after a preamble".
    """
    pos = 0
    hashes_match = re.match(r"^\s*#+[ \t]*", candidate_text)
    if hashes_match:
        pos = hashes_match.end()
    pos, _ = _skip_ws_and_markdown(candidate_text, pos)
    rest = candidate_text[pos:]
    if _LEADING_SECTION_WORD_RE.match(rest) is not None:
        return True
    number_match = _BARE_NUMBER_PREFIX_RE.match(rest)
    return bool(number_match and number_match.end() > 0)


def _line_is_bare_title_only(heading_text: str, line: str) -> bool:
    """Does *line* consist of NOTHING but the clause's own title words
    (markdown/leading "#" aside), with no number/section word and
    nothing trailing? Used by the embedded-heading scan as an
    alternative to `_looks_designated` -- a bare title alone on its own
    later line is itself unambiguous: end-of-line is a real break, with
    no leftover text to be a subtitle or ordinary prose.

    Uses `_bare_title_for_designated_heading`, not
    `_normalize_title_prefix` -- a heading like "ARTICLE V -- TERM"
    carries its own Roman-numeral "number" as a title word, which
    `_normalize_title_prefix` never strips (only a bare digit number).
    A later line that drops the "ARTICLE V --" prefix entirely and
    names only "TERM" is still unambiguously this heading's own title,
    not evidence of anything else.
    """
    pos = 0
    hashes_match = re.match(r"^\s*#+[ \t]*", line)
    if hashes_match:
        pos = hashes_match.end()
    pos, _ = _skip_ws_and_markdown(line, pos)
    heading_title = _bare_title_for_designated_heading(heading_text).strip(" \t\n\r.:;-–—")
    heading_words = [
        _normalize_dashes(w.lower().strip(_STRIP_PUNCT)) for w in heading_title.split()
    ]
    heading_words = [w for w in heading_words if w]
    if not heading_words:
        return False
    cursor = pos
    for target_word in heading_words:
        cursor, _ = _skip_ws_and_markdown(line, cursor)
        start = cursor
        while cursor < len(line) and not (line[cursor].isspace() or line[cursor] in "*_"):
            cursor += 1
        token = line[start:cursor]
        if not token or _normalize_dashes(token.lower().strip(_STRIP_PUNCT)) != target_word:
            return False
    cursor, _ = _skip_markdown_only(line, cursor)
    return cursor >= len(line)


def _leading_number_matches_heading(heading_text: str, line: str) -> bool:
    """Does *line*'s own leading number (past an optional markdown/
    "Section "/"Article " prefix), if it has one, equal `heading_text`'s
    own number, compared by component? Used by the embedded-heading
    scan to tell an AMBIGUOUS same-numbered match (a real preamble
    case, e.g. "5. Service Levels and Credits") apart from a
    genuinely DIFFERENT sub-heading's own number (e.g. "5.1 Termination
    for Convenience" is NOT clause "5. Termination"'s own heading at
    all, and must never block a genuinely dropped heading from being
    restored just because it also starts with a number).
    """
    pos = 0
    hashes_match = re.match(r"^\s*#+[ \t]*", line)
    if hashes_match:
        pos = hashes_match.end()
    pos, _ = _skip_ws_and_markdown(line, pos)
    section_match = _LEADING_SECTION_WORD_RE.match(line[pos:])
    if section_match:
        pos += section_match.end()
        pos, _ = _skip_ws_and_markdown(line, pos)
    number_match = _BARE_NUMBER_PREFIX_RE.match(line[pos:])
    if not number_match or number_match.end() == 0:
        return True  # no number of its own -- not evidence of a DIFFERENT one
    line_digits = _number_components(line[pos : pos + number_match.end()])
    heading_digits = _heading_number_components(heading_text)
    return not heading_digits or line_digits == heading_digits


def _has_embedded_heading_match(heading_text: str, old_full_text: str, text: str) -> bool:
    """Scan every LINE of *text* after its very first one for a
    designated occurrence of the clause's own heading that
    `_match_reformatted_heading` either confirms (``"ok"``) or flags as
    an ambiguous same-numbered match (``"changed"``) -- evidence the
    model wrote some preamble ("Here is the revised clause:") before a
    real heading line (possibly itself carrying an appended subtitle),
    rather than genuinely dropping the heading. Only lines after the
    first are checked: an ordinary short opening line of body text must
    never be mistaken for "the heading, found later" just by running
    the same check on it.

    Each candidate line must itself be DESIGNATED (carry a real number
    or "Section "/"Article " word) before it is even tried against
    `_match_reformatted_heading` -- an ordinary later body paragraph
    that merely starts with the clause's own title word followed by a
    colon (e.g. "Payment: amounts are due within 30 days.", no number at
    all) must never be mistaken for "the real heading, found later" and
    block a genuinely dropped heading from being restored. A designated
    line whose OWN number is a DIFFERENT one from this heading's (e.g. a
    sub-clause's own "5.1 ...") is skipped the same way, via
    `_leading_number_matches_heading`.

    A line with NO number/section word at all is still counted when it
    consists of NOTHING but the clause's own title (markdown aside,
    `_line_is_bare_title_only`) -- a bare title alone on its own later
    line ("Here is the revised clause:\\n\\nService Levels\\n\\nSupplier
    shall...") is itself as strong a structural signal as a number
    would be: end-of-line is a real break with nothing left over to be
    ambiguous about.
    """
    lines = text.split("\n")
    if len(lines) < 2:
        return False
    for line in lines[1:]:
        line = line.strip()
        if not line:
            continue
        if not _looks_designated(line):
            if _line_is_bare_title_only(heading_text, line):
                # Found directly -- never also run `_match_reformatted_
                # heading` on it: a Roman-numeral-designated heading
                # ("ARTICLE V -- TERM") has title words
                # (`_normalize_title_prefix`) that still include "V"/
                # "--", which a bare-title-only line (correctly) never
                # carries, so that call would return `None` and discard
                # a match `_line_is_bare_title_only` already confirmed.
                return True
            continue
        if not _leading_number_matches_heading(heading_text, line):
            continue
        result = _match_reformatted_heading(heading_text, old_full_text, line)
        if result is not None and result[0] in ("ok", "changed"):
            return True
    return False


def _classify_heading(heading_text: str | None, old_full_text: str, text: str) -> tuple[str, str]:
    """Shared classifier behind both ``repair_heading`` and
    ``heading_dropped`` -- one place for the five-case logic, so a fix to
    one case's own boundary/shape rules never has to be made twice.

    Returns ``(case, repaired)`` where *case* is one of ``"skip"``
    (nothing applies -- case 0), ``"ok"`` (already has its heading --
    case 1), ``"bare_title"`` (case 2), ``"changed"`` (case 3), or
    ``"dropped"`` (case 4, the bug). *repaired* is only meaningful for
    ``"bare_title"``/``"dropped"`` -- the number-restored/heading-
    prepended text; it echoes *text* unchanged for every other case.
    """
    if not isinstance(text, str) or not text.strip():
        return "skip", text
    if not isinstance(heading_text, str) or not heading_text.strip():
        return "skip", text
    if not old_full_text.startswith(heading_text):
        return "skip", text
    if heading_text.strip() == old_full_text.strip():
        return "skip", text

    stripped = text.lstrip()

    if stripped.startswith(heading_text):
        rest = stripped[len(heading_text) :]
        if _heading_boundary_ok(heading_text, old_full_text, rest):
            return "ok", text
        if _is_ambiguous_bare_space_boundary_failure(heading_text, old_full_text, rest):
            # `heading_text` is ALREADY verbatim at the very front of
            # *text* -- the clause's own real separator here is just
            # plain whitespace with no punctuation of its own, so there
            # is no reliable way to tell "heading kept, body directly
            # continues" apart from "heading dropped, this text merely
            # happens to start the same way". Falling through to case
            # 4's restore would prepend `heading_text` a SECOND time on
            # top of the one already here -- never prepend when the
            # heading is already literally present; flag it instead.
            return "changed", text
        # Else: a coincidental literal-prefix match that isn't really the
        # heading (e.g. heading "Payment" vs. body "Payment shall be due
        # ..."), with no structural boundary backing it up at all (a
        # STRICT separator -- newline/dash -- that didn't match verbatim
        # means this text plainly never had the real separator to begin
        # with) -- fall through and classify it like any other candidate
        # below.

    is_subclause_opener = bool(_SUBCLAUSE_OPENER_RE.match(stripped))

    if is_subclause_opener:
        classify_text = stripped
    else:
        # A candidate that repeats the clause's OWN number (not just any
        # number) with no title at all, e.g. new_text="5. Supplier shall
        # ..." against heading_text="5. Service Levels" -- stripped here
        # before classification/restoration so case 4's own restore never
        # ends up duplicating that number ("5. Service Levels\n\n5.
        # Supplier ..." would otherwise result).
        heading_number_match = _NUMBER_PREFIX_RE.match(heading_text)
        heading_number = heading_number_match.group(0) if heading_number_match else ""
        if heading_number and stripped[: len(heading_number)].lower() == heading_number.lower():
            classify_text = stripped[len(heading_number) :]
        else:
            classify_text = stripped

        bare_repaired = _bare_title_repair(heading_text, classify_text)
        if bare_repaired is not None:
            # No `leading_ws` prefix here (nor below): once a heading is
            # being written/restored at the very front of the text, any
            # blank leading whitespace the INPUT happened to carry (e.g.
            # a caller that sliced off a clause's own heading and passed
            # just the body, keeping the separator as the body's own
            # leading whitespace) must not survive in front of it -- the
            # restored heading always comes first, full stop.
            return "bare_title", bare_repaired

    # Reformatted-heading check, reached only once case 2 has already
    # failed to classify this candidate -- deliberately BEFORE
    # `_looks_heading_shaped` (case 3) below: a cosmetic number/
    # punctuation/markdown variant (no "Section "/"Article " prefix, no
    # real subtitle, no Roman numerals) must never be misrouted into
    # "deliberate rename" just because `_looks_heading_shaped`'s own
    # run-in/own-paragraph shape heuristics happen to also match it
    # first -- the SAME cosmetic variant must not be classified
    # differently depending on incidental paragraph structure. The model
    # may have kept the SAME title words (and possibly the same number)
    # but changed case, number punctuation, an optional "Section "/
    # "Article " prefix, markdown emphasis, or used a separator
    # `_derive_separator` doesn't happen to produce (e.g. a dash where
    # the clause itself uses "\n\n"). Decided on real evidence (a
    # matching/differing number, a genuine structural break, or a
    # reproduced next word) rather than word casing -- see
    # `_match_reformatted_heading`'s own docstring for why that
    # distinction matters, and for why a designated-but-ambiguous match
    # (no break, no reproduced next word) comes back `"changed"` rather
    # than a guess in either direction.
    reformatted = _match_reformatted_heading(heading_text, old_full_text, stripped)
    if reformatted is not None:
        reformatted_case, reformatted_text = reformatted
        if reformatted_case == "changed":
            return "changed", text
        return "ok", reformatted_text

    if not is_subclause_opener and _looks_heading_shaped(classify_text):
        return "changed", text

    # The model may have written some preamble ("Here is the revised
    # clause:") before a real, designated, properly-broken occurrence of
    # the clause's own heading further down in `text` -- restoring the
    # heading at the very front here would double it on top of the one
    # already present later. Treat this the same as a deliberate rename:
    # leave `text` untouched and warn, rather than guess by stripping the
    # preamble (the caller never asked for text to be removed).
    if _has_embedded_heading_match(heading_text, old_full_text, stripped):
        return "changed", text

    # `stripped` opens with markdown HEADING/EMPHASIS syntax that never
    # matched any of the clause's own title words at all (a genuinely
    # different, markdown-wrapped rename, e.g. "**Uptime Commitments**.
    # Supplier shall..." against heading "5. Service Levels") -- a
    # blind prepend here would leave the stray "**"/"##" permanently in
    # the real contract text (the brief's own "no markdown may ever
    # leak into output text" rule) with the rename itself still buried,
    # unwarned, in the body. Deliberately narrow: `\*{1,3}[^\s*]` and
    # `__[^\s_]` require a non-marker, non-whitespace character right
    # after the marker run, so this never matches an ordinary body
    # blank-signature run like "____" or a markdown bullet ("* Item").
    if _MARKDOWN_WRAPPED_START_RE.match(stripped) is not None:
        return "changed", text

    separator = _derive_separator(heading_text, old_full_text)
    # `classify_text` can itself already start with the separator's own
    # connector punctuation -- e.g. an anchored edit that deleted exactly
    # `heading_text` and nothing else leaves a leading ". " or "- " in
    # place on a run-in clause. Restoring the heading in front of that
    # would otherwise double the connector ("5. Service Levels. .
    # Supplier shall ..."). Strip it once before prepending.
    connector = separator.strip()
    if connector and classify_text.startswith(connector):
        classify_text = classify_text[len(connector) :].lstrip()
    return "dropped", heading_text + separator + classify_text


def repair_heading(
    heading_text: str | None, old_full_text: str, new_text: str
) -> tuple[str, str | None]:
    """Returns ``(possibly-repaired new_text, warning_code_or_None)``.

    Idempotent: calling this again on its own output is always a no-op
    (case 1 catches it). Five mutually exclusive cases -- see
    ``_classify_heading``'s own docstring for the shared logic:

    0. Nothing to do -- *new_text* is empty/whitespace, *heading_text*
       isn't a real non-empty ``str`` (a test double's truthy-but-fake
       ``MagicMock()`` never qualifies), *heading_text* isn't actually a
       strict prefix of *old_full_text* (defensive; should always hold),
       or *heading_text* IS (modulo whitespace) the entirety of
       *old_full_text* (a one-paragraph clause that is only its own
       heading -- nothing to preserve a drop of).
    1. *new_text* already starts with *heading_text* verbatim (after any
       leading whitespace), with a real structural boundary right after
       it -- already correct, including the case where this function
       already ran once.
    2. The model wrote the bare title without its number, as a genuine
       standalone/run-in heading line -- the number is restored, no
       warning.
    3. *new_text* starts with something else short and positively
       heading-shaped (own paragraph line, or a Title-Case run-in title)
       that is NOT a sub-clause's own opener ("5.1 ...", "(a) ...") --
       a deliberate heading rewrite. Left untouched, warned
       ``"heading_changed"``.
    4. Anything else, including straight into a sub-clause opener with no
       top-level heading line at all -- the actual bug case. The original
       *heading_text* is prepended, using the same separator
       *old_full_text* itself uses right after its own heading. Returns
       ``warning_code=None``: a successful, obviously-correct restoration
       of exactly what was dropped is not a reviewer-facing quality
       signal, and feeding it into `redline.rationale["validation_warnings"]`
       would trip `operations.record_decision`'s own
       `AcknowledgeRequiredError` gate on every single auto-repaired
       redline -- see this module's own call sites' docstrings/the task
       report for why that would be strictly worse than staying silent
       here. (Case 3's `"heading_changed"` is a real content change and
       is deliberately left warned.)
    """
    case, repaired = _classify_heading(heading_text, old_full_text, new_text)
    if case == "changed":
        return repaired, "heading_changed"
    return repaired, None


# ---------------------------------------------------------------------------
# Sub-clause marker check (a separate, narrower warning from heading_dropped
# above): a level-1 clause's own `.text` can carry inline sub-paragraph
# numbering within its body ("6.1", "6.2", "(a)", "(b)" -- see `sections.py`'s
# own `_classify_break`, which creates separate level>=2 `Clause` rows for
# these for analysis purposes, even though Layer 1/2 *flagging* only ever
# matches text against the level-1 clause, per
# `app/services/contract_analysis/service.py`'s own comment at its clause
# matching loop (`find_target_clause`'s own docstring above notes that
# *generation* itself can still be narrowed to a nested child when a flag's
# span falls fully inside one -- this check always runs against the full
# level-1 text regardless, since that is what every call site below
# ultimately compares/persists). A wholesale LLM rewrite of that full text
# can drop, merge, or silently renumber those markers exactly the way a
# dropped top-level heading used to.
#
# Deliberately NOT a repair -- unlike a single top-level heading, a reviewer
# (or the model) can legitimately add/remove/reletter sub-items, so there is
# no single "restore exactly what was there" answer. This is read-only
# detection only: did the new text lose a marker that was genuinely present
# in the old text (not merely renumbered/reordered/added to)?
# ---------------------------------------------------------------------------


def _dummy_subclause_block(text: str) -> Any:
    """A minimal stand-in for `document_processing.types.Block`, built
    fresh per candidate line/paragraph -- just enough for `sections.py`'s
    own `_classify_break` to read `.text` off of. `index`/`page`/
    `char_start`/`char_end` are never read by `_classify_break` (it only
    reads `.text`), so they're filled with harmless placeholders rather
    than threading real offsets through a function that never uses them.
    """
    from app.services.document_processing.types import Block

    return Block(index=0, type="paragraph", text=text, page=1, char_start=0, char_end=len(text))


def _clause_number_for_break_check(heading_text: str) -> str | None:
    """The dotted number string (e.g. ``"6"``, ``"6.1"``) `heading_text`
    itself opens with, or ``None`` if it has none -- mirrors
    `_NUMBER_PREFIX_RE`'s own optional "article|section" prefix, but
    returns the bare digits/dots `_classify_break`'s own numeric-child
    check (`sections._NUMERIC_EXT_RE`) compares a child's dotted path
    against, not the full matched prefix text (which may carry a
    designator word/punctuation `_classify_break` never expects).
    """
    match = _NUMBER_PREFIX_RE.match(heading_text)
    if match is None:
        return None
    digits = re.search(r"\d+(?:\.\d+)*", match.group(0))
    return digits.group(0) if digits else None


def _strip_leading_heading_prefix(heading_text: str, text: str) -> str:
    """Strip `heading_text` (and a single run of separator punctuation/
    whitespace right after it) off *text*'s own front, when present --
    used only to find where this clause's own BODY starts for THIS
    check's own per-line classification, never to repair or persist
    anything.

    A run-in heading's own separator (``". "``) can glue the clause's
    very first sub-item marker onto the SAME physical line as the
    heading once `repair_heading`'s own case 4 restores it -- e.g. old
    text ``"6. Confidentiality. Each party shall:\\n\\n(a) A.\\n\\n(b)
    B."`` with a replacement that dropped the whole run-in sentence
    (``"(a) A.\\n\\n(b) B."``) comes back from `repair_heading` as
    ``"6. Confidentiality. (a) A.\\n\\n(b) B."`` -- "(a)" no longer
    starts its own line/paragraph at all, which would make
    `_subclause_marker_counts`'s own per-candidate classifier miss it
    and report a FALSE marker loss even though nothing was actually
    dropped. Stripping the heading's own text (and whatever
    punctuation/whitespace glued onto it) off the front before
    splitting is what exposes "(a) A." as its own candidate again.
    """
    stripped = text.lstrip()
    if not stripped.startswith(heading_text):
        return text
    rest = stripped[len(heading_text) :]
    return re.sub(r"^[ \t]*[.:;\-–—]?[ \t\n\r]*", "", rest, count=1)


def _subclause_marker_counts(
    text: str, section_number: str | None, *, paragraphs_only: bool
) -> dict[tuple[str, str], int]:
    """Count genuine sub-clause marker occurrences in *text* -- one
    ``(kind, lowercased label)`` entry per occurrence -- using
    `sections._classify_break` directly, never a second, possibly-
    disagreeing regex. `_classify_break`'s own depth bookkeeping is
    irrelevant here (only whether a candidate line opens a sub-clause at
    all, and which kind/label it is, is ever read), so every call passes
    an empty ``stack`` -- `_classify_break` degrades gracefully to a fixed
    default depth with no stack at all for both the alpha and roman
    branches, never raising.

    ``paragraphs_only=True`` (the old, real-document side): *text* is
    split on a blank-line paragraph break (mirroring how
    `document_processing.canonical.build_canonical` actually joins
    sibling blocks with ``"\\n\\n"``), and the clause's own OPENING
    paragraph (its heading, or a run-in heading's own first paragraph) is
    skipped -- exactly `sections.segment`'s own ``rest_blocks = blocks_in_
    range[1:]``, which never tests a section's own anchor block as a
    candidate sub-clause opener.

    ``paragraphs_only=False`` (the new, model-generated side): *text* is
    split on every single newline instead, with EVERY resulting line
    tested (the first included) -- a model's own rewritten text has no
    guaranteed block structure at all (it may use a single ``"\\n"``
    where the real document used ``"\\n\\n"``, or vice versa), so this
    side is deliberately the more permissive of the two: splitting on
    single newlines still finds every marker a double-newline split
    would (an empty line between two ``"\\n"``-split chunks is simply
    skipped), and not skipping the first line means a marker that lands
    right at the very start of the model's reply (after the heading, if
    the heading occupies its own leading line) is never missed just
    because it happens to be first.

    A candidate line/paragraph is only ever tested at its own start
    (after stripping surrounding whitespace) -- the same anchoring
    `_classify_break`'s own regexes already require -- so an ordinary
    sentence that merely CONTAINS ``"(a) reasonable efforts"`` mid-
    sentence, rather than opening with it, is never counted on either
    side, consistent with `sections.py`'s own real classification.
    """
    from app.services.document_processing.sections import _classify_break

    if paragraphs_only:
        paragraphs = _PARA_BREAK_RE.split(text)
        candidates = paragraphs[1:] if len(paragraphs) > 1 else []
    else:
        candidates = text.split("\n")

    counts: dict[tuple[str, str], int] = {}
    for candidate in candidates:
        stripped = candidate.strip()
        if not stripped:
            continue
        classified = _classify_break(_dummy_subclause_block(stripped), section_number, [])
        if classified is None:
            continue
        _depth, kind, label, _match_end = classified
        key = (kind, label.lower())
        counts[key] = counts.get(key, 0) + 1
    return counts


def subclause_markers_missing(heading_text: str | None, old_full_text: str, new_text: str) -> bool:
    """Read-only: did *new_text* lose a genuine sub-clause marker
    (``"6.1"``/``"6.2"``/``"(a)"``/``"(b)"``/...) that `old_full_text`
    itself actually carried?

    Warns whenever any original label is absent from the new side's own
    multiset of markers -- including when the surviving items were
    relabelled to a different numbering scheme altogether (e.g.
    ``(a)(b)`` restyled to ``(i)(ii)``): a reviewer relying on a
    cross-reference to the old labels elsewhere in the contract would
    have that reference silently break, so this is deliberately NOT
    scoped to "the same scheme, fewer items" the way plain reordering or
    relettering *within* the same scheme (``(a)(b)(c)`` -> ``(a)(b)(c)``
    with different content under each letter, or a genuine mid-list
    deletion that shifts every later letter up by one) is still
    expected to warn only when a label is truly gone, never merely
    because every surviving label's own position shifted.

    Returns ``False`` cheaply whenever *heading_text* is not a real,
    non-empty ``str`` (mirrors `heading_dropped`'s own guard -- a test
    double's truthy-but-fake ``MagicMock()`` never qualifies, and there is
    no clause identity to derive a numeric child's own parent number
    from) -- this is also what every call site already gates this check
    on, consistent with `repair_heading`/`heading_dropped`'s own
    "nothing to do without a real heading" case 0.

    Compares `Counter`-style multiset counts, not plain sets: losing ONE
    of two ``"(b)"`` entries (e.g. clause 6.1 and 6.2 each had their own
    ``"(b)"``, and 6.2's went missing) must count as a real loss even
    though ``"(b)"`` as a bare label still appears elsewhere in the new
    text. Only truly MISSING markers trip this -- a marker set that grew
    (items legitimately added) or stayed the same size with different
    labels (e.g. (a)(b)(c) -> (a)(b)(c) itself, where nothing is actually
    gone) never does; a genuine removal (e.g. (a)(b)(c) -> (a)(b), where
    what used to be (c) is actually gone) always does, regardless of
    whether the removal also shifted every surviving item's own letter.

    No attempt is made to RESTORE anything -- unlike `repair_heading`'s
    heading case, a reviewer or the model can legitimately add/remove/
    reletter sub-items, so there is no single safe "put back what was
    there" answer here; this only ever surfaces the signal.
    """
    if not isinstance(heading_text, str) or not heading_text.strip():
        return False
    if not isinstance(old_full_text, str) or not isinstance(new_text, str):
        return False

    section_number = _clause_number_for_break_check(heading_text)
    old_counts = _subclause_marker_counts(old_full_text, section_number, paragraphs_only=True)
    if not old_counts:
        return False
    # The heading's own text is stripped off the new side's front first,
    # but ONLY when its own first line doesn't already classify as a
    # genuine marker on its own (see `_strip_leading_heading_prefix`'s own
    # docstring for why stripping is needed at all) -- a run-in heading
    # restored by `repair_heading`'s case 4 can glue the clause's very
    # first sub-item marker onto the same physical line as the heading,
    # hiding it from this function's own per-line classifier and
    # producing a false "marker missing" warning even though nothing was
    # actually dropped. But a BARE-NUMBER heading (e.g. heading_text
    # ``"6."`` with no title at all) can make its own first numeric child
    # ("6.1 Scope. A.") start with the exact same digits as the heading's
    # own prefix -- stripping unconditionally there would chop "6.1" down
    # to "1" and wrongly report it missing. Only strip when the
    # unstripped first line genuinely fails to classify.
    from app.services.document_processing.sections import _classify_break

    new_stripped = new_text.lstrip() if isinstance(new_text, str) else ""
    new_first_line = new_stripped.split("\n", 1)[0].strip()
    first_line_already_a_marker = bool(
        new_first_line
        and _classify_break(_dummy_subclause_block(new_first_line), section_number, []) is not None
    )
    new_text_for_check = (
        new_text
        if first_line_already_a_marker
        else _strip_leading_heading_prefix(heading_text, new_text)
    )
    new_counts = _subclause_marker_counts(new_text_for_check, section_number, paragraphs_only=False)

    for key, old_count in old_counts.items():
        if new_counts.get(key, 0) < old_count:
            return True
    return False


def heading_dropped(heading_text: str | None, old_full_text: str, final_text: str) -> bool:
    """Read-only sibling of ``repair_heading``, for a reviewer-typed
    ``outcome="modified"`` edit (``operations.record_decision``) that must
    never be rewritten -- the reviewer gets exactly what they typed,
    byte-for-byte, always. Returns ``True`` exactly when ``repair_heading``
    would have landed in its own case 4 (the heading is genuinely missing,
    not merely restyled/restored-from-a-bare-title) -- deliberately
    narrower than "repair_heading would change this text at all", since
    case 2 (bare title, number dropped) is not what this warning means.
    """
    case, _ = _classify_heading(heading_text, old_full_text, final_text)
    return case == "dropped"
