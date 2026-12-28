"""Tests for export module 3c: the service layer's call order and error
mapping. `selection.load_candidates`/`gate.run_export_gate`/storage/the
pure build pipeline are all patched out here -- this file is only
responsible for the ORDER those pieces are called in and how their
outcomes map to `AppError`/`ExportBlocked`/`ExportBuildFailedError`, not
for re-testing any of their own internals (covered in `test_export_
selection.py`/`test_export_gate.py`/`test_docx_writer.py`).
"""

from __future__ import annotations

import dataclasses
import io
import uuid
import zipfile
from unittest.mock import AsyncMock, patch

import pytest
from lxml import etree

import app.services.export.service as service_module
from app.api.errors import AppError
from app.core.diff.differ import diff
from app.services.export.docx_reader import align_document, read_docx
from app.services.export.docx_writer import verify_round_trip, write_docx
from app.services.export.gate import Blocker, ExportGateResult
from app.services.export.selection import (
    LoadResult,
    RedlineCandidate,
    _merge_replace_ops,
    place_candidates,
)
from app.services.export.service import (
    ExportBlocked,
    ExportBuildFailedError,
    _build_export_docx,
    export_contract_version,
)
from tests.unit.test_docx_reader import _build_docx, _real_case

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W = f"{{{_W_NS}}}"


def _obj(**kwargs):
    class _O:
        pass

    o = _O()
    for k, v in kwargs.items():
        setattr(o, k, v)
    return o


def _session(contract, version) -> AsyncMock:
    session = AsyncMock()

    async def _get(_model, id_):
        return version if id_ == version.id else None

    session.get = AsyncMock(side_effect=_get)
    return session


def _version(*, contract_id, source_format="docx", version_id=None) -> object:
    return _obj(
        id=version_id or uuid.uuid4(),
        contract_id=contract_id,
        source_format=source_format,
        object_key="contracts/some-key.docx",
        canonical_text="canonical text",
        version_number=3,
    )


def _empty_load_result() -> LoadResult:
    return LoadResult(kept=[], winners=[], skipped=[], proposed_count=0, escalated_count=0)


@pytest.mark.asyncio
async def test_missing_contract_is_404():
    session = AsyncMock()
    with patch.object(
        service_module.contract_repo, "get_contract", new=AsyncMock(return_value=None)
    ):
        with pytest.raises(AppError) as excinfo:
            await export_contract_version(session, uuid.uuid4(), uuid.uuid4())

    assert excinfo.value.status_code == 404
    assert excinfo.value.code == "contract_not_found"


@pytest.mark.asyncio
async def test_version_belonging_to_another_contract_is_404():
    contract_id = uuid.uuid4()
    other_contract_id = uuid.uuid4()
    contract = _obj(id=contract_id, title="Acme MSA")
    version = _version(contract_id=other_contract_id)
    session = _session(contract, version)

    with patch.object(
        service_module.contract_repo, "get_contract", new=AsyncMock(return_value=contract)
    ):
        with pytest.raises(AppError) as excinfo:
            await export_contract_version(session, contract_id, version.id)

    assert excinfo.value.status_code == 404
    assert excinfo.value.code == "version_not_found"


@pytest.mark.asyncio
async def test_non_docx_version_is_422():
    contract_id = uuid.uuid4()
    contract = _obj(id=contract_id, title="Acme MSA")
    version = _version(contract_id=contract_id, source_format="pdf")
    session = _session(contract, version)

    with patch.object(
        service_module.contract_repo, "get_contract", new=AsyncMock(return_value=contract)
    ):
        with pytest.raises(AppError) as excinfo:
            await export_contract_version(session, contract_id, version.id)

    assert excinfo.value.status_code == 422
    assert excinfo.value.code == "export_requires_docx"


@pytest.mark.asyncio
async def test_blocked_gate_never_touches_storage():
    contract_id = uuid.uuid4()
    contract = _obj(id=contract_id, title="Acme MSA")
    version = _version(contract_id=contract_id)
    session = _session(contract, version)
    gate_result = ExportGateResult(
        blockers=[Blocker(clause_label="1.2 Liability", reason="Requires approval.")],
        proposed_count=0,
        no_redline_flag_count=0,
    )
    storage_get = AsyncMock()

    with (
        patch.object(
            service_module.contract_repo, "get_contract", new=AsyncMock(return_value=contract)
        ),
        patch.object(
            service_module.selection,
            "load_candidates",
            new=AsyncMock(return_value=_empty_load_result()),
        ),
        patch.object(
            service_module.gate, "run_export_gate", new=AsyncMock(return_value=gate_result)
        ),
        patch.object(
            service_module, "get_storage", return_value=_obj(get=storage_get)
        ) as get_storage_mock,
    ):
        result = await export_contract_version(session, contract_id, version.id)

    assert isinstance(result, ExportBlocked)
    assert result.gate_result is gate_result
    get_storage_mock.assert_not_called()
    storage_get.assert_not_called()


