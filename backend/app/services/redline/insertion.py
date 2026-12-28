"""Task 9.7 / plan §R5, §R6: the N6 insertion BUILDER -- the deterministic,
no-LLM text/anchor/numbering logic for a brand-new clause inserted to cover
a red ``missing`` flag that passed task 9.6's five-condition gate
(``app.services.redline.insertion_gate.evaluate_insertion_gate``).

This module only builds; it never touches the database and never decides
*whether* to insert -- that is entirely the gate's job (task 9.6, already
done) and ``generate.py``'s allowlist check (task 9.7's own call-out, the
only other piece of this task). ``build_insertion`` returns ``None``
whenever it cannot find a safe anchor or has no real rung-0 text to work
with, which the caller must treat as "do nothing" (ground rule 6: a false
insert is worse than a missed one), never as "insert something empty".

Anchor (plan §R5 "Insertion design", verbatim):

    Anchor: after the last level-1 clause whose family is adjacent in
    taxonomy order; else before `signature_block`; else after the General
    section.

"Adjacent in taxonomy order" is read here as "the nearest *present*
family, by ``clause_family.sort_order``, that sorts before the missing
family" -- not strictly the next literal ``sort_order`` slot (10 apart in
migration 010/016's table), since almost no real contract contains every
one of the ~29 canonical families, and requiring an exact one-slot gap
would make this branch fail on nearly every real document, defeating the
anchor's own purpose. This is a deliberate, named interpretation beyond
the plan's literal wording -- flagged again in the task report.

"The General section" has no ``clause_family`` row of its own (the
taxonomy has no ``general``/``miscellaneous`` key -- see
``seed/playbooks/data/halcyon/taxonomy.yaml``'s ``expected_families``);
plan §R5's own root-cause section describes exactly this shape ("untitled
run-in children under 'GENERAL PROVISIONS' become `other`"). So "the
General section" is read here as the one level-1 clause whose own
title/heading_text names "general" as a whole word -- the same
word-token-containment style ``insertion_gate._heading_matches_family``
already uses for its own heading check, never a fuzzy match (same
rationale as that module's own comment on why fuzzy matching was tried and
dropped). More than one such heading is ambiguous and, like
``insertion_gate``'s own ambiguous-heading-match case, resolves to "no
anchor" (``None``) rather than guessing which one.

Numbering (plan §R5, verbatim): "the next top-level number, or
`N.(last+1)` when appending into General. Never renumber, and do not
rewrite cross-references." This module never writes to any existing
clause's ``section_number`` -- it only reads the document's current
numbers to pick a number that does not collide with any of them.

Text (plan §R5, verbatim): "rung-0 language for each `required_rule_keys`
entry, in rule_key order, with party names taken from the `contract_party`
role map." "Rule_key order" is read as lexicographic sort on the rule_key
string itself (deterministic and independent of whatever order the
caller's own list happens to be in), not the DB's arbitrary row order.
Party-name substitution is ``substitute_party_names`` below -- deliberately
narrow (four generic role words, only ever substituted when a real
direction and both labels are known) rather than a general-purpose
find/replace, per ground rule 6.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.core.diff.differ import Change
from app.services.redline import ladder

_LEADING_INT_RE = re.compile(r"^\s*(\d+)")
_GENERAL_RE = re.compile(r"\bgeneral\b", re.IGNORECASE)

# The generic playbook role words this builder knows how to substitute, and
# which "side" of the contract each one names (module docstring). Halcyon's
# own seed playbook language uses exactly these four (grep evidence in the
# task report) -- this is deliberately a short, named list, not a general
# find/replace, so an unrelated word is never touched.
_GENERIC_ROLE_WORDS: tuple[tuple[str, str], ...] = (
    ("vendor", "vendor"),
    ("supplier", "vendor"),
    ("customer", "customer"),
    ("client", "customer"),
)


def _get(obj: Any, name: str, default: Any = None) -> Any:
    return getattr(obj, name, default)


def _top_level(clauses: Sequence[Any]) -> list[Any]:
    return [c for c in clauses if int(_get(c, "level", 1) or 1) == 1]


def _leading_int(section_number: Any) -> int | None:
    if not section_number:
        return None
    m = _LEADING_INT_RE.match(str(section_number))
    return int(m.group(1)) if m else None


def _next_top_level_number(top_level_clauses: Sequence[Any]) -> str | None:
    """The next top-level section number: one past the highest leading
    integer among every level-1 clause's own ``section_number``. ``None``
    (fail-safe, per ground rule 6) when not a single level-1 clause has a
    parseable numeric prefix at all -- there is no numbering scheme here
    to extend safely, so guessing "1" could collide with an existing,
    differently-formatted section.
    """
    numbers = [
        n
        for n in (_leading_int(_get(c, "section_number")) for c in top_level_clauses)
        if n is not None
    ]
    if not numbers:
        return None
    return str(max(numbers) + 1)


def _find_signature_block(top_level_clauses: Sequence[Any]) -> Any | None:
    candidates = [c for c in top_level_clauses if _get(c, "clause_type") == "signature_block"]
    if len(candidates) != 1:
        return None
    return candidates[0]


def _find_general(top_level_clauses: Sequence[Any]) -> Any | None:
    matches = [
        c
        for c in top_level_clauses
        if _GENERAL_RE.search(str(_get(c, "title") or ""))
        or _GENERAL_RE.search(str(_get(c, "heading_text") or ""))
    ]
    if len(matches) != 1:
        return None
    return matches[0]


def _last_clause_of_family(top_level_clauses: Sequence[Any], family: str) -> Any | None:
    matches = [c for c in top_level_clauses if _get(c, "clause_type") == family]
    if not matches:
        return None
    return max(
        matches,
        key=lambda c: (int(_get(c, "char_end", 0) or 0), int(_get(c, "ordinal", 0) or 0)),
    )


@dataclass(frozen=True)
class AnchorResult:
    """One resolved anchor point. ``kind`` is one of ``"adjacent_family"``,
    ``"before_signature_block"`` or ``"after_general"`` -- the three
    fallback levels §R5 names, in that order. ``clause`` is the existing
    clause the new one is anchored against (its last level-1 clause for
    ``adjacent_family``/``after_general``; the signature block itself for
    ``before_signature_block``). ``section_number`` is already computed
    here (it depends on which fallback matched), never recomputed by the
    caller.
    """

    kind: str
    clause: Any
    section_number: str


def resolve_anchor(
    family: str,
    clauses: Sequence[Any],
    family_sort_order: Mapping[str, int],
) -> AnchorResult | None:
    """Plan §R5's three-level anchor fallback (module docstring for the
    exact reading of "adjacent"/"General" used here). Returns ``None`` --
    never a guess -- when none of the three levels finds a safe anchor
    (ground rule 6).
    """
    top = _top_level(clauses)

    target_order = family_sort_order.get(family)
    if target_order is not None:
        preceding = sorted(
            ((order, fam) for fam, order in family_sort_order.items() if order < target_order),
            key=lambda pair: -pair[0],
        )
        for _, fam in preceding:
            last = _last_clause_of_family(top, fam)
            if last is not None:
                number = _next_top_level_number(top)
                if number is None:
                    return None
                return AnchorResult(kind="adjacent_family", clause=last, section_number=number)

    sig = _find_signature_block(top)
    if sig is not None:
        number = _next_top_level_number(top)
        if number is None:
            return None
        return AnchorResult(kind="before_signature_block", clause=sig, section_number=number)

    general = _find_general(top)
    if general is not None:
        general_number = _leading_int(_get(general, "section_number"))
        if general_number is None:
            return None
        prefix = f"{general_number}."
        child_nums: list[int] = []
        for c in clauses:
            sn = _get(c, "section_number")
            if sn and str(sn).startswith(prefix):
                tail = str(sn)[len(prefix) :].split(".")[0]
                if tail.isdigit():
                    child_nums.append(int(tail))
        next_child = (max(child_nums) + 1) if child_nums else 1
        return AnchorResult(
            kind="after_general", clause=general, section_number=f"{general_number}.{next_child}"
        )

    return None


_WORD_RE_CACHE: dict[str, re.Pattern[str]] = {}


def _word_regex(word: str) -> re.Pattern[str]:
    pattern = _WORD_RE_CACHE.get(word)
    if pattern is None:
        pattern = re.compile(rf"\b{re.escape(word)}\b", re.IGNORECASE)
        _WORD_RE_CACHE[word] = pattern
    return pattern


def _match_case(replacement: str, original: str) -> str:
    if original.isupper():
        return replacement.upper()
    if original[:1].isupper():
        return replacement[:1].upper() + replacement[1:]
    return replacement


def substitute_party_names(
    text: str,
    party_role: str | None,
    own_role_label: str | None,
    counterparty_role_label: str | None,
) -> str:
    """Deterministic, no-LLM substitution of the generic 'Vendor'/'Supplier'
    /'Customer'/'Client' role words a playbook's rung-0 ``language`` uses,
    for this contract's own actual party labels (task 1.3/1.4's
    ``own_role_label``/``counterparty_role_label``) -- N6's insertion
    builder has no LLM call to ask to do this instead (module docstring).

    Fail-safe (ground rule 6): an unresolved/ambiguous *party_role*
    (anything other than the literal ``"vendor"``/``"customer"``, which
    covers ``"mutual"`` and ``None``) leaves every generic word completely
    untouched, and a side with no resolved label leaves that side's words
    untouched too -- never a guessed direction.
    """
    if party_role not in ("vendor", "customer"):
        return text
    own_is_vendor = party_role == "vendor"
    result = text
    for word, side in _GENERIC_ROLE_WORDS:
        if side == "vendor":
            label = own_role_label if own_is_vendor else counterparty_role_label
        else:
            label = counterparty_role_label if own_is_vendor else own_role_label
        if not label:
            continue
        pattern = _word_regex(word)
        result = pattern.sub(lambda m, _label=label: _match_case(_label, m.group(0)), result)
    return result


@dataclass(frozen=True)
class InsertionBuilt:
    """One fully-built insertion, ready for ``generate.py`` to persist as a
    ``clause_id=NULL`` ``Redline`` row. ``change`` is the single tracked
    "insert this whole new text" ``Change`` (plan §R5: "a single insert as
    the tracked change") -- never a word-level diff, since there is no
    "before" text to diff against.
    """

    family: str
    section_number: str
    anchor_kind: str
    anchor_clause_id: uuid.UUID | None
    text: str
    change: Change
    rule_keys_used: tuple[str, ...]
    warnings: tuple[str, ...] = ()


def build_insertion(
    *,
    family: str,
    required_rule_keys: Sequence[str],
    rules_by_key: Mapping[str, Any],
    clauses: Sequence[Any],
    family_sort_order: Mapping[str, int],
    family_name: str | None = None,
    party_role: str | None = None,
    own_role_label: str | None = None,
    counterparty_role_label: str | None = None,
) -> InsertionBuilt | None:
    """Build the new clause's anchor, section number and text for *family*.

    Returns ``None`` (fail-safe -- the caller must not insert anything)
    when no anchor can be found (``resolve_anchor``) or when not one of
    *required_rule_keys* resolves to real rung-0 language (an empty
    insertion is worse than none at all).

    *rules_by_key* is the caller's own ``routing.rules_by_rule_key``
    result -- the exact same rule objects already resolved for this run's
    pinned playbook versions, never a fresh lookup.
    """
    anchor = resolve_anchor(family, clauses, family_sort_order)
    if anchor is None:
        return None

    paragraphs: list[str] = []
    used_keys: list[str] = []
    warnings: list[str] = []
    for rule_key in sorted(required_rule_keys):
        rule = rules_by_key.get(rule_key)
        language = ladder.rung0_language(rule)
        if not language:
            warnings.append(f"no_rung0_language:{rule_key}")
            continue
        paragraphs.append(
            substitute_party_names(language, party_role, own_role_label, counterparty_role_label)
        )
        used_keys.append(rule_key)

    if not paragraphs:
        return None

    heading_title = (family_name or family.replace("_", " ")).upper()
    heading = f"{anchor.section_number}. {heading_title}"
    body = "\n\n".join(paragraphs)
    text = f"{heading}\n\n{body}"

    change = Change(
        op="insert", text=text, old_start=-1, old_end=-1, new_start=0, new_end=len(text)
    )

    return InsertionBuilt(
        family=family,
        section_number=anchor.section_number,
        anchor_kind=anchor.kind,
        anchor_clause_id=_get(anchor.clause, "id"),
        text=text,
        change=change,
        rule_keys_used=tuple(used_keys),
        warnings=tuple(warnings),
    )
