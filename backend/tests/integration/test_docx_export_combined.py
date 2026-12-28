"""Acceptance-testing pass for native .docx export, combined-scenario suite.

This file is the fourth agent's acceptance pass over the export pipeline
(``app/services/export/docx_reader.py``/``docx_writer.py``/``selection.py``/
``gate.py``/``service.py``) after paragraph-aware diffing, a reconstruction
-verification gate, and an insertion-position check were already built and
hardened by prior agents. It is pure testing -- nothing under ``app/`` is
touched. Four scenarios, in priority order:

1. Same-point insertion collision: two different accepted redlines whose
   hunks resolve to the EXACT same XML insertion point. The writer orders
   same-point insertions by ``str(redline_id)`` (see ``docx_writer.py``'s
   own ``by_point`` merge in ``write_docx``) -- this checks whether that
   tiebreak can flip real document STRUCTURE depending purely on which
   redline happens to have the lexicographically smaller UUID, using an
   anchor shape `selection.load_candidates` actually produces.
2. A realistic combined export: many redlines, built the way
   ``app/services/redline/generate.py`` actually builds ``replacement_text``
   today, with realistic hand-written replacement prose (NOT real playbook
   seed data -- ``tests/unit/test_seed_isolation.py`` enforces that nothing
   under ``tests/`` may read from ``seed/``, so this uses synthetic but
   contract-shaped language instead), applied across many (including truly
   adjacent) real clauses of ``msa_styled.docx`` in ONE write, independently
   verified against pandoc's own accept/reject oracle at the paragraph
   level, plus a heading-survival check.
3. Fault isolation: whether one bad redline can abort placement of every
   other valid redline in the same export -- both through the real
   `place_candidates` entry point and through the real, pure
   `service._build_export_docx`.
4. A ``w:sdt`` (content control) near/crossing a clause boundary -- never
   exercised by any prior agent's tests.

No database, no network, no LLM. Real ``msa_styled.docx`` fixture bytes and
real ingest (``build_result``) data, same technique as
``test_docx_export_e2e.py``.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import io
import json
import re
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path

import pytest
from lxml import etree

from app.core.diff.differ import diff as _diff
from app.services.document_processing.clause_typing import FamilyIndex
from app.services.document_processing.pipeline import build_result
from app.services.export import selection
from app.services.export import service as export_service
from app.services.export.docx_reader import align_document, read_docx
from app.services.export.docx_writer import (
    AppendixItem,
    Hunk,
    RedlineEdit,
    VerificationFailedError,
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
# Real ingest data (no DB) -- same technique as test_docx_export_e2e.py.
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
    """`msa_runin.docx`: several logical clause paragraphs are run into
    ONE physical Word paragraph (the heading and the first body sentence
    share a paragraph, e.g. "3. Term and Renewal. This Agreement
    commences..." with no paragraph break between them) -- a materially
    different structural shape from `msa_styled.docx`'s one-heading-
    paragraph-per-clause layout, used here so the combined-export pandoc
    oracle isn't only ever exercised against the "easy" shape."""
    return _build("msa_runin_docx", "msa_runin.docx", family_index)


def _clause(result, ordinal: int):
    return next(c for c in result.clauses if c.ordinal == ordinal)


def _clause_by_title(result, title: str):
    """Looks a level-1 clause up by its title rather than its ordinal --
    needed because msa_styled and msa_runin assign different ordinals to
    the same clause (msa_runin has an extra "Intellectual Property"
    clause that shifts everything after it), while titles are stable
    across both fixtures."""
    return next(c for c in result.clauses if c.level == 1 and c.title == title)


def _real_tracked_changes(old_text: str, new_text: str) -> tuple[dict, ...]:
    """The exact shape ``persist.py`` stores on ``Redline.tracked_changes``:
    ``dataclasses.asdict(Change)`` entries from the SAME word-mode
    ``diff()`` ``app/services/redline/render.py``'s own ``render()`` calls
    in production (``tracked_changes = diff(original_text, replacement_text,
    mode="word")``)."""
    changes = _diff(old_text, new_text, mode="word")
    return tuple(dataclasses.asdict(c) for c in changes)


def _cand(clause, text: str, *, redline_id=None, label: str | None = None):
    return selection.RedlineCandidate(
        redline_id=redline_id or uuid.uuid4(),
        label=label or (clause.title or f"clause {clause.ordinal}"),
        status="accepted",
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


# Realistic, hand-written, contract-shaped replacement prose, standing in
# for what a playbook rung's own `language:` block would contain --
# deliberately NOT read from `seed/` (tests/unit/test_seed_isolation.py's
# own docstring: "nothing under app, migrations, scripts or tests may
# import from it, read a file under it, or call one of its commands" --
# deleting the seed folder must change nothing about the application or
# its tests). Keyed by the same `rule_key` used in `_COMBINED_ROWS` below,
# purely as a human-readable label -- no YAML, no filesystem read.
_SYNTHETIC_RUNG_LANGUAGE: dict[str, str] = {
    "term.initial_term": (
        'The initial term of this Agreement (the "Initial Term") shall commence on the '
        "Effective Date and continue for a period of twelve (12) months, after which it shall "
        "automatically renew for successive twelve (12) month periods unless either party "
        "provides written notice of non-renewal at least sixty (60) days prior to the end of "
        "the then-current term."
    ),
    "service_levels.uptime_commitment": (
        "Supplier shall use commercially reasonable efforts to ensure the Services are "
        "available at least 99.5% of the time measured monthly, excluding Scheduled "
        "Maintenance, and shall use commercially reasonable efforts to respond to any "
        "Severity 1 incident promptly after discovery or notification."
    ),
    "confidentiality.standard_of_care": (
        "Each party shall protect the other party's Confidential Information using the same "
        "degree of care it uses to protect its own confidential information of a similar "
        "nature, but in no event less than a reasonable degree of care, and shall not "
        "disclose such information to any third party without the disclosing party's prior "
        "written consent."
    ),
    "security.security_program": (
        "Supplier shall maintain an information security program certified to ISO/IEC 27001 "
        "or an equivalent recognized standard, and shall notify Customer of any confirmed "
        "security incident affecting Customer Data without undue delay."
    ),
    "warranties.performance_warranty": (
        "Supplier warrants that the Services will perform materially in accordance with the "
        "applicable Documentation throughout the Subscription Term, and that any "
        "nonconforming Services will be corrected at no additional charge to Customer."
    ),
    "indemnification.ip_infringement_indemnity": (
        "Supplier shall defend, indemnify, and hold harmless Customer and its affiliates, "
        'officers, directors, and employees (the "Halcyon Indemnitees") from and against any '
        "third-party claim alleging that the Services infringe a valid patent, copyright, or "
        "trademark, and shall pay all damages and reasonable attorneys' fees finally awarded "
        "against the Halcyon Indemnitees as a result of such claim."
    ),
    "limitation_of_liability.cap_amount": (
        "Except for Excluded Claims, in no event shall either party's aggregate liability "
        "arising out of or related to this Agreement exceed the total fees paid or payable "
        "by Customer in the twelve (12) months preceding the event giving rise to the claim."
    ),
    "termination.for_convenience": (
        "Customer may terminate this Agreement for convenience at any time by providing "
        "thirty (30) days' prior written notice to Vendor, in which case Customer shall pay "
        "for Services rendered through the effective date of termination."
    ),
    "payment.payment_terms": (
        "Customer shall pay all undisputed invoices within thirty (30) days of the invoice "
        "date. Supplier may suspend the Services if any undisputed amount remains unpaid for "
        "more than fifteen (15) days after Supplier provides written notice of the "
        "delinquency."
    ),
}


def _rung_language(rule_key: str) -> str:
    """Synthetic stand-in for a playbook rung's `language:` text -- see
    `_SYNTHETIC_RUNG_LANGUAGE`'s own comment for why this is hand-written
    rather than read from `seed/`."""
    try:
        return _SYNTHETIC_RUNG_LANGUAGE[rule_key]
    except KeyError:
        raise AssertionError(f"no synthetic rung language registered for {rule_key!r}") from None


def _production_full_rewrite_replacement_text(rung_text: str) -> str:
    """Builds ``replacement_text`` for a whole-clause rewrite EXACTLY the
    way ``app/services/redline/generate.py`` actually does it today, not
    the way a defensive test-writer might assume it should:

    - ``app/core/llm/prompts/drafting_clause.md`` (the real prompt used to
      draft/rewrite clause text) explicitly instructs the model: "Do not
      include headings, labels, explanations, or JSON." The model's own
      output -- and so ``RedlineOut.replacement_text`` -- never contains
      the clause's heading.
    - ``targeting.splice_replacement`` (the only place that re-attaches
      generated text to a WIDER span than it was generated for) only runs
      when ``target_is_nested`` is true, i.e. ``find_target_clause``
      walked DOWN into a child clause strictly narrower than the flagged
      span. For a whole-clause-rewrite flag (span == the entire level-1
      clause, heading included), `find_target_clause`'s own containment
      check can never find a single child that fully contains it, so
      `target` stays the level-1 clause itself and `target_is_nested` is
      always False -- this is true of EVERY real clause in this fixture,
      not a corner case ("today's seed data has no clause with a
      `parent_id` set at all" per `targeting.find_target_clause`'s own
      docstring, so it is a no-op universally, but the span-containment
      argument above holds even where a clause tree exists).
    - `splice_replacement` being skipped means `redline_out.replacement_text`
      is used AS-IS (see `generate.py`'s own comment: "the common case
      today (target_text is None) leaves redline_out exactly as the model/
      fill_placeholders produced it"), and `selection.load_candidates`
      persists/forwards it verbatim with `clause_char_start`/
      `clause_char_end` set to the FULL level-1 clause span (heading
      included) -- see `load_candidates`'s ordinary-redline branch.

    So for a real whole-clause rewrite, `replacement_text` genuinely has
    NO heading, while the span it replaces genuinely DOES include the
    heading. This function reproduces exactly that (deliberately NOT
    calling `targeting.splice_replacement` at all, unlike an earlier
    version of this test file, which incorrectly assumed export's own
    heading-preserving splice was "the production path" and so could
    never have caught the bug this function exists to surface)."""
    return rung_text + "\n\n"


def _production_full_rewrite_replacement_text_2arg(clause, rung_text: str) -> str:
    """Same as `_production_full_rewrite_replacement_text`, just accepting
    (and ignoring) `clause` so it matches the `replacement_builder(clause,
    rung_text)` signature `_run_combined_batch` calls uniformly."""
    return _production_full_rewrite_replacement_text(rung_text)


def _production_heading_preserving_replacement_text(clause, rung_text: str) -> str:
    """Contrast construction, NOT claimed to be what `generate.py` does
    today: keeps the clause's own heading verbatim and only replaces the
    body after it with `rung_text`. Included so the combined-export test
    can report two real counts side by side -- what happens if
    `replacement_text` keeps the heading, vs. what happens if it doesn't
    (see `_production_full_rewrite_replacement_text`'s docstring for why
    the headless shape is the one actually reachable through
    `generate.py`'s LLM-based whole-clause-rewrite path today; the LLM
    prompt that path uses, `redline_generate.md`, is ambiguous rather
    than explicit about headings either way -- see the heading-survival
    test below for the precise citation)."""
    heading = clause.heading_text or ""
    idx = clause.text.index(heading) + len(heading) if heading else 0
    return clause.text[:idx].rstrip() + f"\n\n{rung_text}\n\n"


# ---------------------------------------------------------------------------
# 1. Same-point insertion collision (PRIORITY -- report immediately if a
# bug, per the task).
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Confirmed finding, not a flake: docx_writer's same-XML-point tiebreak "
        "(sort by str(redline_id)) makes the relative order of two independent "
        "new-clause insertions anchored at the same clause depend purely on UUID "
        "comparison. xfail(strict=True) keeps this visible without leaving the "
        "shared suite red; see the pytest.fail message below for the full writeup."
    ),
)
def test_two_insertions_same_anchor_point_order_depends_on_uuid(styled):
    """A same-point collision between two SEPARATE, independent new-clause
    INSERTION redlines (`is_insertion=True`), both anchored at the SAME
    real clause's `char_end` (clause 16, "Termination").

    What's confirmed, precisely: `selection.place_candidates`/
    `write_docx` resolve BOTH candidates' hunks to the identical XML
    point when `anchor_char_end` is the same value (verified below), and
    per `docx_writer.write_docx`'s own `by_point` merge (its own comment
    calls `str(redline_id)` sort "the locked tiebreak"), the relative
    order of the two inserted clauses in the final document flips
    depending purely on which redline_id is lexicographically smaller.
    This is NOT misnesting or structural corruption -- nothing ends up
    inside anything else, and this is a documented, deliberate tiebreak
    in the writer, not a surprise. It is an arbitrary-order *design*
    issue: which of two unrelated new clauses appears first after clause
    16 depends on UUID string comparison, not on anything the redlines
    themselves carry (no priority, no creation order).

    What's NOT independently confirmed here: whether TWO different
    `load_candidates`-built insertion candidates can actually share the
    same `anchor_char_end` in production. Reading
    `app/services/redline/insertion.py`'s `resolve_anchor`: a missing-
    family insertion is anchored at `_last_clause_of_family(top, fam)`
    for the nearest EARLIER family in `family_sort_order` -- two
    different missing-clause recommendations whose nearest earlier
    family is the same would architecturally resolve to the same anchor
    clause, but this was not checked against real Halcyon playbook
    `family_sort_order` data for two concrete families, so treat that
    half as a plausible, not a confirmed, path to this collision -- the
    anchor SHAPE itself (`anchor_char_start=anchor_clause.char_start`,
    `anchor_char_end=anchor_clause.char_end`, only `anchor_char_end`
    actually read by `place_candidates` for `anchor_kind="adjacent_family"`)
    is confirmed directly from `selection.load_candidates`'s source."""
    result, zip_bytes = styled
    clause = _clause(result, 16)  # "Termination"
    assert clause.title == "Termination"

    marker_a = "NEW CLAUSE A: Audit Rights provisions go here for testing."
    marker_b = "NEW CLAUSE B: Force Majeure provisions go here for testing."

    def make_insert_cand(
        redline_id: uuid.UUID, text: str, label: str
    ) -> selection.RedlineCandidate:
        return selection.RedlineCandidate(
            redline_id=redline_id,
            label=label,
            status="accepted",
            is_insertion=True,
            proposed_text=text,
            anchor_kind="adjacent_family",
            # selection.load_candidates actually sets
            # anchor_char_start=anchor_clause.char_start (the clause's
            # own START, not its end) and anchor_char_end=anchor_clause.
            # char_end. place_candidates only ever reads anchor_char_end
            # as the insertion POINT for anchor_kind="adjacent_family"
            # (anchor_char_start matters only for
            # anchor_kind="before_signature_block") -- so anchor_char_start
            # here is set to the SAME value for simplicity, since it is
            # never read by this code path; only anchor_char_end is the
            # one that must match production's real value.
            anchor_char_start=clause.char_start,
            anchor_char_end=clause.char_end,
        )

    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)

    id_small = uuid.UUID("00000000-0000-0000-0000-000000000001")
    id_big = uuid.UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
    assert str(id_small) < str(id_big)

    # Sanity: both really do collide on one XML point, and place_candidates
    # does not appendix either (zero-width ranges at the same point never
    # half-open-overlap).
    probe = selection.place_candidates(
        docx,
        alignment,
        [make_insert_cand(id_small, marker_a, "A"), make_insert_cand(id_big, marker_b, "B")],
    )
    assert not probe.appendix, "both candidates must place, not appendix, for this test to be valid"
    points = {h.xml_start for e in probe.edits for h in e.hunks} | {
        h.xml_end for e in probe.edits for h in e.hunks
    }
    assert len(points) == 1, f"expected both hunks to collide on one XML point, got {points!r}"
    (collision_point,) = points

    def body_order(final_bytes: bytes) -> list[str]:
        zf = zipfile.ZipFile(io.BytesIO(final_bytes))
        root = etree.fromstring(zf.read("word/document.xml"))
        order = []
        for p in root.iter(_qn("p")):
            full = "".join(t.text or "" for t in p.findall(f".//{_qn('t')}"))
            if "NEW CLAUSE A" in full:
                order.append("A")
            if "NEW CLAUSE B" in full:
                order.append("B")
        return order

    def run(id_a: uuid.UUID, id_b: uuid.UUID) -> list[str]:
        cands = [make_insert_cand(id_a, marker_a, "A"), make_insert_cand(id_b, marker_b, "B")]
        placement = selection.place_candidates(docx, alignment, cands)
        assert not placement.appendix
        wr = write_docx(docx, placement.edits, placement.appendix)
        verify_round_trip(docx, placement.edits, placement.appendix, wr)
        assert set(wr.placed_redline_ids) == {id_a, id_b}
        final_bytes = repackage(zip_bytes, docx.document_part_path, wr.document_xml)
        return body_order(final_bytes)

    order_a_smaller = run(id_small, id_big)
    order_b_smaller = run(id_big, id_small)

    if order_a_smaller != order_b_smaller:
        pytest.fail(
            "ARBITRARY-ORDER DESIGN ISSUE (not structural corruption -- "
            "nothing is nested wrong, both clauses place cleanly either "
            "way): docx_writer's same-XML-point tiebreak (sort by "
            "str(redline_id), its own comment calls this 'the locked "
            "tiebreak') decides the relative order of two INDEPENDENT "
            "new-clause insertions anchored at the same real clause's "
            "raw char_end:\n"
            f'  anchor clause: 16 ("Termination"), char_end={clause.char_end}\n'
            f"  collision point (XML char offset): {collision_point}\n"
            f"  redline A id={id_small} (smaller), redline B id={id_big} (bigger)"
            f" -> order: {order_a_smaller}\n"
            f"  redline A id={id_big} (bigger), redline B id={id_small} (smaller)"
            f" -> order: {order_b_smaller}\n"
            "Which of two unrelated new clauses appears first after clause "
            "16 is determined purely by UUID string comparison, not by any "
            "ordering the redlines themselves carry (no priority, no "
            "creation time). Whether two real load_candidates-built "
            "insertions can actually share an anchor_char_end in "
            "production was not independently confirmed (see docstring) "
            "-- this test proves the writer's behavior IF they do, not "
            "that they do."
        )


