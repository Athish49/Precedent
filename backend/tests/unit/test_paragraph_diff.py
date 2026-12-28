"""Unit + property tests for `app.services.export.paragraph_diff`."""

from __future__ import annotations

import random

from app.services.export.paragraph_diff import diff_paragraphs


def _reconstruct_new_paragraphs(ops) -> list[str]:
    """Mirrors the real caller's own reconstruction rule: paired -> its own
    `new_text`; delete_paragraph -> nothing; insert_paragraph -> its own
    `new_text`. In op order, this must reproduce the new text's own
    paragraph sequence exactly."""
    out = []
    for op in ops:
        if op.kind == "delete_paragraph":
            continue
        out.append(op.new_text)
    return out


def test_identical_text_pairs_every_paragraph_with_no_deletes_or_inserts():
    text = "Heading.\n\nBody paragraph one.\n\nBody paragraph two.\n\n"
    ops = diff_paragraphs(text, text)
    assert [op.kind for op in ops] == ["paired", "paired", "paired"]
    assert _reconstruct_new_paragraphs(ops) == [
        "Heading.",
        "Body paragraph one.",
        "Body paragraph two.",
    ]


def test_full_rewrite_deletes_old_body_and_inserts_new_body():
    old = "2. Services\n\nBody para one.\n\nBody para two.\n\n"
    new = "2. Services\n\nCompletely new body language here.\n\n"
    ops = diff_paragraphs(old, new)
    kinds = [op.kind for op in ops]
    assert kinds[0] == "paired"  # heading survives
    assert kinds.count("delete_paragraph") == 2
    assert kinds.count("insert_paragraph") == 1
    assert _reconstruct_new_paragraphs(ops) == [
        "2. Services",
        "Completely new body language here.",
    ]


def test_whole_delete_removes_every_body_paragraph():
    old = "Heading.\n\nBody one.\n\nBody two.\n\n"
    new = "Heading.\n\n"
    ops = diff_paragraphs(old, new)
    assert [op.kind for op in ops] == ["paired", "delete_paragraph", "delete_paragraph"]
    assert _reconstruct_new_paragraphs(ops) == ["Heading."]


def test_paragraph_merge_pairs_one_side_and_deletes_the_other():
    old = "Heading.\n\nParagraph A text here.\n\nParagraph B text here.\n\n"
    new = "Heading.\n\nParagraph A text here. Paragraph B text here.\n\n"
    ops = diff_paragraphs(old, new)
    kinds = [op.kind for op in ops]
    assert kinds.count("delete_paragraph") == 1
    assert kinds.count("paired") == 2
    assert _reconstruct_new_paragraphs(ops) == [
        "Heading.",
        "Paragraph A text here. Paragraph B text here.",
    ]


def test_paragraph_split_pairs_one_side_and_inserts_the_other():
    old = "Heading.\n\nSentence one. Sentence two continues.\n\n"
    new = "Heading.\n\nSentence one.\n\nSentence two continues.\n\n"
    ops = diff_paragraphs(old, new)
    kinds = [op.kind for op in ops]
    assert kinds.count("insert_paragraph") == 1
    assert kinds.count("paired") == 2
    assert _reconstruct_new_paragraphs(ops) == [
        "Heading.",
        "Sentence one.",
        "Sentence two continues.",
    ]


def test_unrelated_paragraphs_never_pair_even_when_nothing_else_is_cheaper():
    old = (
        "The quick brown fox jumps over the lazy dog in the park today.\n\n"
        "Second paragraph about something else entirely unrelated.\n\n"
    )
    new = (
        "A totally different sentence about financial reporting obligations "
        "under this agreement.\n\n"
    )
    ops = diff_paragraphs(old, new)
    assert [op.kind for op in ops] == [
        "delete_paragraph",
        "delete_paragraph",
        "insert_paragraph",
    ]


def test_lightly_edited_paragraph_pairs_rather_than_delete_insert():
    old = "Heading.\n\nThe Term shall be 12 months from the Effective Date.\n\n"
    new = "Heading.\n\nThe Term shall be 24 months from the Effective Date.\n\n"
    ops = diff_paragraphs(old, new)
    assert [op.kind for op in ops] == ["paired", "paired"]


def test_trailing_and_leading_whitespace_is_stripped_per_paragraph():
    old = "Heading.\n\n  Body with leading/trailing spaces.  \n\n"
    ops = diff_paragraphs(old, old)
    for op in ops:
        assert op.new_text == op.new_text.strip() if op.new_text else True
    # old_char_start/end point at the STRIPPED span, not the raw slice.
    body_op = ops[1]
    assert (
        old[body_op.old_char_start : body_op.old_char_end] == "Body with leading/trailing spaces."
    )


def test_empty_input_produces_no_ops():
    assert diff_paragraphs("", "") == []


def test_ops_in_order_cover_every_new_paragraph_exactly_once():
    old = "A.\n\nB.\n\nC.\n\n"
    new = "A.\n\nX.\n\nC.\n\n"
    ops = diff_paragraphs(old, new)
    new_indices = [op.new_para_index for op in ops if op.new_para_index is not None]
    assert new_indices == [0, 1, 2]


# ---------------------------------------------------------------------------
# Randomized reconstruction property.
# ---------------------------------------------------------------------------

_VOCAB = [
    "alpha",
    "beta",
    "gamma",
    "delta",
    "epsilon",
    "zeta",
    "eta",
    "theta",
    "iota",
    "kappa",
    "the",
    "shall",
    "party",
    "agreement",
]


def _rand_para(rng: random.Random, words: int = 6) -> str:
    return " ".join(rng.choice(_VOCAB) for _ in range(words)) + "."


def test_reconstruction_property_randomized():
    """For many randomized old/new paragraph lists (some paragraphs
    identical, some lightly edited, some wholly different, some removed,
    some added), applying the reported ops back in order -- paired -> its
    own new_text; delete_paragraph -> nothing; insert_paragraph -> its own
    new_text -- must reconstruct new_text's own paragraph sequence exactly.
    """
    rng = random.Random(12345)
    failures: list[str] = []
    for _trial in range(300):
        n_old = rng.randint(1, 6)
        old_paras = [_rand_para(rng, rng.randint(3, 10)) for _ in range(n_old)]
        new_paras: list[str] = []
        for p in old_paras:
            r = rng.random()
            if r < 0.5:
                new_paras.append(p)  # unchanged
            elif r < 0.7:
                new_paras.append(p + " extra words appended here now.")  # lightly edited
            elif r < 0.85:
                pass  # removed
            else:
                new_paras.append(p)
                new_paras.append(_rand_para(rng))  # add a wholly new one after
        if rng.random() < 0.3 and new_paras:
            new_paras.insert(rng.randint(0, len(new_paras)), _rand_para(rng))

        old_text = "\n\n".join(old_paras) + "\n\n"
        new_text = "\n\n".join(new_paras) + "\n\n" if new_paras else ""

        ops = diff_paragraphs(old_text, new_text)
        reconstructed = _reconstruct_new_paragraphs(ops)
        if reconstructed != new_paras:
            failures.append(f"old={old_paras!r} new={new_paras!r} got={reconstructed!r}")

    assert not failures, "\n".join(failures[:5])
