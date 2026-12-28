"""Template-substitution eligibility for a rule's fallback rungs.

Task 6.2 / N16 (part 1), plan (D11): when a fallback rung's canonical
language differs from the rule's rung-0 (preferred) language only by a
handful of small, localized edits -- a number, a date, a defined term --
the redline for that rung can be produced by substituting those edits
directly into the preferred text, instead of asking the model to draft it
from scratch (that full substitution step is task 6.4; this task only
decides *eligibility* and produces the substitution list it would need).

Eligibility (plan's own threshold): a rung is eligible when there are at
most 3 changed spans (hunks) between rung0 and rung-n's canonical text, AND
the total changed token count is at most 15% of rung0's own token count.
Anything past either threshold means the rung was effectively rewritten,
not parametrically tweaked, so template substitution is not safe -- task
6.4 falls back to a full LLM call for those.
"""

from __future__ import annotations

import re
import uuid

from app.core.diff import differ
from app.services.redline import anchors, glossary

# Word-token count for the 15% threshold and for sizing a changed hunk.
# Deliberately narrower than differ's own word-mode tokenizer (which also
# emits whitespace/punctuation tokens so it can reconstruct the original
# string exactly) -- here we only want to count *words*, so a change that
# is purely whitespace or a stray comma does not inflate the changed-token
# count or the eligibility denominator.
_WORD_RE = re.compile(r"\w+")

# Eligibility thresholds (plan §D11).
_MAX_HUNKS = 3
_MAX_CHANGED_FRACTION = 0.15


def _word_count(text: str) -> int:
    return len(_WORD_RE.findall(text))


def _context_tail(text: str, n: int = 3) -> str:
    """Roughly the last *n* words of *text* (empty string if *text* is empty)."""
    words = text.split()
    return " ".join(words[-n:])


def _context_head(text: str, n: int = 3) -> str:
    """Roughly the first *n* words of *text* (empty string if *text* is empty)."""
    words = text.split()
    return " ".join(words[:n])


def template_substitutions(rung0_text: str, rung_n_text: str) -> list[dict] | None:
    """Word-diff *rung0_text* against *rung_n_text* and return the
    substitution list if the rung qualifies for template-based substitution,
    else ``None``.

    Each returned dict is ``{"before": str, "deleted": str, "inserted": str,
    "after": str}`` -- one per contiguous changed hunk, in order of
    appearance, with ``before``/``after`` roughly 3 words of unchanged
    context immediately surrounding the hunk (empty string at the very
    start/end of the text), and ``deleted``/``inserted`` the hunk's own text
    from rung0 and rung-n respectively (either may be empty, for a
    pure-insert or pure-delete hunk).
    """
    changes = differ.diff(rung0_text, rung_n_text, mode="word")

    # Group consecutive non-equal Change objects into hunks, remembering the
    # equal-run text immediately before/after each hunk for context.
    hunks: list[dict] = []
    current: dict | None = None
    preceding_equal = ""

    for change in changes:
        if change.op == "equal":
            if current is not None:
                current["after"] = change.text
                hunks.append(current)
                current = None
            preceding_equal = change.text
            continue

        if current is None:
            current = {"before": preceding_equal, "deleted": "", "inserted": "", "after": ""}
        if change.op == "delete":
            current["deleted"] += change.text
        else:  # insert
            current["inserted"] += change.text

    if current is not None:
        current["after"] = ""
        hunks.append(current)

    if len(hunks) > _MAX_HUNKS:
        return None

    changed_tokens = sum(_word_count(h["deleted"]) + _word_count(h["inserted"]) for h in hunks)
    total_tokens = _word_count(rung0_text)
    # total_tokens == 0 (empty rung0_text) can only happen with no real
    # changed tokens either (nothing to diff against), so this never divides
    # by zero while still rejecting a genuinely empty rung0.
    fraction_changed = changed_tokens / total_tokens if total_tokens else 1.0
    if fraction_changed > _MAX_CHANGED_FRACTION:
        return None

    return [
        {
            "before": _context_tail(h["before"]),
            "deleted": h["deleted"],
            "inserted": h["inserted"],
            "after": _context_head(h["after"]),
        }
        for h in hunks
    ]


# ---------------------------------------------------------------------------
# Memoization.
#
# Decision for the Playbook pillar's owner (see this task's final report):
# plan §R8 says this should be "computed at publish time" -- i.e. persisted
# once on the playbook version row rather than recomputed per call. That
# would need a new column on a playbook-side table (and an invalidation
# story on republish), which is out of scope for this task (no playbook/
# migration files are owned here). This cache is a stand-in: a plain
# in-process dict keyed by (playbook_version_id, position_id), NOT a
# substitute for real publish-time persistence -- it is empty again on every
# process restart and is never invalidated by a republish (there is nothing
# to invalidate: a new rung text simply gets a new position_id, or, if an
# existing position row's language were ever mutated in place rather than
# versioned, this cache would silently serve the stale substitution list for
# it).
# ---------------------------------------------------------------------------

_cache: dict[tuple[uuid.UUID, uuid.UUID], list[dict] | None] = {}


