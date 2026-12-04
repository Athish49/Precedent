"""Record-once, replay-many harness for Layer 2 model-dependent S2 test
cases (task 6.2; ``contract_analysis_implementation.md``).

A recording is a JSON file under ``tests/fixtures/s2_replay/`` holding one
``RuleExtractionOut``-shaped Layer 2 extraction, keyed by ``(case_id,
prompt_version)``. A replay test loads a recording, runs it through the
real ``layer2_content._build_extracted_clause`` + ``evaluator.evaluate_finding``
path, and asserts the resulting zone/rung/red-line key -- without ever
calling a live model.

``PROMPT_VERSION`` stands in for Layer 2's prompt/schema version (there is
no such field on the real prompts yet). Bump it whenever a change to the
prompts or the extraction schema would make an existing recording's shape
or semantics unsafe to replay as-is; every recording then reads as stale
until explicitly re-recorded -- see ``record_recording``.
"""

from __future__ import annotations

import json
from pathlib import Path

from app.core.llm.schemas.analysis import RuleExtractionOut

PROMPT_VERSION = "v1"

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "s2_replay"


class StaleRecordingError(RuntimeError):
    """A recording's ``prompt_version`` no longer matches ``PROMPT_VERSION``.

    Replaying it anyway would silently hide a real behavior change --- the
    fixture must be re-recorded (``record_recording``) before it can be
    trusted again.
    """


def load_recording(case_id: str) -> RuleExtractionOut:
    """Load the recorded ``RuleExtractionOut`` for *case_id*.

    Raises ``FileNotFoundError`` if no recording exists, or
    ``StaleRecordingError`` if it was captured under a different
    ``PROMPT_VERSION`` than the one currently in effect.
    """
    path = FIXTURES_DIR / f"{case_id}.json"
    if not path.exists():
        raise FileNotFoundError(f"No recording for case_id={case_id!r} at {path}")
    data = json.loads(path.read_text())
    recorded_version = data.get("prompt_version")
    if recorded_version != PROMPT_VERSION:
        raise StaleRecordingError(
            f"Recording {case_id!r} was captured under prompt_version="
            f"{recorded_version!r}, but the current PROMPT_VERSION is "
            f"{PROMPT_VERSION!r}. Re-record it with record_recording() "
            "before replaying."
        )
    return RuleExtractionOut.model_validate(data["extraction"])


def record_recording(case_id: str, extraction: RuleExtractionOut, *, source: str) -> None:
    """Write (or overwrite) the recording for *case_id*.

    MANUAL-ONLY. This must never be called from a test, a fixture, or any
    CI path -- no test in this suite calls it, and none should. It exists
    for a human (or an agent under direct, explicit instruction) to
    refresh a fixture after validating real model output out-of-band. If
    this were ever called automatically, a replay test could never fail
    on a stale recording -- it would just silently re-record over it.

    *source* documents where the extraction came from (e.g. "hand-authored
    for task 6.2" or "captured from a live run on 2026-12-01") so a reader
    of the fixture file knows whether it reflects genuine model output.
    """
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    path = FIXTURES_DIR / f"{case_id}.json"
    payload = {
        "case_id": case_id,
        "prompt_version": PROMPT_VERSION,
        "source": source,
        "extraction": extraction.model_dump(mode="json"),
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
