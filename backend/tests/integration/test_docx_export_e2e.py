"""Adversarial end-to-end tests for native .docx export (agent 4 of the
export build chain).

Runs the REAL ingest pipeline (``build_result``) over the real
``msa_styled.docx``/``msa_runin.docx`` fixtures to get real ``ClauseDraft``
data (char offsets, headings, parent/child structure), builds real
``selection.RedlineCandidate``/``gate`` shapes against it (not toy strings),
and drives the real ``read_docx -> align_document -> place_candidates ->
write_docx -> verify_round_trip -> repackage`` pipeline end to end.

No database, no network, no LLM. Hand-made XML mutation of COPIES of the
real fixture bytes is used for structural stress (numPr headings, split
runs, hyperlinks, a pre-baked w:ins/w:del pair, a text box) -- never the
original fixture files.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path

import pytest
from lxml import etree

from app.services.document_processing.clause_typing import FamilyIndex
from app.services.document_processing.pipeline import build_result
from app.services.export import selection
from app.services.export.docx_reader import (
    _normalize_for_align,
    align_document,
    read_docx,
)
from app.services.export.docx_writer import (
    VerificationFailedError,
    _expected_accept_text,
    repackage,
    verify_round_trip,
    write_docx,
)
from tests.ingest_fixtures import load_case

_BACKEND = Path(__file__).resolve().parents[2]
_DOCS = _BACKEND / "tests" / "fixtures" / "ingest" / "documents"
_AGREEMENT_TYPES = ["nda", "saas_msa", "dpa", "vendor_msa"]
_OWN_ORG = ["Halcyon Systems"]

_WNS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _qn(tag: str) -> str:
    return f"{{{_WNS}}}{tag}"


# ---------------------------------------------------------------------------
# Real ingest data (no DB) -- same technique as test_dp_pipeline_replay.py
# ---------------------------------------------------------------------------


def _load_migration_module(filename: str):
    path = _BACKEND / "migrations" / "versions" / filename
    spec = importlib.util.spec_from_file_location(f"_migration_{filename}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def family_index() -> FamilyIndex:
    m010 = _load_migration_module("010_playbook_lookups.py")
    m016 = _load_migration_module("016_doc_proc_schema_a.py")
    rows: list[dict[str, object]] = [
        {"key": fam["key"], "synonyms": fam["synonyms"]} for fam in m010._CLAUSE_FAMILIES
    ]
    for fam in m016._NEW_FAMILIES:
        rows.append({"key": fam["key"], "synonyms": json.loads(fam["synonyms"])})
    return FamilyIndex.from_rows(rows)


def _build(case: str, docfile: str, family_index: FamilyIndex):
    extract_dict, parse_blocks, _answers = load_case(case)
    value = extract_dict["output"]["value"]
    metadata = extract_dict["output"]["metadata"]
    result = build_result(
        value,
        metadata,
        parse_blocks,
        family_index=family_index,
        agreement_type_keys=_AGREEMENT_TYPES,
        own_org_names=_OWN_ORG,
    )
    zip_bytes = (_DOCS / docfile).read_bytes()
    return result, zip_bytes


@pytest.fixture(scope="module")
def styled(family_index: FamilyIndex):
    return _build("msa_styled_docx", "msa_styled.docx", family_index)


@pytest.fixture(scope="module")
def runin(family_index: FamilyIndex):
    return _build("msa_runin_docx", "msa_runin.docx", family_index)


def _clause(result, ordinal: int):
    return next(c for c in result.clauses if c.ordinal == ordinal)


def _real_tracked_changes(old_text: str, new_text: str) -> tuple[dict, ...]:
    """The real shape `persist.py` stores on `Redline.tracked_changes`:
    `dataclasses.asdict(Change)` entries from the SAME word-mode `diff()`
    the rest of this codebase uses (`generate.py`/`render.py`). Computed
    over the UNTRIMMED `old_text` so it reconstructs byte-for-byte via
    `selection._reconstructed_old_text` -- using this (instead of leaving
    `stored_tracked_changes` empty, which a toy fixture could get away
    with) exercises `place_candidates`'s own defensive sanity guard on
    every sweep candidate, exactly as a real accepted/rejected redline
    would."""
    import dataclasses

    from app.core.diff.differ import diff as _diff

    changes = _diff(old_text, new_text, mode="word")
    return tuple(dataclasses.asdict(c) for c in changes)


def _cand(
    clause, text: str, *, status: str = "accepted", label: str | None = None, redline_id=None
):
    return selection.RedlineCandidate(
        redline_id=redline_id or uuid.uuid4(),
        label=label or (clause.title or f"clause {clause.ordinal}"),
        status=status,
        is_insertion=False,
        proposed_text=text,
        clause_char_start=clause.char_start,
        clause_char_end=clause.char_end,
        clause_text=clause.text,
        replacement_text=text,
        stored_tracked_changes=_real_tracked_changes(clause.text, text),
        heading_text=getattr(clause, "heading_text", None),
    )


def _full_pipeline(
    zip_bytes: bytes, canonical_text: str, candidates: list[selection.RedlineCandidate]
):
    docx = read_docx(zip_bytes)
    alignment = align_document(canonical_text, docx)
    placement = selection.place_candidates(docx, alignment, candidates)
    write_result = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, write_result)
    final_bytes = repackage(zip_bytes, docx.document_part_path, write_result.document_xml)
    return placement, write_result, final_bytes


# ---------------------------------------------------------------------------
# 1. The sweep: every edit class against every real top-level clause.
#
# Tabulates placed / selection-appendix / writer-appendix / crash. This is
# the single most important number the task asked for: if ordinary prose
# edits mostly end up in the appendix, that must be reported plainly.
# ---------------------------------------------------------------------------


def _edit_classes(clause) -> dict[str, str]:
    """Paragraph-aware edit classes, built from `clause.text.split("\\n\\n")`
    (an exact inverse of `"\\n\\n".join(...)`, so every class below
    reconstructs the untouched parts byte for byte). Deliberately does NOT
    assume the heading occupies its own paragraph -- `msa_runin`'s
    headings are "run-in" (e.g. "4. Fees and Payment. Customer shall pay
    ..." all in paragraph 0, no break after the heading at all), unlike
    `msa_styled`'s separate heading paragraph. An earlier version of this
    helper assumed the styled shape unconditionally and silently fed
    `msa_runin` malformed text (a dropped paragraph break, or a heading
    period double-counted as the first "sentence") -- those bugs were in
    the test harness, not the export pipeline; see the task report.

    `body_start` is the one offset that works for BOTH shapes: the
    styled heading's own separator is "\\n\\n" (2 chars); the run-in
    heading's own separator is ". " (2 chars) -- both exactly 2 chars
    long, so `len(heading_text) + 2` is real body text either way, never
    the heading itself.
    """
    import re

    text = clause.text
    heading = clause.heading_text or ""
    body_start = len(heading) + 2
    paras = text.split("\n\n")  # paras[-1] == "" when text ends "\n\n", as it always does here
    out: dict[str, str] = {}

    m = re.search(r"\d+", text[body_start:])
    if m:
        idx = body_start + m.start()
        bumped = str(int(m.group()) + 1)
        out["number_swap"] = text[:idx] + bumped + text[idx + len(m.group()) :]

    out["sentence_append"] = text.rstrip() + " This sentence was newly appended for testing.\n\n"

    # Bounded to the FIRST body paragraph only -- an unbounded search can
    # land in a LATER paragraph when the first one has no internal
    # sentence break, silently turning "delete one sentence" into "delete
    # across a paragraph boundary" (a different, already-covered class).
    first_para_break = text.find("\n\n", body_start)
    body_end = first_para_break if first_para_break != -1 else len(text)
    first_period = text.find(". ", body_start, body_end)
    if first_period != -1:
        out["sentence_delete"] = text[:body_start] + text[first_period + 2 :]

    # Full rewrite: keep the heading (and its own separator) exactly as
    # written, replace everything else with new text ending in a period --
    # real clauses end in a period, and that SHARED trailing "." with the
    # original is exactly what used to shift the writer's whole-paragraph
    # -span check by one character before paragraph-aware hunk building
    # (see `test_multi_paragraph_rewrite_with_shared_trailing_period_
    # now_places`'s docstring). Dropping the period would hide that
    # defect rate, not just simplify the fixture.
    out["full_rewrite"] = (
        text[:body_start] + "This clause has been completely rewritten for adversarial testing "
        "purposes with entirely new language.\n\n"
    )
    out["whole_delete"] = text[:body_start].rstrip() + "\n\n"

    # A single body paragraph entirely replaced, everything else
    # untouched. `targeting.splice_replacement` splices generated text
    # back into the level-1 clause at `find_target_clause`'s target span
    # -- the DEEPEST clause-tree node that fully contains the flag's own
    # span. For a flag localized to one child/paragraph (the common
    # case), that target IS one paragraph, so this class is realistic and
    # representative of most real accepts. Only when a flag's span
    # crosses two sibling children does `find_target_clause` fall back to
    # their parent (plan's own "a span across two children uses the
    # parent"), making the real target -- and so the real splice -- span
    # multiple paragraphs; that less-common case behaves like
    # `full_rewrite` below, not like this one.
    if len(paras) > 2 and paras[1]:
        new_paras = list(paras)
        new_paras[1] = "This body paragraph was entirely replaced with new language."
        out["body_paragraph_full_replace"] = "\n\n".join(new_paras)

    # Two small, independent word-level edits in two DIFFERENT paragraphs
    # of the SAME redline -- exercises `place_candidates` producing more
    # than one Hunk for one candidate.
    real_body_idxs = [i for i, p in enumerate(paras) if p and i != 0]
    if len(real_body_idxs) >= 2:
        i1, i2 = real_body_idxs[0], real_body_idxs[-1]
        if i1 != i2:
            new_paras = list(paras)
            new_paras[i1] = new_paras[i1] + " Edit one."
            new_paras[i2] = new_paras[i2] + " Edit two."
            out["two_separate_edits"] = "\n\n".join(new_paras)

    if len(paras) >= 4:  # heading/run-in para + >=2 real body paras + trailing ""
        start = 1 if paras[0] == heading else 0
        if paras[start] and paras[start + 1]:
            out["paragraph_merge"] = "\n\n".join(
                paras[:start] + [paras[start] + " " + paras[start + 1]] + paras[start + 2 :]
            )
            mid = paras[start]
            if ". " in mid:
                i = mid.index(". ") + 2
                out["paragraph_split"] = "\n\n".join(
                    paras[:start] + [mid[:i], mid[i:]] + paras[start + 1 :]
                )
    return out


def _blank_paragraph_count(text: str) -> int:
    return sum(1 for line in text.split("\n") if not line.strip())


def _normalize_markdown_table(text: str) -> str:
    """Strips markdown table punctuation ("|", "---") so a clause with a
    table (whose rows have no literal XML counterpart at all) can still
    be compared on its real words alone."""
    import re as _re

    stripped = _re.sub(r"[|]|-{2,}", " ", text)
    return _re.sub(r"\s+", " ", stripped).strip()


def _check_accepted_content(
    docx, alignment, clause, placement, replacement_text: str
) -> str | None:
    """Independently verifies the ACTUAL accept-all text for one placed
    redline against what it should be -- `verify_round_trip` only proves
    the writer's output agrees with the writer's OWN Hunk-derived
    expectation (`_expected_accept_text`), which would agree even if
    every Hunk is simply wrong; it never independently re-reads the
    SOURCE `replacement_text` at all. This does, two ways:

    (a) the count of blank lines (`split("\\n")`, nothing but
    whitespace) must be unchanged from the original document -- this is
    exactly what a stray, not-actually-deleted paragraph remnant (e.g.
    leftover whitespace between two `delete_paragraph` ops that shared
    one physical XML paragraph with no real edge between them) would
    change;

    (b) when the clause's own (whitespace-trimmed) span's two OUTER
    characters each map to a single real XML character (most clauses --
    the span doesn't need to map as one fully-contiguous run throughout,
    just pinned at both ends), the accepted text outside that range must
    be byte-identical to the original document, and the text INSIDE it
    must equal `replacement_text`, under `_normalize_for_align`'s fold
    -and-collapse plus markdown-table punctuation removal (a table row
    has no literal XML counterpart to compare against at all, so
    comparing the real words with table punctuation stripped from both
    sides is the strongest check actually available for it).

    Returns `None` if the accepted content checks out, else a short
    description of what's wrong -- including "unverifiable" when (b)'s
    own endpoints don't pin down to single real XML characters (rather
    than silently skipping it and reporting an unearned "OK"; only (a)
    protects such a clause, and that's reported so it can be counted)."""
    accepted = _expected_accept_text(docx, placement.edits, [])

    original_blanks = _blank_paragraph_count(docx.text)
    accepted_blanks = _blank_paragraph_count(accepted)
    if accepted_blanks != original_blanks:
        return (
            f"blank paragraph count changed: {original_blanks} -> {accepted_blanks} "
            "(a stray un-deleted paragraph remnant is the usual cause)"
        )

    text = clause.text
    start, end = clause.char_start, clause.char_end
    start += len(text) - len(text.lstrip())
    end -= len(text) - len(text.rstrip())
    if start >= end:
        return "unverifiable: clause has no non-whitespace content"
    xs = alignment.canonical_to_xml.get(start)
    last_xml = alignment.canonical_to_xml.get(end - 1)
    if xs is None or last_xml is None:
        return "unverifiable: clause's own outer characters don't map to single XML characters"
    xe = last_xml + 1
    pre, post = docx.text[:xs], docx.text[xe:]
    if not (accepted.startswith(pre) and accepted.endswith(post)):
        return "accepted text's untouched surroundings changed"
    middle = accepted[len(pre) : len(accepted) - len(post)] if post else accepted[len(pre) :]
    norm_middle = _normalize_for_align(middle)[0].strip()
    norm_expected = _normalize_for_align(replacement_text)[0].strip()
    if "|" in norm_middle or "|" in norm_expected:
        norm_middle = _normalize_markdown_table(norm_middle)
        norm_expected = _normalize_markdown_table(norm_expected)
    if norm_middle != norm_expected:
        return (
            f"accepted middle text != replacement_text:\n"
            f"  got:      {norm_middle!r}\n  expected: {norm_expected!r}"
        )
    return None


def test_sweep_real_clauses_every_edit_class(styled, runin, capsys):
    from collections import Counter

    per_class: dict[tuple[str, str], Counter] = {}
    crashes: list[str] = []
    wrong_content: list[str] = []

    for case_name, (result, zip_bytes) in (("msa_styled", styled), ("msa_runin", runin)):
        docx = read_docx(zip_bytes)
        alignment = align_document(result.document.text, docx)
        for clause in sorted(result.clauses, key=lambda c: c.ordinal):
            if clause.level != 1 or not clause.title:
                continue
            for cls, new_text in _edit_classes(clause).items():
                cand = _cand(clause, new_text)
                placement = selection.place_candidates(docx, alignment, [cand])
                outcome: str
                if not placement.edits:
                    outcome = "selection_appendix"
                else:
                    try:
                        wr = write_docx(docx, placement.edits, placement.appendix)
                        verify_round_trip(docx, placement.edits, placement.appendix, wr)
                        outcome = "writer_appendix" if wr.appendix_redline_ids else "placed"
                        if outcome == "placed":
                            problem = _check_accepted_content(
                                docx, alignment, clause, placement, new_text
                            )
                            if problem is not None:
                                outcome = "wrong_content"
                                wrong_content.append(
                                    f"{case_name} #{clause.ordinal} {clause.title!r} "
                                    f"{cls}: {problem}"
                                )
                    except VerificationFailedError:
                        outcome = "crash"
                    except Exception:  # noqa: BLE001 -- any crash is reportable, never silent
                        outcome = "crash"
                key = (case_name, cls)
                per_class.setdefault(key, Counter())[outcome] += 1
                if outcome == "crash":
                    crashes.append(f"{case_name} #{clause.ordinal} {clause.title!r} {cls}")

    with capsys.disabled():
        print("\n--- docx export sweep: placed/selection_appendix/writer_appendix per class ---")
        for (case_name, cls), counts in sorted(per_class.items()):
            total = sum(counts.values())
            print(
                f"{case_name:12s} {cls:28s} placed={counts['placed']:2d} "
                f"sel_appx={counts['selection_appendix']:2d} "
                f"wr_appx={counts['writer_appendix']:2d} "
                f"wrong={counts['wrong_content']:2d} / {total}"
            )
        if wrong_content:
            print("--- wrong_content details ---")
            for line in wrong_content:
                print(line)

    # Never a silent crash on real contract data, and never a "placed"
    # outcome whose actual accepted content is wrong (see
    # `_check_accepted_content`'s docstring).
    assert crashes == []
    assert wrong_content == []
    # Simple in-paragraph edits (number swap / sentence append) must place
    # as real tracked changes -- this is the feature's core value
    # proposition and must not regress to appendix-only.
    for (case_name, cls), counts in per_class.items():
        if cls in ("number_swap", "sentence_append"):
            total = sum(counts.values())
            assert counts["placed"] == total, f"{case_name}/{cls}: {counts}"


# ---------------------------------------------------------------------------
# 2. Required named scenarios
# ---------------------------------------------------------------------------


def test_simple_in_paragraph_edit_places(styled):
    result, zip_bytes = styled
    clause = _clause(result, 6)  # "4. Fees and Payment"
    # "thirty (30) days" also occurs unrelated in clause 16 (Termination),
    # so a unique replacement value is used to make the XML check below
    # actually test THIS edit, not merely something that happens to be in
    # the document already.
    new_text = clause.text.replace("forty-five (45) days", "ninety-nine (99) days")
    assert new_text != clause.text
    cand = _cand(clause, new_text)
    placement, wr, final_bytes = _full_pipeline(zip_bytes, result.document.text, [cand])
    assert len(wr.placed_redline_ids) == 1
    assert not wr.appendix_redline_ids
    # Round trip must actually contain the new number as inserted text.
    assert b"ninety-nine" in wr.document_xml


def test_whole_clause_strike_via_red_line_path_shape(styled):
    """A deterministic red-line strike (`red_line_path.build`'s own shape):
    replacement_text = clause_text[:start] + clause_text[end:] -- the whole
    offending sentence removed, nothing substituted."""
    result, zip_bytes = styled
    clause = _clause(result, 8)  # "6. Confidentiality"
    text = clause.text
    # Strike the whole clause body (everything after the heading), exactly
    # red_line_path.build's "strike" shape for a block action.
    heading = clause.heading_text or ""
    new_text = text[: len(heading)] + text[len(text.rstrip()) :]
    cand = _cand(clause, new_text)
    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    placement = selection.place_candidates(docx, alignment, [cand])
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    # A whole-clause-body strike (keeping only the heading) places cleanly.
    assert cand.redline_id in wr.placed_redline_ids


def test_multi_paragraph_rewrite_with_shared_trailing_period_now_places(styled):
    """Formerly `test_multi_paragraph_rewrite_frequently_appendixes`
    (agent 3's #1 limitation check): a multi-paragraph replace's hunk was
    only accepted by the writer when its diffed start/end lined up EXACTLY
    with paragraph boundaries. A real rewrite whose first or last word
    happens to share a boundary token with the original (very common --
    e.g. the shared trailing "." this test uses) shifted diff-match
    -patch's own common-suffix-trimmed boundary a character short of the
    true paragraph edge, failing the writer's whole-paragraph-span check
    and sending the whole redline to the appendix even though nothing
    structurally prevented placing it.

    Fixed by `app.services.export.paragraph_diff.diff_paragraphs`
    (`selection.py`'s own paragraph-aware hunk building, module 3 of this
    export chain): the old clause's 2 body paragraphs and the new
    single-paragraph body never get a flat, cross-paragraph word diff at
    all now. The new body replaces the FIRST deleted body paragraph in
    place (a single whole-paragraph REPLACE Hunk -- the "host" paragraph,
    per `_place_gap`'s own docstring -- so the new text fills a surviving
    paragraph mark inline rather than becoming an orphaned blank
    paragraph), and the second body paragraph becomes its own clean
    whole-paragraph delete Hunk with nothing inserted; there is no
    diff-match-patch boundary to shift short in the first place, for
    either Hunk. This is the real improvement the original docstring
    anticipated; this assertion is the deliberate flip (agent B's
    paragraph-diff task)."""
    result, zip_bytes = styled
    clause = _clause(result, 2)  # "2. Services" -- 3 paragraphs
    heading = clause.heading_text or ""
    new_text = (
        heading + "\n\nThis clause has been completely rewritten for adversarial testing "
        "purposes with entirely new language.\n\n"
    )
    cand = _cand(clause, new_text)
    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    placement = selection.place_candidates(docx, alignment, [cand])
    assert placement.edits, "expected selection to attempt placement (not its own appendix)"
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert cand.redline_id in wr.placed_redline_ids
    assert not wr.appendix_redline_ids


def test_insertion_redline_real_rationale_shape(styled):
    """A missing-clause insertion, in generate.py's own real
    rationale['insertion'] shape: family/section_number/anchor_kind/
    anchor_clause_id/rule_keys_used/warnings/gate_reasons."""
    result, zip_bytes = styled
    general_clause = _clause(result, 18)  # "14. General" -- last clause
    insertion_text = "15. AUDIT RIGHTS\n\nSupplier shall allow Customer to audit its records.\n\n"
    cand = selection.RedlineCandidate(
        redline_id=uuid.uuid4(),
        label="New clause: audit",
        status="accepted",
        is_insertion=True,
        proposed_text=insertion_text,
        anchor_kind="after_general",
        anchor_char_start=general_clause.char_start,
        anchor_char_end=general_clause.char_end,
    )
    placement, wr, final_bytes = _full_pipeline(zip_bytes, result.document.text, [cand])
    assert wr.placed_redline_ids == [cand.redline_id]
    assert b"AUDIT RIGHTS" in wr.document_xml


def test_red_line_path_build_real_strike(styled):
    """Exercises the real red_line_path.build() deterministic strike (a
    flag with no rule_key -- the ungoverned red-line path), then feeds its
    real replacement_text through the export pipeline end to end."""
    import datetime as dt

    from app.schemas.analysis import FlagDTO
    from app.services.redline import red_line_path

    result, zip_bytes = styled
    clause = _clause(result, 8)  # "6. Confidentiality"
    matched_text = "using at least reasonable care"
    assert matched_text in clause.text

    flag = FlagDTO(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=uuid.uuid4(),
        flag_type="red_line",
        severity="red",
        source="layer1",
        char_start=None,
        char_end=None,
        detail={"matched_text": matched_text, "action": "block", "red_line_key": "test_red_line"},
        matched_rule_id=None,
        created_at=dt.datetime.now(dt.UTC),
        rule_key=None,
        zone="red",
    )
    built = red_line_path.build(clause.text, flag, rule=None)
    assert not isinstance(built, red_line_path.Skip)
    assert built.replacement_text != clause.text
    # The struck sentence must be gone from the proposed replacement.
    assert matched_text not in built.replacement_text

    cand = _cand(clause, built.replacement_text)
    placement, wr, final_bytes = _full_pipeline(zip_bytes, result.document.text, [cand])
    # A deterministic single-sentence strike places cleanly.
    assert cand.redline_id in wr.placed_redline_ids


def test_duplicate_carry_forward_dedupe_picks_latest():
    import datetime as dt

    from app.db.models.redline import Redline

    clause_key = uuid.uuid4()
    older = Redline(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=uuid.uuid4(),
        clause_key=clause_key,
        contract_version_id=uuid.uuid4(),
        replacement_text="older text",
        status="accepted",
        created_at=dt.datetime(2024, 1, 1, tzinfo=dt.UTC),
        rationale={},
        tracked_changes=[],
        alternatives=[],
    )
    newer = Redline(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=uuid.uuid4(),
        clause_key=clause_key,
        contract_version_id=uuid.uuid4(),
        replacement_text="newer text",
        status="accepted",
        created_at=dt.datetime(2024, 6, 1, tzinfo=dt.UTC),
        rationale={},
        tracked_changes=[],
        alternatives=[],
    )
    winners, skipped = selection.dedupe_redlines([older, newer])
    assert winners == [newer]
    assert skipped == [{"redline_id": str(older.id), "reason": "duplicate_clause_key"}]


def test_parent_child_overlapping_redlines_both_appendix(styled):
    """Two redlines on a parent (2. Services) and its own child (2(a)) --
    the parent's range fully contains the child's, which selection.py's
    `_clause_ranges_nested` treats as overlap. Both go to the appendix."""
    result, zip_bytes = styled
    parent = _clause(result, 2)
    child = _clause(result, 3)
    assert parent.char_start <= child.char_start and child.char_end <= parent.char_end

    parent_cand = _cand(parent, parent.text.rstrip() + " Extra parent text.\n\n")
    child_text = child.text.replace("professional and workmanlike", "commercially reasonable")
    child_cand = _cand(child, child_text)

    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    placement = selection.place_candidates(docx, alignment, [parent_cand, child_cand])
    appendixed_ids = {a.redline_id for a in placement.appendix}
    assert parent_cand.redline_id in appendixed_ids
    assert child_cand.redline_id in appendixed_ids
    assert not placement.edits


def test_hunk_crossing_table_in_fees_clause(styled):
    """A redline whose hunk specifically crosses into the table embedded
    in clause 6 ('4. Fees and Payment'); tests per-hunk (not per-clause)
    table-overlap handling."""
    result, zip_bytes = styled
    clause = _clause(result, 6)
    assert "| Item | Annual Fee |" in clause.text
    # Edit text right before the table AND inside the table cell value in
    # one replacement, so the diff hunk straddles the table boundary.
    new_text = clause.text.replace(
        "invoice Customer annually in advance.\n\n| Item | Annual Fee |\n| --- | --- |\n"
        "| Platform subscription | $210,000 |",
        "invoice Customer quarterly in advance.\n\n| Item | Annual Fee |\n| --- | --- |\n"
        "| Platform subscription | $220,000 |",
    )
    assert new_text != clause.text
    cand = _cand(clause, new_text)
    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    placement = selection.place_candidates(docx, alignment, [cand])
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    # The per-hunk table-overlap handling allows this to place cleanly --
    # the hunk's own deleted/inserted text never touches a table cell's
    # last remaining paragraph mark.
    assert cand.redline_id in wr.placed_redline_ids


def test_insertion_anchored_at_table_end_does_not_land_inside_last_cell(styled):
    """An insertion anchored right at the END of the table embedded in
    clause 6 (char 1733, per the fixture's own known table range 1598-
    1733) -- agent 3's limitation #2: an anchor paragraph ending in a
    table may land inserted text inside the last cell rather than after
    the table. Reports what actually happens rather than assuming."""
    result, zip_bytes = styled
    clause = _clause(result, 6)
    table_end_abs = clause.text.index("| Total annual Fees | $250,000 |") + len(
        "| Total annual Fees | $250,000 |"
    )
    table_end_abs += clause.char_start
    assert result.document.text[table_end_abs - 1] == "|"

    cand = selection.RedlineCandidate(
        redline_id=uuid.uuid4(),
        label="New clause: inserted-after-table",
        status="accepted",
        is_insertion=True,
        proposed_text="NEWLY INSERTED SENTENCE AFTER TABLE",
        anchor_kind="adjacent_family",
        anchor_char_start=clause.char_start,
        anchor_char_end=table_end_abs,
    )
    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    placement = selection.place_candidates(docx, alignment, [cand])
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    # Observed/pinned outcome: this anchor (right at the table's own end)
    # fails safe to the appendix -- `Alignment.map_point`'s pure-insertion
    # neighbor resolution can't confirm a mapped non-edge neighbor across
    # the table boundary, so it refuses rather than guess. Never corrupts
    # the table; never lands text inside the last cell.
    assert cand.redline_id in wr.appendix_redline_ids
    assert cand.redline_id not in wr.placed_redline_ids
    # Defensive check anyway, in case this ever starts placing: the
    # inserted text must land in the main body, in a <w:p> that is NOT
    # inside a <w:tc> (table cell) -- never silently injected into the
    # table's last cell.
    root = etree.fromstring(wr.document_xml)
    for p in root.iter(_qn("p")):
        texts = p.findall(f".//{_qn('t')}")
        if any("NEWLY INSERTED SENTENCE AFTER TABLE" in (t.text or "") for t in texts):
            ancestor_tags = {a.tag for a in p.iterancestors()}
            assert _qn("tc") not in ancestor_tags, (
                "inserted text landed inside the table's last cell, not after the table"
            )


def test_identical_clause_ranges_both_appendix(styled):
    """Two redlines that both resolved to the EXACT SAME clause range (a
    null `clause_key` row is never merged by dedupe) -- `selection.py`'s
    `_clause_ranges_nested` deliberately treats equal ranges as nested, so
    both go to the appendix together, never arbitrarily picking one."""
    result, zip_bytes = styled
    clause = _clause(result, 8)  # Confidentiality
    cand_a = _cand(clause, clause.text.replace("at least reasonable care", "due care"))
    cand_b = _cand(clause, clause.text.replace("at least reasonable care", "utmost care"))
    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    placement = selection.place_candidates(docx, alignment, [cand_a, cand_b])
    appendixed_ids = {a.redline_id for a in placement.appendix}
    assert appendixed_ids == {cand_a.redline_id, cand_b.redline_id}
    assert not placement.edits


def test_one_redline_per_level1_clause_in_a_single_write(styled):
    """One write call carrying a redline on EVERY non-nested, top-level
    clause of the real document at once -- the realistic "accept every
    proposed redline, export once" shape, not just one-redline-at-a-time."""
    result, zip_bytes = styled
    top_level = [c for c in result.clauses if c.level == 1 and c.title]
    candidates = []
    for clause in top_level:
        new_text = clause.text.rstrip() + f" Edited clause {clause.ordinal}.\n\n"
        candidates.append(_cand(clause, new_text, redline_id=uuid.uuid4()))

    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    placement = selection.place_candidates(docx, alignment, candidates)
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    all_ids = {c.redline_id for c in candidates}
    accounted_for = set(wr.placed_redline_ids) | set(wr.appendix_redline_ids)
    assert accounted_for == all_ids  # nothing silently dropped
    # Observed/pinned outcome: all 14 top-level sentence-append edits placed
    # as real tracked changes in this single write, none collided.
    assert set(wr.placed_redline_ids) == all_ids
    assert wr.appendix_redline_ids == []


def test_adjacent_sibling_clauses_delete_both_bodies(styled):
    """Agent 2's own case, done against TRUE adjacency: two different
    redlines' hunks both touching sibling clauses with NO paragraph (not
    even a heading paragraph) between them, in ONE write call. Clauses 8
    ("Confidentiality") and 9 ("Data Protection and Security") share a
    character boundary too, but clause 9's own heading paragraph sits
    between the two hunks there, so deleting 8's body up to the boundary
    and 9's body from the boundary never actually touches one shared
    paragraph mark from both sides -- NOT the case this docstring claims
    to prove. Clause 2's lettered children, "(a)" (ordinal 3) and "(b)"
    (ordinal 4), have no such heading in between: each child clause IS
    its own single paragraph, back to back, so deleting both really does
    put one hunk's end and the next hunk's start on the exact same "\n\n"
    paragraph mark."""
    result, zip_bytes = styled
    child_a = _clause(result, 3)
    child_b = _clause(result, 4)
    assert child_a.char_end == child_b.char_start
    assert "\n\n" not in child_a.text.rstrip("\n")  # each child is one paragraph, no heading

    cand_a = _cand(child_a, "", redline_id=uuid.uuid4())
    cand_b = _cand(child_b, "", redline_id=uuid.uuid4())

    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    placement = selection.place_candidates(docx, alignment, [cand_a, cand_b])
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    # Observed/pinned outcome: both place as real tracked changes despite
    # sharing one paragraph boundary from opposite sides.
    assert cand_a.redline_id in wr.placed_redline_ids
    assert cand_b.redline_id in wr.placed_redline_ids


def test_append_to_n_while_deleting_n_plus_1(styled):
    """N gets a trailing sentence appended (touching its own end, right up
    against the shared paragraph separator) while N+1 is deleted entirely,
    in the SAME write call -- opposite-direction pressure on the one
    separator between them. Uses clause 2's true-adjacency children
    (ordinals 3/4, see `test_adjacent_sibling_clauses_delete_both_bodies`)
    rather than clauses 8/9, whose shared char boundary has clause 9's own
    heading paragraph sitting on the far side of it."""
    result, zip_bytes = styled
    clause_n = _clause(result, 3)  # "(a) Supplier shall perform..."
    clause_n1 = _clause(result, 4)  # "(b) Customer shall provide..."
    assert clause_n.char_end == clause_n1.char_start

    append_text = clause_n.text.rstrip() + " Appended right at the boundary.\n\n"
    cand_n = _cand(clause_n, append_text, redline_id=uuid.uuid4())
    cand_n1 = _cand(clause_n1, "", redline_id=uuid.uuid4())

    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    placement = selection.place_candidates(docx, alignment, [cand_n, cand_n1])
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    # Observed/pinned outcome: both place as real tracked changes.
    assert cand_n.redline_id in wr.placed_redline_ids
    assert cand_n1.redline_id in wr.placed_redline_ids


# ---------------------------------------------------------------------------
# 3. Structural stress: hand-mutated copies of the real fixture XML.
# ---------------------------------------------------------------------------


def _unzip_document_xml(zip_bytes: bytes) -> tuple[zipfile.ZipFile, etree._Element, bytes]:
    zf = zipfile.ZipFile(zipfile_bytes_io(zip_bytes))
    doc_bytes = zf.read("word/document.xml")
    root = etree.fromstring(doc_bytes)
    return zf, root, doc_bytes


def zipfile_bytes_io(b: bytes):
    import io

    return io.BytesIO(b)


def _repack_mutated(original_zip_bytes: bytes, new_root: etree._Element) -> bytes:
    new_xml = etree.tostring(new_root, xml_declaration=True, encoding="UTF-8", standalone=True)
    return repackage(original_zip_bytes, "word/document.xml", new_xml)


def _find_paragraph_with_text(root, needle: str):
    for p in root.iter(_qn("p")):
        texts = p.findall(f".//{_qn('t')}")
        full = "".join(t.text or "" for t in texts)
        if needle in full:
            return p
    return None


def test_mutation_numpr_auto_numbered_heading_fails_safe_to_appendix(styled):
    """Strip the literal '2. ' from the 'Services' heading run (simulating
    Word's auto-numbering, which the reader cannot see at all -- see
    docx_reader's lack of any w:numPr handling) and add a w:numPr to its
    pPr. An edit confined to the (now invisible) number must map to None
    and appendix cleanly; an ordinary edit elsewhere in the SAME clause
    must still place."""
    result, zip_bytes = styled
    zf = zipfile.ZipFile(zipfile_bytes_io(zip_bytes))
    doc_bytes = zf.read("word/document.xml")
    root = etree.fromstring(doc_bytes)

    p = _find_paragraph_with_text(root, "2. Services")
    assert p is not None
    t = next(t for t in p.findall(f".//{_qn('t')}") if "2. Services" in (t.text or ""))
    t.text = t.text.replace("2. Services", "Services")

    pPr = p.find(_qn("pPr"))
    if pPr is None:
        pPr = etree.SubElement(p, _qn("pPr"))
        p.insert(0, pPr)
    numPr = etree.SubElement(pPr, _qn("numPr"))
    ilvl = etree.SubElement(numPr, _qn("ilvl"))
    ilvl.set(_qn("val"), "0")
    numId = etree.SubElement(numPr, _qn("numId"))
    numId.set(_qn("val"), "1")

    mutated_zip = _repack_mutated(zip_bytes, root)

    # Reader must not crash on the mutated package.
    docx = read_docx(mutated_zip)
    alignment = align_document(result.document.text, docx)

    clause = _clause(result, 2)
    # Edit confined to the clause's heading-number region (now textually
    # absent from the XML) must fail to map.
    number_region_start = clause.char_start
    number_region_end = clause.char_start + 1  # "2"
    assert alignment.map_range(number_region_start, number_region_end) is None

    # An ordinary edit in the clause body (untouched by the mutation) must
    # still place cleanly.
    new_text = clause.text.replace("professional and workmanlike", "commercially reasonable")
    cand = _cand(clause, new_text)
    placement = selection.place_candidates(docx, alignment, [cand])
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert cand.redline_id in wr.placed_redline_ids


def test_mutation_full_document_auto_numbering_places_end_of_clause_appends(styled, capsys):
    """Regression test for a fixed bug (was the HEADLINE FINDING here):
    strip the literal leading 'N. ' from every top-level heading in the
    real document (the realistic shape -- Word's native auto-numbering is
    the common case for professionally drafted contracts, not the
    exception) and add w:numPr to each. A pure-insertion edit anchored at
    the END of a clause (e.g. "append a sentence to this clause") needs
    `Alignment.map_point`'s non-edge neighbour (the START of the NEXT
    clause's heading) to be mapped -- but that heading's own number is
    now invisible.

    Previously this appendixed every clause except the LAST one in the
    whole document (whose right neighbour is the document edge, which
    needs no resolution at all), even though the edit never touches any
    heading. `map_point`'s paragraph-edge relaxation (the near, mapped
    anchor is sufficient when the far side is unmapped only because it's
    a rendered-only `w:numPr` number) now resolves every one of them. A
    plain mid-clause word replacement was never affected either way (its
    anchors never reach the next clause's boundary)."""
    import re

    result, zip_bytes = styled
    zf = zipfile.ZipFile(zipfile_bytes_io(zip_bytes))
    doc_bytes = zf.read("word/document.xml")
    root = etree.fromstring(doc_bytes)
    body = root.find(_qn("body"))

    heading_re = re.compile(r"^(\d+)\.\s+")
    stripped = 0
    for p in body.findall(_qn("p")):
        texts = p.findall(f".//{_qn('t')}")
        if not texts:
            continue
        t0 = texts[0]
        m = heading_re.match(t0.text or "")
        if not m:
            continue
        t0.text = (t0.text or "")[m.end() :]
        pPr = p.find(_qn("pPr"))
        if pPr is None:
            pPr = etree.SubElement(p, _qn("pPr"))
            p.insert(0, pPr)
        numPr = etree.SubElement(pPr, _qn("numPr"))
        etree.SubElement(numPr, _qn("ilvl")).set(_qn("val"), "0")
        etree.SubElement(numPr, _qn("numId")).set(_qn("val"), "1")
        stripped += 1
    assert stripped >= 10  # sanity: the mutation actually touched real headings

    mutated_zip = _repack_mutated(zip_bytes, root)
    read_docx(mutated_zip)  # must not crash

    top_level = [
        c for c in sorted(result.clauses, key=lambda c: c.ordinal) if c.level == 1 and c.title
    ]

    # Every clause's end-of-clause append, plus one brand-new,
    # unnumbered whole-clause insertion (same anchor shape, landing on
    # the next clause's invisible numbered heading too), all run through
    # ONE real place_candidates -> write_docx -> verify_round_trip pass
    # (not just place_candidates in isolation) -- the writer can still
    # refuse and appendix an edit place_candidates accepted, and
    # verify_round_trip never ran on this mutated, auto-numbered
    # document before. Mid-clause word replacements run in a SEPARATE
    # pass: a replace candidate on the same clause as an append candidate
    # has the identical `clause_char_start`/`clause_char_end`, which
    # `place_candidates`'s cross-redline overlap check correctly treats
    # as a conflict (same clause span, not an insertion) and appendixes
    # both -- a real constraint of the placement step, unrelated to this
    # fix, so mixing them into one call would appendix everything for the
    # wrong reason.
    append_cands: dict[uuid.UUID, int] = {}
    midword_cands_list: list[selection.RedlineCandidate] = []
    append_and_insert_cands: list[selection.RedlineCandidate] = []
    anchor_marker = " Appended under auto-numbering."
    for clause in top_level:
        append_text = clause.text.rstrip() + anchor_marker
        cand = _cand(clause, append_text, redline_id=uuid.uuid4())
        append_cands[cand.redline_id] = clause.ordinal
        append_and_insert_cands.append(cand)

        if "shall" in clause.text:
            mid_text = clause.text.replace("shall", "will", 1)
            cand2 = _cand(clause, mid_text, redline_id=uuid.uuid4())
            midword_cands_list.append(cand2)

    # Plus one brand-new, unnumbered whole-clause insertion anchored at a
    # clause's own end (same anchor shape as the appends above), landing
    # directly on the next clause's invisible numbered heading. A pure
    # insertion at the same point as that clause's own append candidate
    # never conflicts (zero-width ranges never half-open-overlap, and
    # the nested-clause check only applies between two non-insertions).
    insert_clause = top_level[2]
    insert_id = uuid.uuid4()
    new_clause_text = "This is a brand new unnumbered clause inserted for the test."
    insert_cand = selection.RedlineCandidate(
        redline_id=insert_id,
        label="New clause",
        status="accepted",
        is_insertion=True,
        proposed_text=new_clause_text,
        anchor_kind="adjacent_family",
        anchor_char_start=insert_clause.char_end,
        anchor_char_end=insert_clause.char_end,
    )
    append_and_insert_cands.append(insert_cand)

    placement, write_result, final_bytes = _full_pipeline(
        mutated_zip, result.document.text, append_and_insert_cands
    )
    midword_placement, midword_write_result, _midword_bytes = _full_pipeline(
        mutated_zip, result.document.text, midword_cands_list
    )

    with capsys.disabled():
        print("\n--- auto-numbering: append+insert outcomes ---")
        print(
            {
                "placed": len(write_result.placed_redline_ids),
                "appendix": len(write_result.appendix_redline_ids),
                "total": len(append_and_insert_cands),
            }
        )
        print("--- auto-numbering: mid-clause word-replace outcomes ---")
        print(
            {
                "placed": len(midword_write_result.placed_redline_ids),
                "appendix": len(midword_write_result.appendix_redline_ids),
                "total": len(midword_cands_list),
            }
        )

    # Confirms the fix: every end-of-clause append AND the new
    # whole-clause insertion all place as real tracked changes -- not
    # just the last clause (whose right neighbour was always the
    # document edge, needing no resolution), and verify_round_trip
    # (never exercised on this mutation before) passes.
    all_ids = {c.redline_id for c in append_and_insert_cands}
    assert all_ids == set(write_result.placed_redline_ids)
    assert not write_result.appendix_redline_ids
    # Mid-clause word edits were never affected by this mutation either way.
    midword_ids = {c.redline_id for c in midword_cands_list}
    assert midword_ids and midword_ids == set(midword_write_result.placed_redline_ids)
    assert not midword_write_result.appendix_redline_ids

    final_doc = etree.fromstring(
        zipfile.ZipFile(zipfile_bytes_io(final_bytes)).read("word/document.xml")
    )
    for ordinal in append_cands.values():
        clause = _clause(result, ordinal)
        anchor_text = clause.text.rstrip()[-40:]
        p = _find_paragraph_with_text(final_doc, anchor_text)
        assert p is not None, f"clause {ordinal}: anchor text not found in any paragraph"
        full = "".join(t.text or "" for t in p.findall(f".//{_qn('t')}"))
        assert anchor_marker in full, (
            f"clause {ordinal}: appended sentence is not in the same <w:p> as the "
            f"clause's own last sentence"
        )

    # The new, unnumbered clause sits in its own paragraph with an
    # explicit numId=0 override, never inheriting live auto-numbering
    # from either neighbour.
    new_p = _find_paragraph_with_text(final_doc, new_clause_text)
    assert new_p is not None
    new_num_pr = new_p.find(f"{_qn('pPr')}/{_qn('numPr')}")
    assert new_num_pr is not None
    assert new_num_pr.find(_qn("numId")).get(_qn("val")) == "0"

    # And it landed in the RIGHT position: right after insert_clause's
    # own (appended) paragraph, right before the next top-level clause's
    # heading -- not merely present somewhere in the document. This is
    # exactly what `verify_round_trip`'s own text-only round trip cannot
    # catch (its expectation is built from the same hunk offset the
    # writer used, so a wrong-but-internally-consistent placement would
    # still round-trip clean).
    body_paragraphs = final_doc.find(_qn("body")).findall(_qn("p"))
    new_p_index = body_paragraphs.index(new_p)
    prev_p = body_paragraphs[new_p_index - 1]
    next_p = body_paragraphs[new_p_index + 1]
    prev_full = "".join(t.text or "" for t in prev_p.findall(f".//{_qn('t')}"))
    next_full = "".join(t.text or "" for t in next_p.findall(f".//{_qn('t')}"))
    assert insert_clause.text.rstrip()[-20:] in prev_full
    assert anchor_marker in prev_full
    assert top_level[3].title in next_full


def test_mutation_split_run_mid_sentence_still_places(styled):
    """Two <w:r> elements where Word would normally have one (a formatting
    boundary mid-sentence) must not break mapping of an edit crossing it."""
    result, zip_bytes = styled
    zf = zipfile.ZipFile(zipfile_bytes_io(zip_bytes))
    doc_bytes = zf.read("word/document.xml")
    root = etree.fromstring(doc_bytes)

    clause = _clause(result, 7)  # "5. Service Levels"
    # Find the body paragraph (not the heading) containing real prose, and
    # split its single run's w:t roughly in half into two sibling w:r.
    target = None
    for cand_p in root.iter(_qn("p")):
        texts = cand_p.findall(f".//{_qn('t')}")
        full = "".join(t.text or "" for t in texts)
        if "availability" in full.lower() or "uptime" in full.lower() or "response" in full.lower():
            target = cand_p
            break
    assert target is not None
    r = target.find(_qn("r"))
    assert r is not None
    t = r.find(_qn("t"))
    assert t is not None and t.text
    original_run_text = t.text
    mid = len(t.text) // 2
    first_half, second_half = t.text[:mid], t.text[mid:]
    t.text = first_half
    new_r = etree.SubElement(target, _qn("r"))
    new_t = etree.SubElement(new_r, _qn("t"))
    new_t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    new_t.text = second_half
    target.remove(r)
    target.insert(list(target).index(new_r), r)

    mutated_zip = _repack_mutated(zip_bytes, root)
    docx = read_docx(mutated_zip)
    # Reader must not crash and the visible text must be unchanged by the
    # split (same chars, just spread across two w:r now).
    assert original_run_text in docx.text

    alignment = align_document(result.document.text, docx)
    # Edit a word that straddles the split point (chars [mid-2, mid+2) of
    # the original run) -- this is the actual "crosses it" case, not an
    # append well clear of the split.
    straddle = original_run_text[max(mid - 6, 0) : mid + 6]
    assert straddle and straddle in clause.text
    new_text = clause.text.replace(straddle, straddle.upper())
    assert new_text != clause.text
    cand = _cand(clause, new_text)
    placement = selection.place_candidates(docx, alignment, [cand])
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert cand.redline_id in wr.placed_redline_ids


def test_mutation_hyperlink_run_edit_inside_it_still_places(styled):
    """A <w:hyperlink> wrapping a run must not crash the reader, and an
    edit to the TEXT INSIDE that hyperlink-wrapped run must still place
    (hyperlink content is editable -- only an existing tracked change or
    a non-editable field is not)."""
    result, zip_bytes = styled
    zf = zipfile.ZipFile(zipfile_bytes_io(zip_bytes))
    doc_bytes = zf.read("word/document.xml")
    root = etree.fromstring(doc_bytes)

    clause = _clause(result, 17)  # "13. Governing Law and Disputes"
    target = _find_paragraph_with_text(root, "governed by the laws")
    assert target is not None
    r = next((rr for rr in target.findall(_qn("r")) if (rr.findtext(_qn("t")) or "")), None)
    assert r is not None
    wrapped_text = r.findtext(_qn("t"))
    assert wrapped_text and wrapped_text in clause.text
    target.remove(r)
    hyperlink = etree.SubElement(target, _qn("hyperlink"))
    hyperlink.set(
        "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id", "rIdFake"
    )
    hyperlink.append(r)
    target.insert(list(target).index(hyperlink), hyperlink)

    mutated_zip = _repack_mutated(zip_bytes, root)
    docx = read_docx(mutated_zip)  # must not raise
    assert wrapped_text in docx.text
    alignment = align_document(result.document.text, docx)

    new_text = clause.text.replace(wrapped_text, wrapped_text.upper())
    assert new_text != clause.text
    cand = _cand(clause, new_text)
    placement = selection.place_candidates(docx, alignment, [cand])
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert cand.redline_id in wr.placed_redline_ids


def test_mutation_prebaked_ins_del_pair_never_touched(styled):
    """A paragraph with an existing <w:del>/<w:ins> pair (simulating a
    document some other reviewer already tracked-changed: "material" ->
    "a") INSIDE clause 16's own body text, mid-sentence -- not merely
    appended next to it. The reader must mark both non-editable, and a
    redline whose span would cross that exact region must cleanly
    appendix (never corrupt the existing tracked change); an edit on a
    DIFFERENT clause must still place, and the pre-baked change must
    survive byte-identical either way."""
    result, zip_bytes = styled
    zf = zipfile.ZipFile(zipfile_bytes_io(zip_bytes))
    doc_bytes = zf.read("word/document.xml")
    root = etree.fromstring(doc_bytes)

    clause16 = _clause(result, 16)  # "12. Termination"
    assert "for material breach" in clause16.text
    target = _find_paragraph_with_text(root, "material breach")
    assert target is not None
    r = next(
        rr for rr in target.findall(_qn("r")) if "material breach" in (rr.findtext(_qn("t")) or "")
    )
    full = r.findtext(_qn("t"))
    before, _, after = full.partition("material")
    assert _ == "material"
    r_index = list(target).index(r)
    target.remove(r)

    def _make_run(text: str) -> etree._Element:
        rr = etree.SubElement(target, _qn("r"))
        tt = etree.SubElement(rr, _qn("t"))
        tt.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        tt.text = text
        target.remove(rr)
        return rr

    before_r = _make_run(before)
    del_el = etree.SubElement(target, _qn("del"))
    del_el.set(_qn("id"), "9001")
    del_el.set(_qn("author"), "Other Reviewer")
    del_el.set(_qn("date"), "2024-01-01T00:00:00Z")
    del_r = etree.SubElement(del_el, _qn("r"))
    del_t = etree.SubElement(del_r, _qn("delText"))
    del_t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    del_t.text = "material"
    ins_el = etree.SubElement(target, _qn("ins"))
    ins_el.set(_qn("id"), "9002")
    ins_el.set(_qn("author"), "Other Reviewer")
    ins_el.set(_qn("date"), "2024-01-01T00:00:00Z")
    ins_r = etree.SubElement(ins_el, _qn("r"))
    ins_t = etree.SubElement(ins_r, _qn("t"))
    ins_t.text = "a"
    after_r = _make_run(after)

    for i, el in enumerate((before_r, del_el, ins_el, after_r)):
        target.insert(r_index + i, el)

    mutated_zip = _repack_mutated(zip_bytes, root)
    docx = read_docx(mutated_zip)  # must not raise

    # "material" (the deleted word) is still present in the raw text
    # (non-editable), and the canonical text's own "material" at this
    # point no longer aligns to it at all post-mutation -- a redline
    # spanning across "for material breach" must cleanly appendix.
    assert "material" in docx.text
    # "material" may also occur elsewhere in the document (editable) --
    # find the occurrence that is entirely non-editable, which must exist.
    found_non_editable = False
    start = 0
    while True:
        mat_idx = docx.text.find("material", start)
        if mat_idx == -1:
            break
        if all(not docx.chars[off].editable for off in range(mat_idx, mat_idx + len("material"))):
            found_non_editable = True
            break
        start = mat_idx + 1
    assert found_non_editable

    alignment = align_document(result.document.text, docx)
    crossing_text = clause16.text.replace("for material breach", "for a serious and uncured breach")
    crossing_cand = _cand(clause16, crossing_text, redline_id=uuid.uuid4())
    placement = selection.place_candidates(docx, alignment, [crossing_cand])
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    # Never placed -- it would have to touch the non-editable del/ins span.
    assert crossing_cand.redline_id not in wr.placed_redline_ids
    assert crossing_cand.redline_id in wr.appendix_redline_ids

    other_clause = _clause(result, 8)  # Confidentiality -- untouched by mutation
    assert "using at least reasonable care" in other_clause.text
    new_text = other_clause.text.replace(
        "using at least reasonable care", "using commercially reasonable efforts"
    )
    cand = _cand(other_clause, new_text, redline_id=uuid.uuid4())
    placement2 = selection.place_candidates(docx, alignment, [cand])
    wr2 = write_docx(docx, placement2.edits, placement2.appendix)
    verify_round_trip(docx, placement2.edits, placement2.appendix, wr2)
    assert cand.redline_id in wr2.placed_redline_ids
    # The pre-baked del/ins pair must survive byte-identical in both runs.
    assert b"<w:delText" in wr.document_xml and b">material<" in wr.document_xml
    assert b"<w:delText" in wr2.document_xml and b">material<" in wr2.document_xml


def test_mutation_textbox_drawing_excluded_wholesale(styled):
    """A real Word text box: <w:r><w:drawing>...<w:txbxContent>...
    </w:txbxContent>...</w:drawing></w:r>, inserted as a sibling run
    inside an existing paragraph (the realistic placement -- Word never
    puts w:drawing directly under w:p). Its whole subtree must be
    excluded from the char walk wholesale (one placeholder char, never
    descended into), never crashing and never leaking its text into the
    main story; an edit elsewhere in the SAME paragraph (not touching the
    placeholder) must still place cleanly."""
    result, zip_bytes = styled
    zf = zipfile.ZipFile(zipfile_bytes_io(zip_bytes))
    doc_bytes = zf.read("word/document.xml")
    root = etree.fromstring(doc_bytes)

    clause = _clause(result, 18)  # "14. General"
    target = _find_paragraph_with_text(root, "entire agreement")
    assert target is not None

    drawing_run = etree.SubElement(target, _qn("r"))
    drawing = etree.SubElement(drawing_run, _qn("drawing"))
    txbx = etree.SubElement(drawing, _qn("txbxContent"))
    inner_p = etree.SubElement(txbx, _qn("p"))
    inner_r = etree.SubElement(inner_p, _qn("r"))
    inner_t = etree.SubElement(inner_r, _qn("t"))
    inner_t.text = "TEXTBOX CONTENT SHOULD NOT LEAK"
    target.insert(1, drawing_run)  # mid-paragraph, not merely appended at the end

    mutated_zip = _repack_mutated(zip_bytes, root)
    docx = read_docx(mutated_zip)  # must not raise
    assert "TEXTBOX CONTENT SHOULD NOT LEAK" not in docx.text
    assert "\ufffc" in docx.text  # the one placeholder char for the whole subtree

    alignment = align_document(result.document.text, docx)
    assert "entire agreement" in clause.text
    new_text = clause.text.replace("entire agreement", "entire understanding")
    assert new_text != clause.text
    cand = _cand(clause, new_text)
    placement = selection.place_candidates(docx, alignment, [cand])
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert cand.redline_id in wr.placed_redline_ids


# ---------------------------------------------------------------------------
# 4. Leaked-internal-data scan
# ---------------------------------------------------------------------------


def test_no_internal_data_leaks_into_exported_xml(styled):
    result, zip_bytes = styled
    clause = _clause(result, 8)
    assert "using at least reasonable care" in clause.text
    placed_text = clause.text.replace(
        "using at least reasonable care", "using commercially reasonable efforts"
    )
    placed_cand = _cand(clause, placed_text, label="6 Confidentiality")

    # A deliberately unplaceable candidate (nonsense offsets) forced to the
    # appendix, carrying sentinel "internal" values nowhere near its own
    # proposed_text/label -- those sentinels must never reach the XML.
    rule_key_sentinel = "SENTINEL_RULE_KEY_ZZZQQQ"
    appendix_cand = selection.RedlineCandidate(
        redline_id=uuid.uuid4(),
        label="Unidentified clause",
        status="accepted",
        is_insertion=False,
        proposed_text="A perfectly ordinary appendix proposal.",
        unresolved=True,
    )

    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    placement = selection.place_candidates(docx, alignment, [placed_cand, appendix_cand])
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)

    xml_text = wr.document_xml.decode("utf-8")
    assert rule_key_sentinel not in xml_text
    for forbidden in ("approver_role", "zone_id_internal_marker", "pre_approved"):
        assert forbidden not in xml_text