def test_append_and_adjacent_insertion_order_is_stable_under_realistic_anchors(styled):
    """Companion/contrast to the headline collision above, using the
    scenario the task brief originally described almost verbatim: (a) a
    clause-body edit for clause 2 ("Services") that adds a brand NEW
    trailing paragraph (anchored by `selection._anchor_gap_inserts`'s
    "preceding" branch at the clause's own RSTRIPPED content end) and (b)
    a separate new-clause insertion anchored at that SAME clause's RAW
    (production-shaped) `char_end`. In exploratory probing against every
    top-level clause of THIS fixture (`msa_styled.docx`), mutated
    (stripped-auto-numbering) or not, these two canonical offsets were
    always exactly 2 characters apart (the clause's own trailing
    "\\n\\n" convention) and mapped to two DIFFERENT, adjacent XML
    points -- never the identical point. `msa_runin.docx` was NOT
    independently re-confirmed in this pass; this test pins the result
    for `msa_styled.docx` only: a stable order regardless of UUID,
    confirming this specific pairing is not reachable as a same-point
    collision via `load_candidates` on at least this one document."""
    result, zip_bytes = styled
    clause_n = _clause(result, 2)  # "2. Services"
    assert clause_n.title == "Services"

    append_marker = "This is a wholly new appended paragraph for clause N."
    append_text = clause_n.text.rstrip() + f"\n\n{append_marker}\n\n"
    insert_marker = "New Clause Heading. This is a brand new inserted clause body for testing."

    def make_append_cand(redline_id: uuid.UUID) -> selection.RedlineCandidate:
        return _cand(clause_n, append_text, redline_id=redline_id)

    def make_insert_cand(redline_id: uuid.UUID) -> selection.RedlineCandidate:
        return selection.RedlineCandidate(
            redline_id=redline_id,
            label="New clause",
            status="accepted",
            is_insertion=True,
            proposed_text=insert_marker,
            anchor_kind="adjacent_family",
            anchor_char_start=clause_n.char_end,  # raw, production-shaped
            anchor_char_end=clause_n.char_end,
        )

    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)

    probe = selection.place_candidates(
        docx,
        alignment,
        [
            make_append_cand(uuid.uuid4()),
            make_insert_cand(uuid.uuid4()),
        ],
    )
    assert not probe.appendix
    points = {h.xml_start for e in probe.edits for h in e.hunks} | {
        h.xml_end for e in probe.edits for h in e.hunks
    }
    assert len(points) == 2, (
        f"expected the append and the (raw-anchored) insertion to land on two DIFFERENT "
        f"XML points, got {points!r} -- if this ever becomes 1, re-run the headline "
        "collision test's construction against THIS pairing too"
    )

    def body_order(final_bytes: bytes) -> list[str]:
        zf = zipfile.ZipFile(io.BytesIO(final_bytes))
        root = etree.fromstring(zf.read("word/document.xml"))
        order = []
        for p in root.iter(_qn("p")):
            full = "".join(t.text or "" for t in p.findall(f".//{_qn('t')}"))
            if append_marker in full:
                order.append("APPEND")
            if insert_marker in full:
                order.append("INSERT")
        return order

    def run(append_id: uuid.UUID, insert_id: uuid.UUID) -> list[str]:
        cands = [make_append_cand(append_id), make_insert_cand(insert_id)]
        placement = selection.place_candidates(docx, alignment, cands)
        assert not placement.appendix
        wr = write_docx(docx, placement.edits, placement.appendix)
        verify_round_trip(docx, placement.edits, placement.appendix, wr)
        final_bytes = repackage(zip_bytes, docx.document_part_path, wr.document_xml)
        return body_order(final_bytes)

    id_small = uuid.UUID("00000000-0000-0000-0000-000000000001")
    id_big = uuid.UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
    order_append_smaller = run(append_id=id_small, insert_id=id_big)
    order_insert_smaller = run(append_id=id_big, insert_id=id_small)

    assert order_append_smaller == ["APPEND", "INSERT"]
    assert order_insert_smaller == ["APPEND", "INSERT"], (
        "order flipped under the REALISTIC anchor shape -- this pairing is apparently "
        "reachable as a bug after all; see the headline collision test for the write-up "
        "pattern to use"
    )


