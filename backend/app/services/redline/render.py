"""S3 render step — turn LLM replacement_text into tracked changes and
run non-interference check (T-048).
"""

from __future__ import annotations

from dataclasses import dataclass

from app.core.diff.differ import Change, diff
from app.schemas.analysis import FlagDTO


class NonInterferenceError(Exception):
    pass


@dataclass
class RenderResult:
    tracked_changes: list[Change]
    interference_detected: bool  # True when a change falls outside the flagged span
    unanchored: bool = False  # True when the flag's span couldn't be rebased onto the clause


def render(
    original_text: str,
    replacement_text: str,
    flag: FlagDTO,
    *,
    clause_char_start: int,
    strict: bool = False,
    allowed_span: tuple[int, int] | None = None,
) -> RenderResult:
    """*allowed_span* (task 5.10 / P2-A part 2): the ``[start, end)`` region
    (clause-relative -- same coordinate space ``clause_char_start`` rebases
    ``flag.char_start``/``char_end`` into) a change is allowed to fall
    inside without counting as interference. ``None`` (the default) keeps
    this function's pre-5.10 behaviour exactly -- the flag's own rebased
    ``[char_start, char_end)`` is used as that region, same as before this
    parameter existed. A caller passes an explicit, wider span (e.g.
    ``anchors.sentence_bounds`` around the flag's quote, or the whole
    target span for a wholesale rung-0 rewrite) to admit an edit that lands
    just outside the flag's own narrow span but still within the region the
    caller has decided is legitimately in play.
    """
    tracked_changes = diff(original_text, replacement_text, mode="word")

    if flag.char_start is None or flag.char_end is None:
        return RenderResult(
            tracked_changes=tracked_changes, interference_detected=False, unanchored=True
        )

    # flag.char_start/char_end are whole-contract offsets (S2); rebase them
    # onto clause.text, whose offsets start at 0, before comparing against
    # tracked_changes (which are also in clause-relative coordinates).
    char_start = flag.char_start - clause_char_start
    char_end = flag.char_end - clause_char_start

    if char_start < 0 or char_end > len(original_text) or char_start > char_end:
        return RenderResult(
            tracked_changes=tracked_changes, interference_detected=False, unanchored=True
        )

    allow_start, allow_end = allowed_span if allowed_span is not None else (char_start, char_end)

    interference_detected = False
    old_cursor = 0  # tracks position in old text as we walk the change list

    for change in tracked_changes:
        if change.op == "equal":
            old_cursor = change.old_end
        elif change.op == "delete":
            if change.old_start < allow_start or change.old_end > allow_end:
                interference_detected = True
                break
            old_cursor = change.old_end
        else:  # insert — locate it in old coordinates by current cursor
            insert_pos = old_cursor
            if insert_pos < allow_start or insert_pos > allow_end:
                interference_detected = True
                break
            # inserts don't advance old_cursor

    if interference_detected and strict:
        raise NonInterferenceError(
            f"Redline change falls outside allowed region [{allow_start}, {allow_end}]"
        )

    return RenderResult(
        tracked_changes=tracked_changes, interference_detected=interference_detected
    )