def cached_template_substitutions(
    playbook_version_id: uuid.UUID,
    position_id: uuid.UUID,
    rung0_text: str,
    rung_n_text: str,
) -> list[dict] | None:
    """:func:`template_substitutions`, memoized by ``(playbook_version_id,
    position_id)`` -- the pair that identifies this specific rung's text
    pairing (a given fallback position belongs to exactly one rule, which
    belongs to exactly one playbook version, and its ``language`` is fixed
    until a new version is published with a new position row/id).
    """
    key = (playbook_version_id, position_id)
    if key in _cache:
        return _cache[key]
    result = template_substitutions(rung0_text, rung_n_text)
    _cache[key] = result
    return result


def clear_template_cache() -> None:
    """Reset the in-process memoization cache. Test-only helper, also
    useful if a caller ever needs to force recomputation within one process
    (e.g. after an in-place playbook edit in a dev/test environment)."""
    _cache.clear()


# ---------------------------------------------------------------------------
# Task 6.4 / N16 (part 2): substitution transfer and verbatim eligibility
# ---------------------------------------------------------------------------

# A hunk's "before"/"deleted"/"after" (or "inserted") parts are joined with
# a single space to build an anchors.apply_edits find/replace string --
# except immediately before a closing/narrow punctuation mark, where the
# source text never actually has a space (e.g. hunk {"after": ", without
# regard"} must not become "Delaware , without regard"). This is a plain
# heuristic, not a tokenizer: it only strips the one space this joining
# scheme itself introduces before leading punctuation.
_LEADING_PUNCT_RE = re.compile(r"\s+([,.;:!?)\]])")


def _join_hunk_parts(*parts: str) -> str:
    text = " ".join(part for part in parts if part)
    return _LEADING_PUNCT_RE.sub(r"\1", text)


def apply_substitutions(
    base_text: str, substitutions: list[dict]
) -> tuple[str, list[anchors.EditError]]:
    """Apply :func:`template_substitutions`' hunks onto *base_text* as
    anchored edits (plan §R8: "apply the substitutions to the final
    replacement text ... using 3 tokens of context per anchor").

    *base_text* is the FINAL replacement text -- i.e. rung 0's own
    already contract-adapted wording (party names/defined terms already
    substituted in by the model, or by this same function for an earlier
    rung), not the generic playbook ``rung0_text`` the hunks were diffed
    against. Each hunk's ``before``/``after`` (already ~3 words of
    context from :func:`template_substitutions`) pad the ``find``/
    ``replace`` strings so the anchor is specific enough to be
    unambiguous in ordinary clause text.

    Matching/application is delegated entirely to
    ``anchors.apply_edits`` -- the same exact-then-normalised matcher,
    the same per-edit ``not_found``/``ambiguous``/``overlap`` failure
    modes -- rather than reimplementing anchor resolution here.

    Returns ``(new_text, errors)`` exactly as ``anchors.apply_edits``.
    Callers (task 6.4's ``generate.py`` wiring) treat ANY non-empty
    ``errors`` as "this rung's template transfer failed" and discard
    ``new_text`` entirely in favour of a per-rung LLM call, rather than
    persisting a partially-templated alternative -- a hunk-by-hunk
    partial apply would risk silently mixing templated and stale text
    within one alternative (plan §0 item 10: fail safe, never guess).
    """
    edits = [
        {
            "find": _join_hunk_parts(
                hunk.get("before", ""), hunk.get("deleted", ""), hunk.get("after", "")
            ),
            "replace": _join_hunk_parts(
                hunk.get("before", ""), hunk.get("inserted", ""), hunk.get("after", "")
            ),
        }
        for hunk in substitutions
    ]
    return anchors.apply_edits(base_text, edits)


def verbatim_eligible(target_text: str, candidate_text: str) -> bool:
    """True when *candidate_text* -- a fallback rung's own canonical
    playbook language, used AS IS with no LLM adaptation and no template
    substitution at all -- could safely replace *target_text* wholesale.

    Plan §R8 "Verbatim path": safe only when every defined term (N2's
    real glossary, ``glossary.defined_terms``) found in *target_text*
    also appears, verbatim, in *candidate_text* -- otherwise swapping in
    the rung's own generic wording would silently drop a term the
    contract actually defines and uses elsewhere (plan §0 item 10: never
    guess). A *target_text* that defines no terms at all trivially
    passes this check (nothing to lose) -- callers are responsible for
    the OTHER half of plan §R8's verbatim condition ("N10 replaces a
    whole sub-clause", i.e. the generation target is a genuine nested
    child the N10/targeting.py walk narrowed down to, not just any
    clause): this function only ever answers the N2 half. See task
    6.4's own report for why that narrowing (``target_text is not
    None`` at the call site) matters -- without it, a clause that simply
    defines no terms locally would vacuously pass this check for every
    rung, which is correct per the letter of the N2 check but not a
    safe green light on its own.

    ``glossary.defined_terms`` only sees terms *defined* in *target_text*
    (the ``"X" means ...`` / ``(the "X")`` patterns), never terms merely
    *used* there without a local definition -- a known, accepted N2
    limitation (not something this function or task re-derives).
    """
    terms = glossary.defined_terms(target_text)
    return all(term in candidate_text for term in terms)