@pytest.mark.asyncio
async def test_missing_stored_file_is_404():
    contract_id = uuid.uuid4()
    contract = _obj(id=contract_id, title="Acme MSA")
    version = _version(contract_id=contract_id)
    session = _session(contract, version)
    clean_gate_result = ExportGateResult(blockers=[], proposed_count=0, no_redline_flag_count=0)

    def _raise_key_error(_key):
        raise KeyError("missing object")

    with (
        patch.object(
            service_module.contract_repo, "get_contract", new=AsyncMock(return_value=contract)
        ),
        patch.object(
            service_module.selection,
            "load_candidates",
            new=AsyncMock(return_value=_empty_load_result()),
        ),
        patch.object(
            service_module.gate, "run_export_gate", new=AsyncMock(return_value=clean_gate_result)
        ),
        patch.object(service_module, "get_storage", return_value=_obj(get=_raise_key_error)),
    ):
        with pytest.raises(AppError) as excinfo:
            await export_contract_version(session, contract_id, version.id)

    assert excinfo.value.status_code == 404
    assert excinfo.value.code == "file_not_found"


@pytest.mark.asyncio
async def test_build_failure_raises_export_build_failed_error_not_appeerror():
    contract_id = uuid.uuid4()
    contract = _obj(id=contract_id, title="Acme MSA")
    version = _version(contract_id=contract_id)
    session = _session(contract, version)
    clean_gate_result = ExportGateResult(blockers=[], proposed_count=0, no_redline_flag_count=0)

    with (
        patch.object(
            service_module.contract_repo, "get_contract", new=AsyncMock(return_value=contract)
        ),
        patch.object(
            service_module.selection,
            "load_candidates",
            new=AsyncMock(return_value=_empty_load_result()),
        ),
        patch.object(
            service_module.gate, "run_export_gate", new=AsyncMock(return_value=clean_gate_result)
        ),
        patch.object(service_module, "get_storage", return_value=_obj(get=lambda _k: b"bytes")),
        patch.object(
            service_module,
            "_build_export_docx",
            side_effect=RuntimeError("verification failed"),
        ),
    ):
        with pytest.raises(ExportBuildFailedError):
            await export_contract_version(session, contract_id, version.id)


@pytest.mark.asyncio
async def test_happy_path_returns_export_ready_with_title_and_version_number():
    contract_id = uuid.uuid4()
    contract = _obj(id=contract_id, title="Acme MSA")
    version = _version(contract_id=contract_id)
    session = _session(contract, version)
    clean_gate_result = ExportGateResult(blockers=[], proposed_count=0, no_redline_flag_count=0)

    with (
        patch.object(
            service_module.contract_repo, "get_contract", new=AsyncMock(return_value=contract)
        ),
        patch.object(
            service_module.selection,
            "load_candidates",
            new=AsyncMock(return_value=_empty_load_result()),
        ),
        patch.object(
            service_module.gate, "run_export_gate", new=AsyncMock(return_value=clean_gate_result)
        ),
        patch.object(service_module, "get_storage", return_value=_obj(get=lambda _k: b"bytes")),
        patch.object(service_module, "_build_export_docx", return_value=b"final-docx-bytes"),
    ):
        result = await export_contract_version(session, contract_id, version.id)

    assert result.file_bytes == b"final-docx-bytes"
    assert result.contract_title == "Acme MSA"
    assert result.version_number == 3


# ---------------------------------------------------------------------------
# `_build_export_docx` itself (the ONE pure function meant to run inside
# `asyncio.to_thread`) against the REAL `msa_styled.docx` fixture -- the
# only thing none of the other test files exercise end to end: a genuine
# pure-insert diff op (not just a replacement), through the real reader,
# `place_candidates`, writer, verify, and repackage, read back with the
# real reader again.
# ---------------------------------------------------------------------------


def _paragraph_texts(zip_bytes: bytes, document_part_path: str) -> list[str]:
    zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    root = etree.fromstring(zf.read(document_part_path))
    return ["".join(t.text or "" for t in p.iter(f"{_W}t")) for p in root.iter(f"{_W}p")]