# ---------------------------------------------------------------------------
# 2. Realistic combined export: many redlines built the way generate.py
# really builds replacement_text, realistic hand-written (non-seed)
# replacement prose, applied to many (including truly adjacent) real
# clauses, pandoc oracle on every row, heading-survival check.
# ---------------------------------------------------------------------------

# (clause_title, rule_key, old_marker, new_marker) -- rule_key is just the
# key into _SYNTHETIC_RUNG_LANGUAGE above, a human-readable label, not a
# path. Keyed by TITLE, not ordinal: msa_styled and msa_runin assign
# different numeric ordinals to the same clauses (msa_runin has an extra
# "Intellectual Property" clause before "Warranties and Disclaimer" that
# shifts every later ordinal by one, and "Termination" ends up at ordinal
# 17 there vs. 16 in msa_styled) -- titles are stable across both
# fixtures and both fixtures' old_marker substrings for these rows happen
# to match verbatim (confirmed below), so one table drives both.
#
# Every consecutive top-level clause in msa_styled (and, separately
# confirmed, msa_runin) turns out to be a TRUE adjacent sibling of the
# next, so this batch exercises whole-clause rewrites pressing on both
# sides of several shared paragraph boundaries, all in ONE write. The
# "Fees and Payment" clause (which has a markdown table body, in BOTH
# fixtures) is deliberately NOT part of this batch -- see
# test_table_clause_whole_rewrite_is_appendixed_not_silently_dropped
# below, which pins its own (appendix, not silently dropped) outcome
# separately (on msa_styled only).
_COMBINED_ROWS = [
    ("Term and Renewal", "term.initial_term", "three (3) years", 'the "Initial Term"'),
    (
        "Service Levels",
        "service_levels.uptime_commitment",
        "within 2 hours",
        "excluding Scheduled Maintenance",
    ),
    (
        "Confidentiality",
        "confidentiality.standard_of_care",
        "at least reasonable care",
        "same degree of care it uses to protect its own confidential information",
    ),
    ("Data Protection and Security", "security.security_program", "72 hours", "ISO/IEC 27001"),
    (
        "Warranties and Disclaimer",
        "warranties.performance_warranty",
        "ninety (90) days from delivery",
        "throughout the Subscription Term",
    ),
    (
        "Indemnification",
        "indemnification.ip_infringement_indemnity",
        "30 days after receipt of notice",
        "Halcyon Indemnitees",
    ),
    (
        "Limitation of Liability",
        "limitation_of_liability.cap_amount",
        "$500,000",
        "Excluded Claims",
    ),
    (
        "Termination",
        "termination.for_convenience",
        "sixty (60) days' written notice to Supplier",
        "thirty (30) days' prior written notice to Vendor",
    ),
]


