"""Flag dedupe key and cross-layer merge (task 1.1; plan X0).

``flag.dedup_key`` backs ``uq_flag_run_dedup_key`` (migration M1), which
replaces the old COALESCE-based ``uq_flag_run_clause_rule_redline`` (NULLs
collided there, so it was violated by, among other things, Layer 1 emitting
one flag per regex/phrase match on the same red line/clause). Layer 1 now
collapses its own same-red-line matches before this module ever sees them
(``layer1_structural._red_line_flag``); ``merge_duplicates`` here is the
final backstop ``service.analyze`` runs over *every* flag -- across Layer 1,
Layer 2 and the dependency pass -- right before persisting, so no input
shape can produce two rows sharing ``(analysis_run_id, dedup_key)``.

Corrected (verified directly against real production data, which this
module's original four-part key was already live against): when
``rule_key`` and ``red_line_id`` are both ``None``, the first three parts
alone cannot tell two genuinely different findings apart. This is exactly
the shape of every Layer 2 free-text finding (``flag_type IN
('high_risk','vague',...)`` with no attached playbook rule,
``layer2_content.py``'s ``_to_flags``) -- two such findings on the same
clause used to collide and get silently collapsed by ``merge_duplicates``,
discarding one's entire explanation. A hash of ``detail["explanation"]`` is
appended as a fifth component only in that one case; every other flag
shape (anything with a real ``rule_key`` or ``red_line_id``) is completely
unaffected, so a genuine same-rule/same-red-line repeat (Layer 1's old
regex-duplicate behaviour) still collapses exactly as before.

Each ``analyze()`` call writes its flags under a brand-new ``analysis_run``
row (``service.py``, ``run.id`` fresh every call) and ``uq_flag_run_dedup_key``
is scoped to ``(analysis_run_id, dedup_key)`` -- so this key never needs to
match anything from a different, earlier run; only internal self-consistency
within one ``analyze()`` call matters.

This module's ``dedup_key`` and migration 027's SQL backfill compute
independently (migrations must not import application code) -- keep them in
sync by hand if either changes. They do not need to produce byte-identical
hashes for the same reason noted above (never compared across runs);
027's own disambiguation is a one-time historical fix for rows already in
the database before this correction, not an attempt to reproduce this
exact formula for new rows.
"""

from __future__ import annotations

import hashlib
from typing import Any

from app.services.contract_analysis.models import VALID_ZONES

_ZONE_RANK = {zone: rank for rank, zone in enumerate(VALID_ZONES)}
_SEVERITY_RANK = {"low": 0, "medium": 1, "high": 2}


def dedup_key(flag: Any) -> str:
    """``flag_type|clause_key|rule_key|red_line_id``, with each missing
    part replaced by a fixed placeholder so two flags that are both
    missing the same part still collide (mirroring the SQL backfill) --
    except when ``rule_key`` and ``red_line_id`` are both missing, where a
    fifth component (a hash of the finding's own explanation text) is
    appended, since nothing else in the tuple can tell two distinct
    free-text findings apart.
    """
    clause_key = getattr(flag, "clause_key", None)
    rule_key = getattr(flag, "rule_key", None)
    red_line_id = getattr(flag, "red_line_id", None)
    parts = [
        flag.flag_type,
        str(clause_key) if clause_key is not None else "contract",
        rule_key if rule_key is not None else "-",
        str(red_line_id) if red_line_id is not None else "-",
    ]
    if rule_key is None and red_line_id is None:
        detail = getattr(flag, "detail", None) or {}
        explanation = detail.get("explanation")
        if explanation:
            parts.append(hashlib.sha256(explanation.encode("utf-8")).hexdigest()[:16])
    return "|".join(parts)


def _rank(flag: Any) -> tuple[int, int]:
    """Worst-zone-first, then worst-severity, for picking which duplicate
    survives a merge. Unrecognised/missing values rank below every real
    one rather than raising, so a malformed flag never wins over a
    well-formed duplicate.
    """
    return (
        _ZONE_RANK.get(getattr(flag, "zone", None), -1),
        _SEVERITY_RANK.get(getattr(flag, "severity", None), -1),
    )


def _span(flag: Any) -> dict[str, object]:
    detail = getattr(flag, "detail", None) or {}
    return {
        "char_start": flag.char_start,
        "char_end": flag.char_end,
        "matched_text": detail.get("matched_text"),
    }


def merge_duplicates(flags: list[Any]) -> list[Any]:
    """Collapse *flags* so at most one survives per ``dedup_key``.

    Grouping preserves first-seen order of each key. A group of one is
    returned untouched. A group of more than one keeps whichever member
    has the worst zone/severity (``_rank``); every member's match
    (including the kept one's) becomes one ``{char_start, char_end,
    matched_text}`` entry in the kept flag's ``detail["spans"]``, in
    original order, and the kept flag's own ``char_start``/``char_end`` is
    overwritten with the *first* span's -- not necessarily the kept
    member's own original offsets, per the X0 spec.
    """
    groups: dict[str, list[Any]] = {}
    order: list[str] = []
    for f in flags:
        key = dedup_key(f)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(f)

    merged: list[Any] = []
    for key in order:
        members = groups[key]
        if len(members) == 1:
            merged.append(members[0])
            continue
        kept = max(members, key=_rank)
        spans = [_span(m) for m in members]
        first = spans[0]
        kept.detail = {**(getattr(kept, "detail", None) or {}), "spans": spans}
        kept.char_start = first["char_start"]
        kept.char_end = first["char_end"]
        merged.append(kept)
    return merged