def test_build_export_docx_places_pure_insert_replacement_and_insertion_on_real_fixture():
    """Deliberately uses `.strip()`ped replacement text -- a real generated
    `replacement_text` won't reproduce `clause.text`'s own trailing
    paragraph-break tail (`"...\\n\\n"`) verbatim, and an untrimmed diff
    against that tail would cross a paragraph break and send every one of
    these to the appendix for no real reason (`place_candidates`'s own
    `.rstrip()` before diffing is what's under test here) -- and a
    realistic multi-paragraph insertion shape (`"{heading}\\n\\n{body}"`,
    `app.services.redline.insertion.build_insertion`'s own `text` format),
    not a single line."""
    document, clauses, docx, _alignment = _real_case("msa_styled_docx", "msa_styled.docx")
    definitions = next(c for c in clauses if c.ordinal == 1)
    term = next(c for c in clauses if c.ordinal == 5)

    # A genuine pure-insert diff op -- confirmed via `_merge_replace_ops`
    # before relying on it here: inserting "prior " produces a single op
    # with `old_start == old_end` (a zero-width insertion point), never a
    # delete+insert replace pair.
    term_replacement = term.text.replace(
        "gives written notice", "gives prior written notice"
    ).strip()
    ops = _merge_replace_ops(diff(term.text.strip(), term_replacement, mode="word"))
    assert len(ops) == 1
    assert ops[0].old_start == ops[0].old_end

    # Realistic `stored_tracked_changes` -- `render.py`/`operations.py`'s
    # own producers always diff against the RAW, untrimmed `clause.text`
    # (confirmed: `generate.py` passes `clause_text=clause.text` verbatim
    # into `render(original_text=clause_text, ...)`), never a stripped
    # copy, so the sanity guard's own `reconstructed != cand.clause_text`
    # comparison (against the full, untrimmed text) is exactly right as
    # written and must NOT trip here even though `replacement_text` itself
    # is `.strip()`ped.
    term_tracked_changes = tuple(
        dataclasses.asdict(c) for c in diff(term.text, term_replacement, mode="word")
    )

    pure_insert = RedlineCandidate(
        redline_id=uuid.uuid4(),
        label="Term",
        status="accepted",
        is_insertion=False,
        proposed_text=term_replacement,
        clause_char_start=term.char_start,
        clause_char_end=term.char_end,
        clause_text=term.text,
        replacement_text=term_replacement,
        stored_tracked_changes=term_tracked_changes,
    )
    definitions_replacement = definitions.text.replace("non-public", "confidential").strip()
    definitions_tracked_changes = tuple(
        dataclasses.asdict(c) for c in diff(definitions.text, definitions_replacement, mode="word")
    )
    replacement_edit = RedlineCandidate(
        redline_id=uuid.uuid4(),
        label="Definitions",
        status="accepted",
        is_insertion=False,
        proposed_text=definitions_replacement,
        clause_char_start=definitions.char_start,
        clause_char_end=definitions.char_end,
        clause_text=definitions.text,
        replacement_text=definitions_replacement,
        stored_tracked_changes=definitions_tracked_changes,
    )
    # `build_insertion`'s own shape: `f"{heading}\n\n{body}"`, where `body`
    # can itself be multiple `"\n\n"`-joined paragraphs -- never a single
    # line.
    insertion_text = (
        "8. INDEMNIFICATION\n\n"
        "Each party shall indemnify the other party against third-party "
        "claims arising from its own negligence."
    )
    insertion_redline = RedlineCandidate(
        redline_id=uuid.uuid4(),
        label="New clause",
        status="accepted",
        is_insertion=True,
        proposed_text=insertion_text,
        anchor_kind="adjacent_family",
        anchor_char_start=definitions.char_start,
        anchor_char_end=definitions.char_end,
    )

    output_bytes = _build_export_docx(
        docx.zip_bytes, document.text, [pure_insert, replacement_edit, insertion_redline]
    )

    reopened = read_docx(output_bytes)  # must not raise -- a valid, re-readable .docx
    paragraphs = _paragraph_texts(output_bytes, reopened.document_part_path)

    # The pure insert landed with exactly the right spacing (not
    # "priorwritten"/"prior  written") in EXACTLY one paragraph -- ruling
    # out a false pass from the appendix also printing the proposed text
    # verbatim somewhere else in the document.
    matches = [p for p in paragraphs if "gives prior written notice" in p]
    assert len(matches) == 1
    assert matches[0].startswith("Thereafter,")

    # The Definitions edit actually landed too (same false-pass concern).
    definitions_matches = [p for p in paragraphs if "means all non-public information" in p]
    assert definitions_matches == []
    assert any("means all confidential information" in p for p in paragraphs)

    # The inserted heading AND its body each landed as their OWN
    # paragraph, directly between the "Fees" definition paragraph and the
    # "2. Services" heading -- not merged into one paragraph, and not
    # merely present somewhere in the document.
    fees_idx = next(i for i, p in enumerate(paragraphs) if p.startswith('"Fees" means'))
    services_idx = next(i for i, p in enumerate(paragraphs) if p.strip().startswith("2. Services"))
    assert services_idx == fees_idx + 3
    assert paragraphs[fees_idx + 1] == "8. INDEMNIFICATION"
    assert paragraphs[fees_idx + 2] == (
        "Each party shall indemnify the other party against third-party "
        "claims arising from its own negligence."
    )