def _pandoc_plain(docx_path: Path, mode: str) -> str:
    completed = subprocess.run(
        ["pandoc", f"--track-changes={mode}", "--wrap=none", "-t", "plain", str(docx_path)],
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    return completed.stdout.decode(errors="replace")


def _normalized_paragraphs(text: str) -> list[str]:
    paras = [re.sub(r"\s+", " ", p).strip() for p in text.split("\n\n")]
    return [p for p in paras if p]


def _splice_paragraph_block(
    doc_paragraphs: list[str], old_block: list[str], new_block: list[str]
) -> list[str]:
    """Finds `old_block` as a CONTIGUOUS run inside `doc_paragraphs` and
    replaces it with `new_block`. Used to build the expected post-export
    paragraph list purely from the SOURCE (pandoc's own rendering of the
    untouched original document + each redline's own clause-text/
    replacement_text pair) -- never from the writer's Hunks, so a bug that
    places correct text at the wrong position cannot escape detection by
    agreeing with itself."""
    n = len(old_block)
    for i in range(len(doc_paragraphs) - n + 1):
        if doc_paragraphs[i : i + n] == old_block:
            return doc_paragraphs[:i] + new_block + doc_paragraphs[i + n :]
    raise AssertionError(f"old paragraph block not found as a contiguous run: {old_block!r}")


def _splice_paragraph_block_flex(
    doc_paragraphs: list[str], old_block: list[str], new_block: list[str]
) -> tuple[list[str], bool]:
    """Same intent as `_splice_paragraph_block`, but tolerant of a
    paragraph-GRANULARITY mismatch between canonical ingest text's own
    "\\n\\n" splitting and pandoc's physical-paragraph splitting of the
    real .docx -- needed for `msa_runin.docx`, where several logical
    clause paragraphs genuinely live in ONE physical `<w:p>` (confirmed:
    the real "Limitation of Liability" clause there is a SINGLE `<w:p>`
    even though its canonical `clause.text` has 4 "\\n\\n"-separated
    paragraphs), so `old_block` (built from canonical text) can never
    equal any contiguous run of `doc_paragraphs` (built from pandoc's
    OWN, physical-paragraph-granularity splitting) element-for-element.

    Tries the STRICT element-for-element match first (this is what
    actually runs, and what determines the precision of the final
    comparison, for `msa_styled.docx`, where canonical and physical
    paragraph granularity line up 1:1). Only if that fails does it fall
    back to finding the smallest contiguous run of `doc_paragraphs`
    whose SPACE-JOINED text equals `old_block`'s own space-joined text,
    and splices in `new_block`'s space-joined text as a single element.
    Returns `(result, used_flex)` so the caller can downgrade the FINAL
    accept-paragraphs comparison to the same, coarser granularity only
    when this fallback actually fired -- `msa_styled`'s existing,
    stronger per-paragraph comparison is unaffected."""
    try:
        return _splice_paragraph_block(doc_paragraphs, old_block, new_block), False
    except AssertionError:
        pass
    target = " ".join(old_block)
    new_joined = " ".join(new_block)
    for w in range(1, len(doc_paragraphs) + 1):
        for i in range(len(doc_paragraphs) - w + 1):
            if " ".join(doc_paragraphs[i : i + w]) == target:
                return doc_paragraphs[:i] + [new_joined] + doc_paragraphs[i + w :], True
    raise AssertionError(
        f"old block not found as a contiguous run even after joining across paragraph "
        f"boundaries: {old_block!r}"
    )


def _run_combined_batch(result, zip_bytes, tmp_path, replacement_builder, *, tag: str):
    """Builds the `_COMBINED_ROWS` batch using `replacement_builder(clause,
    rung_text) -> str`, places/writes/verifies it in ONE combined call,
    runs the independent source-derived paragraph check and the per-row
    pandoc accept/reject oracle, and returns `(placement, write_result,
    final_bytes, rows_by_id, appendixed)` for any further (e.g.
    heading-specific) inspection by the caller. Does NOT check heading
    survival itself -- that is a separate concern with its own test, so
    it never short-circuits the oracle/reject checks below."""
    candidates: list[selection.RedlineCandidate] = []
    rows_by_id: dict[uuid.UUID, tuple] = {}
    for title, rule_key, old_marker, new_marker in _COMBINED_ROWS:
        clause = _clause_by_title(result, title)
        assert old_marker in clause.text, f"clause {title!r}: old_marker not found in fixture"
        rung_text = _rung_language(rule_key)
        assert new_marker in rung_text, f"{rule_key}: new_marker not in synthetic rung text"
        new_full_text = replacement_builder(clause, rung_text)
        cand = _cand(clause, new_full_text, label=clause.title)
        candidates.append(cand)
        rows_by_id[cand.redline_id] = (clause.ordinal, clause, old_marker, new_marker)

    # Also exercise an INSERTION alongside a REPLACE on truly adjacent
    # clauses in the same combined write: a new clause inserted right
    # after "Confidentiality"'s end while its own body (and the next
    # clause's) are ALSO being rewritten in this same batch -- an
    # insertion landing at the same xml_start as a neighbour's
    # replace-hunk boundary.
    clause_8 = _clause_by_title(result, "Confidentiality")
    insert_marker = f"NEW INSERTED CLAUSE ({tag}): Data Processing Addendum reference clause."
    insert_cand = selection.RedlineCandidate(
        redline_id=uuid.uuid4(),
        label="New clause after Confidentiality",
        status="accepted",
        is_insertion=True,
        proposed_text=insert_marker,
        anchor_kind="adjacent_family",
        anchor_char_start=clause_8.char_start,
        anchor_char_end=clause_8.char_end,
    )
    candidates.append(insert_cand)

    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    placement = selection.place_candidates(docx, alignment, candidates)

    appendixed = {a.redline_id for a in placement.appendix}
    placed_cand_ids = {c.redline_id for c in candidates} - appendixed
    assert insert_cand.redline_id not in appendixed, (
        f'[{tag}] the insertion after "Confidentiality" (alongside its own and its '
        "neighbour's rewrites in the same batch) was appendixed instead of placed"
    )

    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert set(wr.placed_redline_ids) == placed_cand_ids
    assert not wr.appendix_redline_ids

    final_bytes = repackage(zip_bytes, docx.document_part_path, wr.document_xml)
    final_path = tmp_path / f"combined_export_{tag}.docx"
    final_path.write_bytes(final_bytes)
    original_path = tmp_path / "original.docx"
    if not original_path.exists():
        original_path.write_bytes(zip_bytes)

    accept_paragraphs = _normalized_paragraphs(_pandoc_plain(final_path, "accept"))
    reject_paragraphs = _normalized_paragraphs(_pandoc_plain(final_path, "reject"))
    original_paragraphs = _normalized_paragraphs(_pandoc_plain(original_path, "accept"))

    # --- Independent, source-derived expected-content check (paragraph
    # level, never built from the writer's own Hunks): start from
    # pandoc's rendering of the UNTOUCHED original, and for each
    # whole-clause-rewrite redline replace its own clause-text paragraph
    # block (found as a contiguous run) with its own replacement_text's
    # paragraph block. For the insertion, splice insert_marker in right
    # after "Confidentiality"'s own paragraph block. This is the "expected" side
    # the real written output is checked against below -- never informed
    # by what the writer actually did.
    expected_paragraphs = list(original_paragraphs)
    clause_8_new_block = None
    any_flex = False
    for cand in candidates:
        if cand.redline_id in appendixed or cand.is_insertion:
            continue
        old_block = _normalized_paragraphs(cand.clause_text)
        new_block = _normalized_paragraphs(cand.replacement_text)
        expected_paragraphs, used_flex = _splice_paragraph_block_flex(
            expected_paragraphs, old_block, new_block
        )
        any_flex = any_flex or used_flex
        is_clause_8 = (
            cand.clause_char_start == clause_8.char_start
            and cand.clause_char_end == clause_8.char_end
        )
        if is_clause_8:
            clause_8_new_block = new_block
    # Clause 8 is itself being rewritten in this same batch, so the
    # insertion must be spliced in AFTER its post-rewrite block, not its
    # original text -- the original clause_8.text block no longer exists
    # in expected_paragraphs once the splice above has run.
    anchor_block = clause_8_new_block or _normalized_paragraphs(clause_8.text)
    expected_paragraphs, used_flex = _splice_paragraph_block_flex(
        expected_paragraphs, anchor_block, [*anchor_block, insert_marker]
    )
    any_flex = any_flex or used_flex

    if any_flex:
        # At least one redline's clause lives across a canonical-vs-
        # physical paragraph-granularity mismatch (confirmed real on
        # msa_runin.docx -- see _splice_paragraph_block_flex's own
        # docstring). Comparing at strict per-paragraph granularity would
        # then also have to assume the WRITER reproduces that exact same
        # (mis)alignment, which isn't something to assume -- so the
        # comparison itself drops to flattened, whitespace-normalized
        # full-document text. This is coarser than the per-paragraph
        # check msa_styled gets (identical content, less precise about
        # exactly where paragraph breaks fall), but still fully
        # source-derived and non-circular.
        expected_flat = re.sub(r"\s+", " ", " ".join(expected_paragraphs)).strip()
        accept_flat = re.sub(r"\s+", " ", " ".join(accept_paragraphs)).strip()
        assert accept_flat == expected_flat, (
            f"[{tag}] REAL BUG -- the exported document's pandoc accept-all text (flattened, "
            "whitespace-normalized) does not match the independently-reconstructed expected "
            "text (pandoc's own rendering of the ORIGINAL document, with each redline's own "
            "clause-text replaced by its own replacement_text, computed without ever touching "
            "the writer's Hunks) -- content may have landed in the wrong place.\n"
            f"  expected: {expected_flat!r}\n"
            f"  actual:   {accept_flat!r}"
        )
    else:
        assert accept_paragraphs == expected_paragraphs, (
            f"[{tag}] REAL BUG -- the exported document's pandoc accept-all paragraphs do not "
            "match the independently-reconstructed expected paragraphs (pandoc's own rendering "
            "of the ORIGINAL document, with each redline's own clause-text block replaced by "
            "its own replacement_text block, computed without ever touching the writer's "
            "Hunks) -- content may have landed in the wrong place.\n"
            f"  expected: {expected_paragraphs!r}\n"
            f"  actual:   {accept_paragraphs!r}"
        )

    # --- pandoc oracle, every placed row, not just one sample.
    accept_text = "\n\n".join(accept_paragraphs)
    reject_text = "\n\n".join(reject_paragraphs)
    oracle_failures = []
    for redline_id, (ordinal, _row_clause, old_marker, new_marker) in rows_by_id.items():
        if redline_id in appendixed:
            continue
        ok = (
            new_marker in accept_text
            and old_marker not in accept_text
            and old_marker in reject_text
            and new_marker not in reject_text
        )
        if not ok:
            oracle_failures.append(
                {
                    "ordinal": ordinal,
                    "new_marker_in_accept": new_marker in accept_text,
                    "old_marker_in_accept": old_marker in accept_text,
                    "old_marker_in_reject": old_marker in reject_text,
                    "new_marker_in_reject": new_marker in reject_text,
                }
            )
    assert insert_marker in accept_text and insert_marker not in reject_text
    assert not oracle_failures, (
        f"[{tag}] pandoc accept/reject oracle failed for rows: {oracle_failures}"
    )

    # --- reject-all must restore the ORIGINAL document (paragraph-level,
    # not byte-for-byte).
    assert reject_paragraphs == original_paragraphs, (
        f"[{tag}] REAL BUG -- pandoc's --track-changes=reject output does not match the "
        "original document's own text at the paragraph level"
    )

    print(
        f"\n--- combined export [{tag}]: {len(candidates)} redlines across "
        f"{len({r[0] for r in rows_by_id.values()}) + 1} clauses "
        f"({len(_COMBINED_ROWS)} rewrites + 1 insertion), "
        f"{len(placement.appendix)} appendixed, all pandoc oracle rows passed ---"
    )
    return placement, wr, final_bytes, rows_by_id, appendixed


def _pandoc_available() -> bool:
    try:
        subprocess.run(["pandoc", "--version"], capture_output=True, timeout=15, check=False)
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


_PANDOC_SKIP = pytest.mark.skipif(
    not _pandoc_available(), reason="pandoc not available in this environment"
)


@_PANDOC_SKIP
def test_combined_export_many_redlines_pandoc_oracle_heading_preserving(styled, tmp_path):
    """Contrast run: if `replacement_text` keeps the clause's own
    heading (the construction a defensive test-writer might assume is
    "the" production shape), the whole batch -- 8 whole-clause rewrites
    plus one insertion, all in ONE write -- places cleanly and both the
    independent paragraph-level reconstruction and the per-row pandoc
    accept/reject oracle pass with 0 failures."""
    result, zip_bytes = styled
    _run_combined_batch(
        result,
        zip_bytes,
        tmp_path,
        _production_heading_preserving_replacement_text,
        tag="heading_preserving",
    )


@_PANDOC_SKIP
def test_combined_export_many_redlines_pandoc_oracle_headless(styled, tmp_path):
    """The shape `generate.py` actually produces today for a whole-clause
    LLM rewrite (see `_production_full_rewrite_replacement_text`'s
    docstring) -- `replacement_text` has no heading, `clause_char_start/
    end` still spans the full clause including its heading. The
    independent paragraph-level reconstruction and the pandoc oracle
    both still pass with 0 failures (export faithfully places exactly
    what it was given, in the right position) -- the heading itself is
    checked separately, in `test_whole_clause_rewrite_destroys_heading_
    paragraph_text` below, since conflating it with this assertion would
    stop the oracle/reject checks here from ever running at all."""
    result, zip_bytes = styled
    _run_combined_batch(
        result,
        zip_bytes,
        tmp_path,
        _production_full_rewrite_replacement_text_2arg,
        tag="headless_styled",
    )


@_PANDOC_SKIP
def test_combined_export_many_redlines_pandoc_oracle_heading_preserving_runin(runin, tmp_path):
    """Same contrast batch as
    `test_combined_export_many_redlines_pandoc_oracle_heading_preserving`,
    run against `msa_runin.docx` instead of `msa_styled.docx` -- the
    fixture where several logical clause paragraphs are run into ONE
    physical Word paragraph (heading and first body sentence share a
    paragraph, no break between them), a materially different
    structural shape most likely to expose anything the msa_styled-only
    run couldn't see. Same source-built verification (pandoc's
    rendering of the ORIGINAL msa_runin document + each redline's own
    clause-text/replacement_text splice, never any hunk-derived
    `_accept_all`-style helper). Appendix outcomes are acceptable for any
    row; wrong content is not."""
    result, zip_bytes = runin
    _run_combined_batch(
        result,
        zip_bytes,
        tmp_path,
        _production_heading_preserving_replacement_text,
        tag="heading_preserving_runin",
    )


@_PANDOC_SKIP
def test_combined_export_many_redlines_pandoc_oracle_headless_runin(runin, tmp_path):
    """Same headless batch as
    `test_combined_export_many_redlines_pandoc_oracle_headless`, run
    against `msa_runin.docx`. See that test and `_production_full_
    rewrite_replacement_text`'s docstring for why headless is the shape
    `generate.py` actually produces for a whole-clause rewrite today.
    Heading survival on msa_runin's run-in paragraphs is NOT asserted
    here (that would need its own, separately-designed check, since the
    heading isn't even in its own paragraph here to begin with) -- this
    test is only the content-accuracy oracle: does the right text end up
    in the right place, same question as the styled run."""
    result, zip_bytes = runin
    _run_combined_batch(
        result,
        zip_bytes,
        tmp_path,
        _production_full_rewrite_replacement_text_2arg,
        tag="headless_runin",
    )


def test_whole_clause_rewrite_destroys_heading_paragraph_text(styled, tmp_path):
    """Precise, XML-level finding (not paragraph-text-search, which can't
    tell "heading paragraph deleted" from "heading-styled paragraph's
    text replaced") for the SAME headless batch as the test above: for
    every placed whole-clause rewrite, the clause's own heading
    paragraph (pStyle Heading1, or whatever style it carries) is NOT
    removed as a paragraph -- it survives as a `<w:p>` -- but its TEXT is
    wrapped in `<w:del>` and the rewrite's new body text is inserted as
    an `<w:ins>` INSIDE THAT SAME PARAGRAPH, inheriting its heading
    style. So after accept: the clause's heading number/title is gone
    entirely, and the paragraph that used to carry it now holds the new
    body prose, still styled as a heading. Nothing is deleted at the
    paragraph level, so this does NOT by itself establish that later
    clauses get renumbered on a numbered document (whether numbering
    shifts depends on whether it's driven by paragraph count against
    that style, which this test does not determine -- left to the
    numbered-fixture agent's own coverage).

    Root cause, precisely, with the correct citation (an earlier version
    of this finding incorrectly cited `drafting_clause.md`, which is a
    DIFFERENT prompt for a different feature -- drafting a brand new
    clause from scratch -- not the one the redline-rewrite path actually
    uses):
      - The real prompt this path uses, `app/core/llm/prompts/
        redline_generate.md`, says `replacement_text` should be "your
        preferred revised clause text in full" -- it does NOT explicitly
        say whether to include or omit the heading, in either direction.
      - `app/services/redline/targeting.splice_replacement` -- the only
        code that re-attaches generated text to a WIDER span -- only
        runs when `target_is_nested` is True, which (per `generate.py`'s
        own comment) is never true on today's flat clause tree for a
        whole-clause-rewrite flag.
      - The "verbatim rung language, no LLM" path (`generate.py`'s own
        `alt_sources[...] == "verbatim"` swap) is ALSO gated on
        `target_text is not None`, i.e. also dead on today's data (per
        that code's own comment) -- so there is, today, no deterministic
        path that could guarantee either behavior; it rests entirely on
        what the LLM itself chooses to return for "in full", which this
        test cannot call and therefore cannot settle either way.
    So the fair, conditional statement is: EXPORT has no special
    knowledge that a clause's first paragraph is its own heading, and no
    safeguard against a `replacement_text` that omits it -- if the
    upstream LLM ever produces a headless full-clause rewrite (plausible
    given the prompt's own silence on the point, and given a SIBLING
    prompt in this same codebase, `drafting_clause.md`, explicitly
    instructs a different drafting feature to omit headings), export
    will destroy the heading's own text with no warning. This is not
    confirmed as something that happens today in a live LLM call; it is
    confirmed as something export does nothing to prevent."""
    result, zip_bytes = styled
    _, wr, final_bytes, rows_by_id, appendixed = _run_combined_batch(
        result, zip_bytes, tmp_path, _production_full_rewrite_replacement_text_2arg, tag="headless2"
    )
    final_zf = zipfile.ZipFile(io.BytesIO(final_bytes))
    final_root = etree.fromstring(final_zf.read("word/document.xml"))

    findings = []
    for ordinal, clause, _old, _new in rows_by_id.values():
        heading = (clause.heading_text or "").strip()
        if not heading:
            continue
        heading_paragraph = None
        for p in final_root.iter(_qn("p")):
            # <w:delText> is a DIFFERENT tag from <w:t> -- a heading that's
            # entirely wrapped in <w:del> has none of its text under <w:t>
            # at all, so this must search both.
            full = "".join(
                t.text or ""
                for t in (*p.findall(f".//{_qn('t')}"), *p.findall(f".//{_qn('delText')}"))
            )
            if heading in full:
                heading_paragraph = p
                break
        assert heading_paragraph is not None, (
            f"clause {ordinal}: heading paragraph vanished entirely"
        )
        del_text = "".join(t.text or "" for t in heading_paragraph.findall(f".//{_qn('delText')}"))
        ins_text = "".join(
            t.text or ""
            for ins in heading_paragraph.findall(f".//{_qn('ins')}")
            for t in ins.findall(f".//{_qn('t')}")
        )
        p_style_el = heading_paragraph.find(f"{_qn('pPr')}/{_qn('pStyle')}")
        p_style = p_style_el.get(_qn("val")) if p_style_el is not None else None
        heading_destroyed = heading in del_text and len(ins_text.strip()) > 0
        if heading_destroyed:
            findings.append((ordinal, heading, p_style))

    assert findings, (
        "expected every placed headless whole-clause rewrite to destroy its own heading "
        "paragraph's text this way -- if this list is now empty, the behavior changed "
        "(for the better) and this test's claim is stale"
    )
    print(
        f"\n--- heading paragraphs with text destroyed (style retained): {findings} ---\n"
        "Precise consequence: after accept, each of these paragraphs keeps its original "
        "heading style but shows the NEW BODY TEXT instead of the clause's title/number -- "
        "the title/number is gone, and body content is now styled as a heading."
    )


def test_table_clause_whole_rewrite_is_appendixed_not_silently_dropped(styled):
    """Clause 6 ("Fees and Payment") has a markdown-table body. Deliberately
    excluded from the big combined batch above so its outcome doesn't get
    lost in aggregate pass/fail noise -- pinned here on its own: a real
    whole-clause rung-0 rewrite (payment.payment_terms) on this clause
    goes to the appendix (place_candidates cannot build a hunk across a
    table body this way), rather than placing. An appendix outcome is an
    ACCEPTABLE fallback per the task brief; what's not acceptable is a
    row silently vanishing from a combined batch's accounting -- this
    test exists so that outcome is explicit and will flag loudly if it
    ever changes (to crash, or to a wrong placement) instead of staying
    a clean appendix."""
    result, zip_bytes = styled
    clause = _clause(result, 6)
    assert clause.title == "Fees and Payment"
    assert "| Item | Annual Fee |" in clause.text

    rung_text = _rung_language("payment.payment_terms")
    new_text = _production_full_rewrite_replacement_text(rung_text)
    cand = _cand(clause, new_text, label=clause.title)

    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    placement = selection.place_candidates(docx, alignment, [cand])

    appendix_ids = {a.redline_id for a in placement.appendix}
    assert appendix_ids == {cand.redline_id}, (
        "expected the table-body whole-clause rewrite to go to the appendix; if it now "
        "places, update/remove this pin and fold clause 6 back into the combined batch"
    )
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert wr.appendix_redline_ids == [cand.redline_id]


# ---------------------------------------------------------------------------
# 3. Fault isolation.
# ---------------------------------------------------------------------------


def test_malformed_single_candidate_is_appendixed_not_crashing(styled):
    """The INTENDED isolation point, exercised through the real
    `place_candidates` entry point: one candidate with MISMATCHED (but
    structurally well-formed -- a real tuple of real dicts) `stored_
    tracked_changes` (a construction quirk upstream -- e.g. a stale/edited
    redline whose stored diff no longer matches its own clause text)
    alongside several good ones, in ONE `place_candidates` call.
    `place_candidates`'s own sanity guard (re-derived from
    `_reconstructed_old_text`) appendixes ONLY the bad one; the good ones
    still place. Contrast with the test below, where STRUCTURALLY
    malformed (not merely mismatched) tracked_changes crashes the whole
    batch instead."""
    result, zip_bytes = styled
    clauses = [c for c in result.clauses if c.level == 1 and c.title][:5]

    good_cands = [_cand(c, c.text.rstrip() + " Minor edit.\n\n") for c in clauses]

    bad_clause = _clause(result, 16)
    bad_text = bad_clause.text.rstrip() + " This edit has a corrupted tracked_changes column.\n\n"
    bad_cand = selection.RedlineCandidate(
        redline_id=uuid.uuid4(),
        label=bad_clause.title,
        status="accepted",
        is_insertion=False,
        proposed_text=bad_text,
        clause_char_start=bad_clause.char_start,
        clause_char_end=bad_clause.char_end,
        clause_text=bad_clause.text,
        replacement_text=bad_text,
        # Mismatched: well-formed dicts, but they don't reconstruct to
        # clause_text at all.
        stored_tracked_changes=_real_tracked_changes(
            "completely unrelated old text", "something else"
        ),
    )

    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    placement = selection.place_candidates(docx, alignment, [*good_cands, bad_cand])

    appendix_ids = {a.redline_id for a in placement.appendix}
    assert appendix_ids == {bad_cand.redline_id}
    wr = write_docx(docx, placement.edits, placement.appendix)
    verify_round_trip(docx, placement.edits, placement.appendix, wr)
    assert set(wr.placed_redline_ids) == {c.redline_id for c in good_cands}
    assert wr.appendix_redline_ids == [bad_cand.redline_id]


def test_structurally_malformed_tracked_changes_crashes_the_whole_batch(styled):
    """A code-level gap in `place_candidates`'s own sanity guard, NOT
    shown to be reachable through any real write path in this codebase --
    report it as exactly that, no stronger.

    `place_candidates`'s own sanity guard, `_reconstructed_old_text`
    (`app/services/export/selection.py`), does
    `change.get("op")`/`change.get("text")` on every element of a
    candidate's `stored_tracked_changes` tuple with NO type check at all.
    A single STRUCTURALLY malformed element -- not merely a mismatched
    dict (that case IS isolated fine, see the test above), but something
    that isn't a dict at all, e.g. a bare `None` -- makes
    `change.get(...)` raise `AttributeError` straight out of
    `place_candidates`, for the WHOLE batch, not isolated to the one bad
    redline. Confirmed directly against `place_candidates`, AND against
    the real, pure `service._build_export_docx`.

    However: the ONLY real write site for `Redline.tracked_changes`
    (`app/services/redline/persist.py` line ~432:
    `tracked_changes_serialised = [dataclasses.asdict(c) for c in
    render_result.tracked_changes]`) always writes well-formed `Change`
    dataclass dicts -- grepping for other writers (`app/api/routes/
    redlines.py`, `app/db/repositories/redline_repo.py`) found none that
    write this column at all, let alone a bare `None` element. So this
    test's `(None, {...})` input is SYNTHETIC: it demonstrates a real gap
    in `place_candidates`'s own defensiveness (no per-candidate exception
    isolation for a structurally malformed element), but a path from any
    real write site to this exact shape was NOT shown reachable in this
    pass. Report it as: "no per-candidate exception isolation inside
    place_candidates for a structurally malformed stored_tracked_changes
    element; trigger not shown reachable via any real write path today.\""""
    result, zip_bytes = styled
    clauses = [c for c in result.clauses if c.level == 1 and c.title][:5]
    good_cands = [_cand(c, c.text.rstrip() + " Minor edit.\n\n") for c in clauses]

    bad_clause = _clause(result, 16)
    bad_text = bad_clause.text.rstrip() + " edit.\n\n"
    bad_cand = selection.RedlineCandidate(
        redline_id=uuid.uuid4(),
        label=bad_clause.title,
        status="accepted",
        is_insertion=False,
        proposed_text=bad_text,
        clause_char_start=bad_clause.char_start,
        clause_char_end=bad_clause.char_end,
        clause_text=bad_clause.text,
        replacement_text=bad_text,
        # Structurally malformed: a bare None where a dict is expected.
        stored_tracked_changes=(None, {"op": "equal", "text": "x"}),
    )
    all_cands = [*good_cands, bad_cand]

    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    with pytest.raises(AttributeError, match="'NoneType' object has no attribute 'get'"):
        selection.place_candidates(docx, alignment, all_cands)

    # And the real, pure, production entry point -- no DB, no bypass.
    with pytest.raises(AttributeError, match="'NoneType' object has no attribute 'get'"):
        export_service._build_export_docx(zip_bytes, result.document.text, all_cands)


def test_one_bad_redline_can_abort_the_whole_write(styled):
    """A SECOND, lower-priority way the same conclusion is reachable: when
    a redline's hunk reaches `write_docx` WITHOUT having been caught by
    `place_candidates`'s own cross-redline overlap check (bypassing
    `place_candidates` by handing `write_docx` a manually-built extra
    `RedlineEdit`, simulating whatever upstream construction quirk could
    let that happen -- not reachable through the real
    `place_candidates` -> `write_docx` call sequence `service.py` actually
    uses, unlike the test above). `write_docx`'s own `_validate_redline`/
    `_validate_hunk` pre-pass ONLY checks each `RedlineEdit`'s hunks
    against each other and against the pristine XML -- it has NO
    cross-edit overlap check of its own. `place_candidates` is the ONLY
    gate; bypass it and write_docx has no defense in depth."""
    result, zip_bytes = styled
    clauses = [c for c in result.clauses if c.level == 1 and c.title][:5]
    good_cands = [
        _cand(c, c.text.replace("shall", "will", 1)) for c in clauses if "shall" in c.text
    ]
    assert len(good_cands) >= 3, "fixture no longer has >=3 top-level clauses containing 'shall'"

    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    placement = selection.place_candidates(docx, alignment, good_cands)
    assert not placement.appendix
    assert len(placement.edits) == len(good_cands)

    victim_edit = placement.edits[0]
    victim_hunk = victim_edit.hunks[0]
    overlap_start = victim_hunk.xml_start
    overlap_end = victim_hunk.xml_end + 8  # extends a few real chars past it
    overlap_deleted = "".join(c.char for c in docx.chars[overlap_start:overlap_end])
    bad_edit = RedlineEdit(
        redline_id=uuid.uuid4(),
        label="BAD-OVERLAP",
        hunks=[
            Hunk(
                xml_start=overlap_start,
                xml_end=overlap_end,
                deleted_text=overlap_deleted,
                inserted_text="X",
            )
        ],
        proposed_text="X",
    )

    edits_with_bad = [*placement.edits, bad_edit]

    # FACTUAL FINDING (confirmed below, not a surprise -- matches
    # service.py's own documented contract): write_docx has NO cross-edit
    # overlap check of its own. If this assertion ever starts failing
    # (write_docx stops raising here), that means write_docx gained its
    # own defense-in-depth against cross-edit overlap -- a welcome
    # change, not a regression -- and this test should be updated to
    # check isolation instead.
    with pytest.raises(AssertionError, match="no deletion to anchor insertion to"):
        write_docx(docx, edits_with_bad, placement.appendix)


def test_two_overlapping_candidates_on_same_clause_via_real_build_export_docx(styled):
    """The task's own example for fault isolation, run through the REAL
    production entry point (`service._build_export_docx`, no DB, no
    bypass of `place_candidates`): two candidates genuinely targeting
    the SAME clause with overlapping spans (two different flags both
    producing a whole-clause-rewrite redline for clause 16 -- entirely
    plausible: two different playbook rules matching the same clause),
    alongside 5 good, unrelated candidates, all in ONE call.

    Confirms the INTENDED behavior works end to end through the real
    function `export_contract_version` actually calls: `place_candidates`'s
    own cross-redline overlap check (`_half_open_overlap`) appendixes
    BOTH clashing candidates (neither partially wins), the whole export
    still SUCCEEDS (no exception), and all 5 good, non-overlapping
    candidates place normally. This is the correct counterpoint to the
    two tests above: when the "bad" input is a genuine overlap that
    `place_candidates` is actually designed to catch, isolation works as
    documented -- it's the STRUCTURALLY malformed input (test above) and
    the write_docx-bypass (test above that) where the real gaps are."""
    result, zip_bytes = styled
    clauses = [c for c in result.clauses if c.level == 1 and c.title][:5]
    good_cands = [_cand(c, c.text.rstrip() + " Minor edit.\n\n") for c in clauses]

    clash_clause = _clause(result, 16)
    cand_one = _cand(
        clash_clause,
        clash_clause.text.rstrip() + " Edit variant ONE.\n\n",
        redline_id=uuid.UUID(int=1),
    )
    cand_two = _cand(
        clash_clause,
        clash_clause.text.rstrip() + " Edit variant TWO.\n\n",
        redline_id=uuid.UUID(int=2),
    )
    all_cands = [*good_cands, cand_one, cand_two]

    final_bytes = export_service._build_export_docx(zip_bytes, result.document.text, all_cands)
    assert final_bytes  # the whole export succeeds -- no exception

    # Independently re-derive the same placement to confirm WHERE each
    # candidate actually ended up (service._build_export_docx itself
    # doesn't return this split).
    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    placement = selection.place_candidates(docx, alignment, all_cands)
    assert {a.redline_id for a in placement.appendix} == {cand_one.redline_id, cand_two.redline_id}
    assert {e.redline_id for e in placement.edits} == {c.redline_id for c in good_cands}


def test_duplicate_redline_id_in_placed_and_appendix_fails_verification(styled):
    """A different, easy-to-reach construction quirk: a dedupe/bookkeeping
    bug that lets the SAME redline_id appear in both the placed list and
    the appendix list reaching `verify_round_trip`. `write_docx` is given
    the SAME bogus (duplicated) appendix list it's supposed to have
    produced consistently with `wr`, so the only inconsistency verify_
    round_trip sees is the deliberately-introduced duplicate -- not an
    accidental mismatch between what the writer saw and what the test
    passes it. Confirms this raises `VerificationFailedError` on exactly
    the invariant check named -- and, per `service.py`'s own module
    docstring ("Any unhandled exception out of step 3 (including a
    verification failure) propagates as `ExportBuildFailedError`"), this
    is DOCUMENTED, in-scope behavior: one such redline aborts the whole
    export, 500, no partial file -- not a surprise bug, but worth having
    a concrete repro for."""
    result, zip_bytes = styled
    clauses = [c for c in result.clauses if c.level == 1 and c.title][:5]
    good_cands = [_cand(c, c.text.rstrip() + " Minor edit.\n\n") for c in clauses]

    docx = read_docx(zip_bytes)
    alignment = align_document(result.document.text, docx)
    placement = selection.place_candidates(docx, alignment, good_cands)
    assert not placement.appendix

    duplicate_id = good_cands[0].redline_id
    bogus_appendix = [AppendixItem(redline_id=duplicate_id, label="dup", proposed_text="dup")]

    # write_docx itself sees the bogus appendix list too, so `wr` and the
    # `bogus_appendix` passed to verify_round_trip are mutually
    # consistent -- the ONLY invariant violation is the duplicate id
    # itself, exactly the case the exception message names.
    wr = write_docx(docx, placement.edits, bogus_appendix)
    assert duplicate_id in wr.placed_redline_ids
    assert duplicate_id in wr.appendix_redline_ids

    with pytest.raises(VerificationFailedError, match="appears in both placed and appendix"):
        verify_round_trip(docx, placement.edits, bogus_appendix, wr)


# ---------------------------------------------------------------------------
# 4. w:sdt (content control) coverage -- never exercised by any prior
# agent's tests.
# ---------------------------------------------------------------------------


def _wrap_word_in_sdt(root: etree._Element, paragraph_needle: str, word: str) -> None:
    """Mutates `root` in place: finds the first `<w:p>` whose plain text
    contains `paragraph_needle`, splits that paragraph's first run's text
    around the first occurrence of `word`, and wraps JUST that word's own
    new run in a `<w:sdt>` (simulating an inline content control -- e.g. a
    Word date picker or dropdown -- sitting mid-sentence, directly
    adjacent to real clause prose on both sides)."""
    target_p = None
    for p in root.iter(_qn("p")):
        full = "".join(t.text or "" for t in p.findall(f".//{_qn('t')}"))
        if paragraph_needle in full:
            target_p = p
            break
    assert target_p is not None
    r = target_p.find(_qn("r"))
    assert r is not None
    t = r.find(_qn("t"))
    assert t is not None and t.text and word in t.text
    full_text = t.text
    i1 = full_text.index(word)
    i2 = i1 + len(word)
    before, mid, after = full_text[:i1], full_text[i1:i2], full_text[i2:]

    def make_run(txt: str) -> etree._Element:
        nr = etree.Element(_qn("r"))
        nt = etree.SubElement(nr, _qn("t"))
        nt.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        nt.text = txt
        return nr

    idx = list(target_p).index(r)
    target_p.remove(r)
    sdt = etree.Element(_qn("sdt"))
    sdt_pr = etree.SubElement(sdt, _qn("sdtPr"))
    etree.SubElement(sdt_pr, _qn("id")).set(_qn("val"), "424242")
    etree.SubElement(sdt_pr, _qn("dropDownList"))  # a restricted-value content control
    sdt_content = etree.SubElement(sdt, _qn("sdtContent"))
    sdt_content.append(make_run(mid))

    target_p.insert(idx, make_run(before))
    target_p.insert(idx + 1, sdt)
    target_p.insert(idx + 2, make_run(after))


def _mutate_with_sdt(zip_bytes: bytes, paragraph_needle: str, word: str) -> bytes:
    zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    root = etree.fromstring(zf.read("word/document.xml"))
    _wrap_word_in_sdt(root, paragraph_needle, word)
    return repackage(
        zip_bytes,
        "word/document.xml",
        etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True),
    )


