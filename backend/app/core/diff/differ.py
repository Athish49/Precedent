"""Character- and word-level diff engine backed by diff-match-patch.

Produces a list of :class:`Change` objects with absolute character offsets
into both the old and new text strings. Diffs are post-processed with
``diff_cleanupSemantic`` so that a small edit in one clause yields a
localized delta rather than a giant spanning operation.

``mode="word"`` (task 5.1 / plan §8 "Word diff") tokenises both strings on
word/whitespace/punctuation boundaries and diffs at that granularity, using
the classic ``diff_linesToChars`` trick adapted from lines to tokens: each
distinct token is mapped to a single synthetic character, the two token
streams are encoded using those characters, diff-match-patch diffs the
encoded strings, and the result is decoded back to the original token text
before being converted to character offsets. This keeps the ``Change``
shape identical to char mode -- only the granularity of what counts as one
contiguous run differs, so a changed word (or number, or name) comes back
as a single whole-word insert/delete instead of a run of overlapping
character fragments.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Literal

from diff_match_patch import diff_match_patch

# diff-match-patch operation constants
_DELETE = -1
_INSERT = 1
_EQUAL = 0

_OP_MAP: dict[int, Literal["equal", "insert", "delete"]] = {
    _EQUAL: "equal",
    _INSERT: "insert",
    _DELETE: "delete",
}

# Tokeniser for word mode: runs of word characters, runs of whitespace, or a
# single non-word/non-space character (punctuation). This pattern covers
# every character in the input, so concatenating the tokens always
# reconstructs the original string exactly.
_WORD_TOKEN_RE = re.compile(r"\w+|\s+|[^\w\s]")


@dataclass
class Change:
    """One contiguous run of equal, inserted, or deleted characters."""

    op: Literal["equal", "insert", "delete"]
    text: str
    # Offsets in the *old* string (-1 for pure inserts).
    old_start: int
    old_end: int
    # Offsets in the *new* string (-1 for pure deletes).
    new_start: int
    new_end: int


def _tokenize(text: str) -> list[str]:
    return _WORD_TOKEN_RE.findall(text)


def _tokens_to_chars(old_tokens: list[str], new_tokens: list[str]) -> tuple[str, str, list[str]]:
    """Map each distinct token to a single synthetic character.

    This is the ``diff_linesToChars`` trick, adapted from lines to word
    tokens: diff-match-patch's ``diff_main`` operates on arbitrary Unicode
    strings, so representing each token as one character lets the existing
    char-level Myers diff do token-level diffing for free.
    """
    token_array: list[str] = [""]  # index 0 unused; chr(0) is avoid-worthy
    token_hash: dict[str, str] = {}

    def encode(tokens: list[str]) -> str:
        chars: list[str] = []
        for tok in tokens:
            char = token_hash.get(tok)
            if char is None:
                token_array.append(tok)
                char = chr(len(token_array) - 1)
                token_hash[tok] = char
            chars.append(char)
        return "".join(chars)

    old_chars = encode(old_tokens)
    new_chars = encode(new_tokens)
    return old_chars, new_chars, token_array


def _decode_diffs(
    raw_diffs: list[tuple[int, str]], token_array: list[str]
) -> list[tuple[int, str]]:
    """Map each encoded-character diff back to its original token text."""
    decoded: list[tuple[int, str]] = []
    for op_code, chars in raw_diffs:
        text = "".join(token_array[ord(c)] for c in chars)
        decoded.append((op_code, text))
    return decoded


def _changes_from_diffs(raw_diffs: list[tuple[int, str]]) -> list[Change]:
    """Convert a list of (op_code, text) diff-match-patch tuples -- already
    in terms of real text, not encoded chars -- into absolute-offset
    :class:`Change` objects."""
    changes: list[Change] = []
    old_cursor = 0
    new_cursor = 0

    for op_code, text in raw_diffs:
        length = len(text)
        op = _OP_MAP[op_code]

        if op == "equal":
            changes.append(
                Change(
                    op="equal",
                    text=text,
                    old_start=old_cursor,
                    old_end=old_cursor + length,
                    new_start=new_cursor,
                    new_end=new_cursor + length,
                )
            )
            old_cursor += length
            new_cursor += length

        elif op == "delete":
            changes.append(
                Change(
                    op="delete",
                    text=text,
                    old_start=old_cursor,
                    old_end=old_cursor + length,
                    new_start=-1,
                    new_end=-1,
                )
            )
            old_cursor += length

        else:  # insert
            changes.append(
                Change(
                    op="insert",
                    text=text,
                    old_start=-1,
                    old_end=-1,
                    new_start=new_cursor,
                    new_end=new_cursor + length,
                )
            )
            new_cursor += length

    return changes


def diff(
    old_text: str,
    new_text: str,
    mode: Literal["char", "word"] = "char",
    *,
    cleanup: bool = True,
) -> list[Change]:
    """Compute a diff between *old_text* and *new_text*.

    The diff is semantically cleaned up so that changes are aligned on
    word/sentence boundaries where possible, keeping deltas localised.

    Parameters
    ----------
    old_text:
        The original text.
    new_text:
        The revised text.
    mode:
        ``"char"`` (default) diffs at the character level, same as before
        this parameter existed. ``"word"`` tokenises on
        ``\\w+|\\s+|[^\\w\\s]`` and diffs at that granularity (the
        ``diff_linesToChars`` trick, adapted to tokens), so a changed word
        comes back as one whole-word change rather than a run of
        overlapping character fragments. Either way the returned
        :class:`Change` objects carry real, absolute character offsets.
    cleanup:
        ``True`` (default, today's long-standing behaviour) runs
        ``diff_cleanupSemantic`` as described above. ``False`` skips that
        pass entirely. ``diff_cleanupSemantic`` doesn't split tokens, but
        it DOES merge/absorb short "equal" runs sitting between two
        nearby edits into one of the adjacent edit regions -- harmless for
        most callers, but actively destructive for
        ``docx_reader.align_document``'s own alignment call, where dense
        runs of short edits (e.g. consecutive invisible `w:numPr`-numbered
        heading gaps) can otherwise swallow a short genuinely-equal run of
        real, legitimately shared text into a neighbouring op and leave it
        wrongly unmapped. Every other caller keeps relying on the default.

    Returns
    -------
    list[Change]
        Ordered sequence of :class:`Change` objects covering the full span
        of both strings. ``old_start``/``old_end`` are ``-1`` for ``"insert"``
        operations; ``new_start``/``new_end`` are ``-1`` for ``"delete"``
        operations.
    """
    dmp = diff_match_patch()
    dmp.Diff_Timeout = 0

    if mode == "word":
        old_tokens = _tokenize(old_text)
        new_tokens = _tokenize(new_text)
        old_chars, new_chars, token_array = _tokens_to_chars(old_tokens, new_tokens)
        # checklines=False: the encoded strings pack one token per
        # character, including characters that happen to equal '\n'
        # (chr(10)) once there are more than 10 distinct tokens. diff_main's
        # line-mode pre-pass (checklines=True, the default) splits input on
        # literal '\n' before diffing, which would corrupt the token
        # encoding. This mirrors the standard diff_linesToChars recipe,
        # which always diffs its char-encoded strings with checklines=False.
        raw_diffs = dmp.diff_main(old_chars, new_chars, False)
        # cleanupSemantic runs on the *encoded* (one-char-per-token) diff,
        # not after decoding. Each encoded character is an indivisible
        # token, so cleanupSemantic's common-prefix/suffix boundary shifts
        # can only move whole tokens between adjacent runs -- never bleed
        # into the middle of a token the way they would on real text (e.g.
        # shifting a shared trailing "s" out of "days"/"months" and into
        # the following equal run). This deliberately departs from the
        # textbook diff_linesToChars order (decode, then cleanup) because
        # that order is only safe when the cleanup heuristics are meant to
        # key off real text content -- here the whole point of word mode is
        # that a change never fragments a token.
        if cleanup:
            dmp.diff_cleanupSemantic(raw_diffs)
        raw_diffs = _decode_diffs(raw_diffs, token_array)
    else:
        raw_diffs = dmp.diff_main(old_text, new_text)
        if cleanup:
            dmp.diff_cleanupSemantic(raw_diffs)

    return _changes_from_diffs(raw_diffs)


def changes_to_json(original: str, revised: str) -> list[dict]:
    """Word-mode diff *original* against *revised* and return the result as
    a list of plain (JSON-serialisable) ``Change`` dicts -- the shape
    ``Redline.tracked_changes`` is stored/returned in. Shared by
    ``app.services.redline.operations`` and
    ``scripts/backfill_heading_repair.py``, which must compute tracked
    changes exactly the same way a fresh generation would."""
    return [asdict(c) for c in diff(original, revised, mode="word")]