# ---------------------------------------------------------------------------
# Boundary cases (ad hoc during review, promoted to permanent tests): two
# placements anchored/edited right next to each other, confirmed NOT to
# raise in the real writer/verify despite `place_candidates`'s own overlap
# check not flagging either pair (by design -- see `_half_open_overlap`).
# ---------------------------------------------------------------------------


def test_two_insertions_at_the_same_anchor_point_both_place_without_raising():
    """Likely in practice: several missing clauses all anchored to the
    same adjacent family. Both insert cleanly, in sequence, at one point
    -- `place_candidates`'s overlap check never flags two zero-width
    point-vs-point hunks (by construction), and the writer handles it."""
    body = "".join(
        f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in ["First clause.", "Second clause."]
    )
    local_docx = read_docx(_build_docx(body))
    alignment = align_document(local_docx.text, local_docx)
    first_end = len("First clause.")
    cand1 = RedlineCandidate(
        redline_id=uuid.uuid4(),
        label="A",
        status="accepted",
        is_insertion=True,
        proposed_text="Clause A inserted.",
        anchor_kind="adjacent_family",
        anchor_char_start=0,
        anchor_char_end=first_end,
    )
    cand2 = RedlineCandidate(
        redline_id=uuid.uuid4(),
        label="B",
        status="accepted",
        is_insertion=True,
        proposed_text="Clause B inserted.",
        anchor_kind="adjacent_family",
        anchor_char_start=0,
        anchor_char_end=first_end,
    )
    placement = place_candidates(local_docx, alignment, [cand1, cand2])
    assert placement.appendix == []
    assert len(placement.edits) == 2

    result = write_docx(local_docx, placement.edits, placement.appendix)
    verify_round_trip(local_docx, placement.edits, placement.appendix, result)  # must not raise


def test_insertion_immediately_after_an_edited_last_word_places_without_raising():
    """The edit's own hunk ends exactly where the insertion's zero-width
    point lands (`_half_open_overlap` correctly does NOT flag point-vs-
    range touching at the boundary) -- confirmed safe against the real
    writer, not just the overlap check's own math."""
    body = "".join(
        f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>"
        for p in ["The Term shall be 12 months.", "Second clause."]
    )
    local_docx = read_docx(_build_docx(body))
    alignment = align_document(local_docx.text, local_docx)
    clause_text = "The Term shall be 12 months."
    first_end = len(clause_text)
    # No trailing period in the replacement -- the last diff op's old_end
    # lands exactly at `first_end`, the same point the insertion anchors.
    replacement = "The Term shall be 12 years"

    edit_cand = RedlineCandidate(
        redline_id=uuid.uuid4(),
        label="Term",
        status="accepted",
        is_insertion=False,
        proposed_text=replacement,
        clause_char_start=0,
        clause_char_end=first_end,
        clause_text=clause_text,
        replacement_text=replacement,
        stored_tracked_changes=(),
    )
    insert_cand = RedlineCandidate(
        redline_id=uuid.uuid4(),
        label="New",
        status="accepted",
        is_insertion=True,
        proposed_text="Inserted clause.",
        anchor_kind="adjacent_family",
        anchor_char_start=0,
        anchor_char_end=first_end,
    )
    placement = place_candidates(local_docx, alignment, [edit_cand, insert_cand])
    assert placement.appendix == []
    assert len(placement.edits) == 2

    result = write_docx(local_docx, placement.edits, placement.appendix)
    verify_round_trip(local_docx, placement.edits, placement.appendix, result)  # must not raise

    result = write_docx(local_docx, placement.edits, placement.appendix)
    verify_round_trip(local_docx, placement.edits, placement.appendix, result)  # must not raise