@_PANDOC_SKIP
def test_edit_entirely_inside_sdt_content_control_does_not_corrupt(styled):
    """Clause 2's body contains "Supplier shall provide the Services..." --
    wraps "shall" in its own inline `<w:sdt>` (dropdown content control),
    then runs a real edit whose replacement diff touches ONLY that one
    word (`shall` -> `will`), so the Hunk's range sits ENTIRELY inside the
    content control. Acceptable outcomes per the task: placed-and-correct,
    or appendixed. NOT acceptable: a crash, or `verify_round_trip` failing
    to catch corrupted output."""
    result, zip_bytes = styled
    clause = _clause(result, 2)
    assert clause.title == "Services"

    mutated_zip = _mutate_with_sdt(zip_bytes, "provide the Services to Customer", "shall")

    # The reader must not crash on a document containing a w:sdt.
    docx = read_docx(mutated_zip)
    alignment = align_document(result.document.text, docx)

    new_text = clause.text.replace("shall", "will", 1)
    cand = _cand(clause, new_text)
    placement = selection.place_candidates(docx, alignment, [cand])

    if placement.appendix:
        assert cand.redline_id in {a.redline_id for a in placement.appendix}
        return  # appendixing a content-control-adjacent edit is acceptable

    wr = write_docx(docx, placement.edits, placement.appendix)
    assert cand.redline_id in wr.placed_redline_ids
    verify_round_trip(docx, placement.edits, placement.appendix, wr)  # must not raise

    final_bytes = repackage(mutated_zip, docx.document_part_path, wr.document_xml)
    final_zf = zipfile.ZipFile(io.BytesIO(final_bytes))
    final_root = etree.fromstring(final_zf.read("word/document.xml"))

    sdts = list(final_root.iter(_qn("sdt")))
    assert len(sdts) == 1, f"expected exactly 1 <w:sdt> to survive, found {len(sdts)}"

    import tempfile

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "sdt_export.docx"
        p.write_bytes(final_bytes)
        accept_text = _pandoc_plain(p, "accept")
        reject_text = _pandoc_plain(p, "reject")
    assert "will provide the Services to Customer" in accept_text
    assert "shall provide the Services to Customer" in reject_text
    assert "will provide the Services to Customer" not in reject_text