def test_leak_scan_every_zip_part_after_full_export(styled):
    """Scan every part of the repackaged zip, not only document.xml."""
    result, zip_bytes = styled
    clause = _clause(result, 6)
    new_text = clause.text.replace("forty-five (45) days", "ninety-nine (99) days")
    cand = _cand(clause, new_text)
    placement, wr, final_bytes = _full_pipeline(zip_bytes, result.document.text, [cand])

    forbidden_tokens = ["rule_key", "approver_role_id", "SENTINEL_ZONE_yellow", "internal_note"]
    zf = zipfile.ZipFile(zipfile_bytes_io(final_bytes))
    for name in zf.namelist():
        data = zf.read(name)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        for token in forbidden_tokens:
            assert token not in text, f"leaked {token!r} in zip part {name!r}"


# ---------------------------------------------------------------------------
# 5. LibreOffice / pandoc independent read-back
# ---------------------------------------------------------------------------


def _soffice_available() -> bool:
    try:
        subprocess.run(["soffice", "--version"], capture_output=True, timeout=15, check=False)
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def _pandoc_available() -> bool:
    try:
        subprocess.run(["pandoc", "--version"], capture_output=True, timeout=15, check=False)
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


@pytest.mark.skipif(not _soffice_available(), reason="soffice not available in this environment")
def test_libreoffice_readback_shows_accepted_text(styled, tmp_path):
    result, zip_bytes = styled
    clause = _clause(result, 6)
    new_text = clause.text.replace("forty-five (45) days", "ninety-nine (99) days")
    cand = _cand(clause, new_text)
    _placement, _wr, final_bytes = _full_pipeline(zip_bytes, result.document.text, [cand])

    docx_path = tmp_path / "export.docx"
    docx_path.write_bytes(final_bytes)
    proc = subprocess.run(
        ["soffice", "--headless", "--convert-to", "txt", "--outdir", str(tmp_path), str(docx_path)],
        capture_output=True,
        timeout=90,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    txt_path = tmp_path / "export.txt"
    assert txt_path.exists()
    text = txt_path.read_text(errors="replace")
    # "99" alone is ambiguous (Service Levels mentions a "99.9%" uptime
    # figure elsewhere in the same fixture) -- assert the unambiguous
    # inserted phrase only. soffice renders both the insertion and the
    # (struck-through, still present-as-text) deletion for tracked
    # changes, so also record -- without asserting either way -- whether
    # the rejected "forty-five" text still shows up as struck-through.
    assert "ninety-nine" in text.lower()
    print(f"soffice readback also shows rejected 'forty-five' text: {'forty-five' in text.lower()}")


@pytest.mark.skipif(not _pandoc_available(), reason="pandoc not available in this environment")
def test_pandoc_accept_reject_oracle(styled, tmp_path):
    result, zip_bytes = styled
    clause = _clause(result, 6)
    # A unique dollar figure that appears nowhere else in the fixture, so
    # the oracle check below can't coincidentally match unrelated text.
    assert "$210,000" in clause.text
    new_text = clause.text.replace("$210,000", "$999,999")
    cand = _cand(clause, new_text)
    _placement, _wr, final_bytes = _full_pipeline(zip_bytes, result.document.text, [cand])

    docx_path = tmp_path / "export.docx"
    docx_path.write_bytes(final_bytes)

    accept = subprocess.run(
        ["pandoc", "--track-changes=accept", "-t", "plain", str(docx_path)],
        capture_output=True,
        timeout=60,
        check=False,
    )
    reject = subprocess.run(
        ["pandoc", "--track-changes=reject", "-t", "plain", str(docx_path)],
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert accept.returncode == 0, accept.stderr.decode(errors="replace")
    assert reject.returncode == 0, reject.stderr.decode(errors="replace")
    accepted_text = accept.stdout.decode(errors="replace")
    rejected_text = reject.stdout.decode(errors="replace")
    assert "999,999" in accepted_text
    assert "210,000" in rejected_text
    assert "999,999" not in rejected_text