@_PANDOC_SKIP
def test_edit_crossing_sdt_content_control_boundary_does_not_corrupt(styled):
    """A GENUINELY crossing edit: "shall" is wrapped in its own inline
    `<w:sdt>` as above, but this time the redline rewrites the WHOLE
    sentence containing it ("Supplier shall provide the Services to
    Customer in accordance with this Agreement and each Order Form." ->
    a differently-worded sentence), so the diff's word-level Hunks
    genuinely start BEFORE the content control and end AFTER it --
    confirmed below by asserting the first Hunk's deleted_text spans both
    the sdt-wrapped word and real text on at least one side of it, not
    merely a hunk that happens to sit entirely inside the control (that
    case is covered separately above)."""
    result, zip_bytes = styled
    clause = _clause(result, 2)
    assert clause.title == "Services"

    mutated_zip = _mutate_with_sdt(zip_bytes, "provide the Services to Customer", "shall")
    docx = read_docx(mutated_zip)
    alignment = align_document(result.document.text, docx)

    old_sentence = (
        "Supplier shall provide the Services to Customer in accordance with "
        "this Agreement and each Order Form."
    )
    new_sentence = (
        "Supplier will deliver the Services to Customer under the terms of "
        "this Agreement and any applicable Order Form."
    )
    assert old_sentence in clause.text
    new_text = clause.text.replace(old_sentence, new_sentence)
    cand = _cand(clause, new_text)
    placement = selection.place_candidates(docx, alignment, [cand])

    if placement.appendix:
        assert cand.redline_id in {a.redline_id for a in placement.appendix}
        return  # appendixing is an acceptable fallback

    assert placement.edits and placement.edits[0].redline_id == cand.redline_id
    hunks = placement.edits[0].hunks
    # Confirm at least one Hunk's deleted_text genuinely crosses the sdt
    # boundary: it must contain "shall" (inside the control) together
    # with at least one real character immediately adjacent to it that
    # sits OUTSIDE the control.
    crossing = any("shall" in h.deleted_text and len(h.deleted_text) > len("shall") for h in hunks)
    assert crossing, f"no hunk genuinely crosses the sdt boundary: {hunks!r}"

    wr = write_docx(docx, placement.edits, placement.appendix)
    assert cand.redline_id in wr.placed_redline_ids
    verify_round_trip(docx, placement.edits, placement.appendix, wr)  # must not raise

    final_bytes = repackage(mutated_zip, docx.document_part_path, wr.document_xml)
    final_zf = zipfile.ZipFile(io.BytesIO(final_bytes))
    final_root = etree.fromstring(final_zf.read("word/document.xml"))
    sdts = list(final_root.iter(_qn("sdt")))
    assert len(sdts) == 1, f"expected exactly 1 <w:sdt> to survive, found {len(sdts)}"

    import tempfile

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "sdt_cross_export.docx"
        p.write_bytes(final_bytes)
        accept_text = _pandoc_plain(p, "accept")
        reject_text = _pandoc_plain(p, "reject")
    assert "will deliver the Services to Customer under the terms of" in accept_text
    assert old_sentence in reject_text
    assert "will deliver the Services" not in reject_text
