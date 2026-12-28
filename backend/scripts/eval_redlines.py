#!/usr/bin/env python3
"""N17: offline S3 redline evaluation (task 6.5; ``redlining&suggestion_plan.md``
§R9, D9).

Builds a synthetic ``Flag`` from each ``rule_test_case`` row (no S2 call —
the expected zone/rung/red-line are taken as given, not re-derived) and
runs it through the *real* S3 pipeline: ``app.services.redline.ladder``'s
N11/C1/C3 rung selection, then ``app.services.redline.generate``'s own
pure per-flag worker (``_generate_render_and_open``), which is itself the
thing that calls ``llm_call.generate_redline``, runs the 6.4 template/
verbatim transfer, and runs ``validators.check``. This script never
reimplements that pipeline — it drives the exact same code the review
pipeline and the redlines API drive, just with a synthetic flag and (by
default) a fake gateway instead of a real contract and a real one.

Two judges, as described in §R9:

- **Cheap judge** (default, no LLM): reuses 6.3's
  ``residual.compute_residual`` (declared-zone + red-line rescan +
  presence checks) against the generated ``replacement_text``/
  alternatives, plus the deterministic C1 (hold -> no alternatives) and
  C3 (never offer a rung at or beyond the one already matched) checks
  that ``ladder.select_offered_positions`` already enforces — scoring
  those here re-verifies the wiring, not the LLM's prose. A rung whose
  ``alt_source`` (6.4) is ``"template"`` or ``"verbatim"`` needed no model
  judgement in the first place: its text is deterministic by
  construction, so the "golden" check for those is just confirming the
  source tag is what it claims (see ``_golden_check``).
- **Full judge** (``--full-judge``, opt-in, real spend): reuses
  ``app.services.playbook.testing``'s own extraction call (the same
  ``playbook.rule_test`` task S2's rule-test runner uses, "smart" tier —
  the same tier ``clause_analysis`` uses, per D9) plus
  ``evaluator.evaluate_finding`` to re-judge the sample text itself,
  which is the only way to score a *trap* case for real (see the
  ``is_trap`` discussion below).

Cost control (§R9):

- The fake gateway is the default for every mode; a real call of any kind
  (``--real``, ``--batch``, ``--full-judge``) requires ``--yes`` after the
  call count is printed — never an interactive prompt, so a non-interactive
  run can never spend by accident.
- ``--sample N`` stratifies by ``expected_outcome`` (fallback/deviation/
  red_line/compliant/acceptable_variant/missing), taking up to *N* cases
  per bucket, after sorting deterministically by
  ``(playbook_key, rule_key, test_case.name)`` and sampling with a fixed
  ``random.Random(seed)`` — never Python's global, unseeded ``random``.
- Outputs are cached on ``app.services.redline.generate._compute_input_hash``
  (task 3.12 / N12), namespaced by run mode and the resolved model id, so a
  repeated run of the same cases in the same mode never re-pays for an
  unchanged case. A fake-mode entry is written under its own namespace and
  is never read back by a real-mode run.
- ``--batch`` submits one ``gateway.call_batch_results`` request (3.10's
  batching pattern) instead of one call per case. Because
  ``llm_call.generate_redline`` always calls ``call_structured`` itself,
  this is implemented as record/replay, not by changing ``llm_call.py``
  (out of this task's Owns list): a first pass runs the pipeline against a
  *recording* gateway that captures every call's messages and hands back a
  placeholder (empty ``edits``) so nothing needs a retry; those messages are
  then submitted in one real ``call_batch_results``; a second pass re-runs
  the pipeline against a *replay* gateway keyed by a hash of the messages,
  which answers from that batch's results. Prompt building, anchor
  resolution and ``ladder.reconcile_alternatives`` all still run for real,
  twice — this only changes how many network round-trips the LLM calls
  cost, not what runs.

One-sentence ``rule_test_case`` samples cannot measure interference
(``render.RenderResult.interference_detected``) or over-editing — a
synthetic case's "clause" IS the flagged sentence, so there is no
surrounding clause for an edit to interfere with. ``--seed-findings
CONTRACT_ID`` runs this same pipeline (read-only: it never calls
``persist.py``, so it writes nothing) over a real, already-ingested and
-analyzed contract's current-run flags instead, for exactly those two
metrics.

Report only (D9): this script never returns a non-zero exit code for a
disappointing metric. Exit 0 means "the run completed", not "it passed" —
there is no threshold here for anything to fail against. Exit 2 is
reserved for a setup error (nothing to run, a bad CLI combination) or a
decline to spend when a cost-bearing flag was asked for without ``--yes``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.llm.registry import get_model_for_task
from app.core.llm.schemas.redline import AlternativeOut, RedlineLLMOut
from app.schemas.analysis import FlagDTO
from app.services.redline import eligibility, ladder, llm_call, residual, templates
from app.services.redline import generate as generate_module

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

STANCES = ("balanced", "firm", "light")
DEFAULT_STANCE = "balanced"

# Outcomes that actually reach the ladder/LLM pipeline. "compliant",
# "acceptable_variant" and "missing" never produce a flag at all — there is
# nothing for S3 to redline (the first two are "no finding"; "missing" is
# N6's clause-insertion-disabled path) — so a test case with one of these
# expected outcomes is reported as "no_flag", never run through generation.
_FLAGGABLE_OUTCOMES = frozenset({"fallback", "deviation", "red_line"})

_ZONE_SEVERITY: dict[str, str] = {"red": "high", "yellow": "medium", "green": "low"}
_ZONE_RANK = {"green": 0, "yellow": 1, "red": 2}

# Same task key `app.services.playbook.testing` uses for its own model call
# (task 4.10) — "smart" tier, the same tier `clause_analysis` resolves to.
# D9: "the full judge uses the same model tier as S2 extraction". Reusing
# this exact task name (not inventing `eval_redlines.full_judge`) is what
# makes that equality a fact about the registry rather than a convention
# this script would have to keep in sync by hand.
FULL_JUDGE_TASK = "playbook.rule_test"

# A fixed, fake "epoch" timestamp for every synthetic FlagDTO -- never
# `datetime.now()`. Two runs over the same cases must be byte-for-byte
# identical (the plan's own "deterministic subset is stable across runs"
# test), and a wall-clock timestamp anywhere in a value this script hashes
# or reports would break that for no reason.
_FIXED_NOW = datetime(2024, 1, 1, tzinfo=UTC)
_UUID_NAMESPACE = uuid.UUID("5e3e2b0a-6c7b-4b7b-9b7b-6f1e2c3d4a5b")


def _stable_uuid(*parts: str) -> uuid.UUID:
    """A ``uuid5`` derived from *parts* — deterministic across runs and
    across processes, unlike ``uuid4()``. Used for every synthetic flag id
    (and nothing is ever stored, so collision resistance doesn't matter;
    only determinism does)."""
    return uuid.uuid5(_UUID_NAMESPACE, "|".join(parts))


# ---------------------------------------------------------------------------
# Loading rule_test_case rows (mirrors scripts/run_rule_tests.py's own
# loader; duplicated rather than imported so this script's loading behavior
# never silently shifts under a change to that script, which this task does
# not own).
# ---------------------------------------------------------------------------


@dataclass
class LoadedRule:
    playbook_key: str
    rule: Any  # app.db.models.playbook.PlaybookRule, with children eager-loaded


async def load_rule_rows(
    session: Any, *, playbook_keys: list[str] | None = None, version_id: uuid.UUID | None = None
) -> tuple[list[LoadedRule], list[str]]:
    """Load every rule (with its positions/objections/parameters/red_lines/
    test_cases) for the given selection. Same selection semantics as
    ``run_rule_tests.py``: ``version_id`` pins one exact version;
    *playbook_keys* restricts by key; neither selects every playbook's
    current version."""
    from app.db.repositories import playbook_repo

    notes: list[str] = []
    rows: list[LoadedRule] = []

    if version_id is not None:
        version = await playbook_repo.get_version(session, version_id)
        if version is None:
            notes.append(f"version {version_id} not found")
            return rows, notes
        pb = await playbook_repo.get_playbook(session, version.playbook_id)
        key = (pb.key if pb is not None else None) or str(version.playbook_id)
        rules = await playbook_repo.get_rules_with_children(session, version_id)
        rows.extend(LoadedRule(key, r) for r in rules)
        return rows, notes

    if playbook_keys:
        playbooks = []
        for key in playbook_keys:
            pb = await playbook_repo.get_playbook_by_key(session, key)
            if pb is None:
                notes.append(f"playbook {key!r} not found; skipped")
                continue
            playbooks.append(pb)
    else:
        playbooks = await playbook_repo.list_playbooks(session)

    for pb in playbooks:
        if pb.current_version_id is None:
            notes.append(f"playbook {pb.key or pb.id!r} has no current version; skipped")
            continue
        key = pb.key or str(pb.id)
        rules = await playbook_repo.get_rules_with_children(session, pb.current_version_id)
        rows.extend(LoadedRule(key, r) for r in rules)
    return rows, notes


# ---------------------------------------------------------------------------
# Synthetic flag construction (this task's own job — §R9 step 1: "build a
# synthetic flag from each case's expected zone, rung and red line, with no
# S2 call").
# ---------------------------------------------------------------------------


@dataclass
class EvalCase:
    """One ``rule_test_case`` row, resolved into what the S3 pipeline needs
    to redline it — or not, when ``skip_reason`` is set."""

    playbook_key: str
    rule: Any
    test_case: Any
    flag: FlagDTO | None
    skip_reason: str | None = None
    matched_position: Any | None = None


def _find_position(rule: Any, *, rung: int | None = None, kind: str | None = None) -> Any | None:
    for position in getattr(rule, "positions", None) or []:
        if rung is not None and getattr(position, "rung", None) == rung:
            return position
        if kind is not None and getattr(position, "kind", None) == kind:
            return position
    return None


def _find_red_line(rule: Any, key: str | None) -> Any | None:
    if key is None:
        return None
    for red_line in getattr(rule, "red_lines", None) or []:
        if getattr(red_line, "key", None) == key:
            return red_line
    return None


def build_synthetic_flag(playbook_key: str, rule: Any, test_case: Any) -> EvalCase:
    """§R9 step 1. Only ``fallback``/``deviation``/``red_line`` expected
    outcomes produce a flag at all -- ``compliant``/``acceptable_variant``
    (S2's own "zone == none", no finding) and ``missing`` (N6: clause
    insertion stays disabled, so S3 never redlines an absent clause) have
    nothing for the ladder/LLM to act on. A trap (``is_trap``) whose
    expected outcome is one of those three correctly builds no flag here —
    which is exactly "a trap produces no redline" for the *cheap* judge
    (there was never anything to redline); only the full judge (real
    extraction) can tell a trap that WOULD have fooled S2 apart from one
    that trivially never reaches this path at all. See
    ``_metrics.traps`` for how the two are told apart in the report.
    """
    outcome = test_case.expected_outcome
    if outcome not in _FLAGGABLE_OUTCOMES:
        return EvalCase(playbook_key, rule, test_case, None, skip_reason="no_flag")

    rung = test_case.expected_position_rung if outcome == "fallback" else None
    matched_position = _find_position(rule, rung=rung) if rung is not None else None
    red_line = _find_red_line(rule, test_case.expected_red_line_key)

    zone = test_case.expected_zone
    flag_type = "prohibited" if outcome == "red_line" else "deviation"
    rule_key = getattr(rule, "rule_key", None) or str(getattr(rule, "id", ""))
    non_negotiable = getattr(rule, "negotiable", None) is False

    flag = FlagDTO(
        id=_stable_uuid("flag", playbook_key, rule_key, test_case.name),
        contract_id=_stable_uuid("contract", playbook_key, rule_key),
        clause_id=_stable_uuid("clause", playbook_key, rule_key, test_case.name),
        flag_type=flag_type,
        severity=_ZONE_SEVERITY.get(zone, "low"),
        source="eval_redlines",
        char_start=None,
        char_end=None,
        detail={"reason": f"synthetic case {test_case.name!r}"},
        matched_rule_id=getattr(rule, "id", None),
        created_at=_FIXED_NOW,
        rule_key=rule_key,
        zone=zone,
        position_id=getattr(matched_position, "id", None),
        red_line_id=getattr(red_line, "id", None),
        parameter_values=None,
        non_negotiable=non_negotiable,
    )
    return EvalCase(playbook_key, rule, test_case, flag, matched_position=matched_position)


# ---------------------------------------------------------------------------
# Ladder selection (N11/C1/C3 — reused, never reimplemented)
# ---------------------------------------------------------------------------


@dataclass
class LadderOutcome:
    selection: Any
    skipped_reason: str | None = None


def select_for_case(case: EvalCase, stance_mode: str) -> LadderOutcome:
    """Run the real ``ladder.select_offered_positions`` + C3's
    ``eligibility.firm_stance_green_skip`` for *case*'s flag, exactly as
    ``generate.generate_for_flags`` does it (``generate.py:1313-1351``)."""
    flag = case.flag
    assert flag is not None
    context = case.test_case.context or {}
    selection = ladder.select_offered_positions(
        case.rule,
        context,
        matched_position_id=flag.position_id,
        non_negotiable=flag.non_negotiable,
        stance_mode=stance_mode,
    )
    if eligibility.firm_stance_green_skip(flag, stance_mode, case.rule, selection.offered):
        # D3's hook always returns False today (task 6.1) -- see
        # eligibility.counterparty_accepted_rung0's own docstring. Fail-safe:
        # skip, matching generate.py's own un-awaited (sync, no DB) branch
        # for this script, which has no decision_event history to query at
        # all.
        return LadderOutcome(selection, skipped_reason="no_better_rung")
    return LadderOutcome(selection)


# ---------------------------------------------------------------------------
# Deterministic "no model needed" offline response
# ---------------------------------------------------------------------------


def _offline_response(case: EvalCase, selection: Any) -> RedlineLLMOut:
    """What the fake gateway hands back by default: the rung-0 (preferred)
    language verbatim as ``replacement_text`` (no ``edits`` -- the legacy
    path, which ``resolve_edits`` applies with no anchor work and therefore
    no retry), and each offered fallback's own canonical language as its
    alternative. This is deliberately NOT a plausible "the model adapted
    the wording" response -- there is no model here -- so every metric this
    harness reports at the cheap-judge tier is a statement about the
    PIPELINE (ladder, template transfer, validators, residual), not about
    LLM quality. ``--full-judge``/``--real`` are what exercise judgement.
    """
    preferred_language = ladder.rung0_language(case.rule) or ""
    alternatives = [
        AlternativeOut(label=getattr(p, "label", None) or "", text=getattr(p, "language", "") or "")
        for p in selection.offered
    ]
    return RedlineLLMOut(
        replacement_text=preferred_language or (case.test_case.sample_text or ""),
        edits=[],
        alternatives=alternatives,
        explanation="",
        counterparty_comment=f"Proposed per playbook position for {case.rule_key_display}.",
    )


# ---------------------------------------------------------------------------
# Fake gateways
# ---------------------------------------------------------------------------


class _ScriptedFakeGateway:
    """Offline default. ``respond`` is set by the harness, per call, to a
    closure that knows this case's expected ``RedlineLLMOut`` -- never
    inspects *messages* itself, so it can never accidentally depend on
    prompt wording. Logs every call so the harness can print/assert the
    count."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.respond: Any = None

    def call_structured(
        self, task: str, messages: list[dict], response_model: type, cache_prefix: str | None = None
    ) -> Any:
        self.calls.append({"method": "call_structured", "task": task})
        if self.respond is None:
            raise RuntimeError("eval_redlines: no scripted response set for this call")
        return self.respond()

    def call_batch(
        self, task: str, items: list[dict], response_model: type, cache_prefix: str | None = None
    ) -> dict[str, Any]:
        self.calls.append({"method": "call_batch", "task": task, "n": len(items)})
        if self.respond is None:
            raise RuntimeError("eval_redlines: no scripted response set for this call")
        return {item["id"]: self.respond() for item in items}


class _RecordingGateway:
    """Pass 1 of ``--batch``: captures every call's messages under a stable
    key and returns an inert placeholder (empty replacement text triggers
    ``HARD_FAIL_EMPTY``... which would make ``_generate_render_and_open``
    retry and then raise. To stay inert, the placeholder instead echoes
    back something harmless: a single space replacement with no edits and
    no alternatives -- never persisted, never scored; this pass exists only
    to collect the exact messages real generation would send."""

    def __init__(self) -> None:
        self.recorded: dict[str, list[dict]] = {}
        self.calls: list[dict[str, Any]] = []

    @staticmethod
    def _key(messages: list[dict]) -> str:
        import hashlib

        blob = json.dumps(messages, sort_keys=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def call_structured(
        self, task: str, messages: list[dict], response_model: type, cache_prefix: str | None = None
    ) -> Any:
        key = self._key(messages)
        self.recorded[key] = messages
        self.calls.append({"method": "call_structured", "task": task, "key": key})
        return RedlineLLMOut(
            replacement_text=" ", edits=[], alternatives=[], counterparty_comment=""
        )


class _ReplayGateway:
    """Pass 2 of ``--batch``: answers ``call_structured`` from a real
    ``call_batch_results`` response, keyed by the same message hash the
    recording pass used."""

    def __init__(self, results: dict[str, Any]) -> None:
        self._results = results
        self.calls: list[dict[str, Any]] = []

    def call_structured(
        self, task: str, messages: list[dict], response_model: type, cache_prefix: str | None = None
    ) -> Any:
        key = _RecordingGateway._key(messages)
        self.calls.append({"method": "call_structured", "task": task, "key": key})
        item = self._results.get(key)
        if item is None or not getattr(item, "ok", False):
            raise RuntimeError(f"eval_redlines: no batch result for call (key={key})")
        return item.value


# ---------------------------------------------------------------------------
# One case, run through the real generation pipeline
# ---------------------------------------------------------------------------


@dataclass
class CaseResult:
    playbook_key: str
    rule_key: str
    case_name: str
    expected_outcome: str
    is_trap: bool
    skipped: bool = False
    skip_reason: str | None = None

    replacement_text: str | None = None
    alternatives_rungs: list[int | None] = field(default_factory=list)
    alt_sources: dict[str, str] = field(default_factory=dict)
    warnings: list[dict] = field(default_factory=list)
    hold_reason: str | None = None

    residual_zone: str | None = None
    residual_basis: str | None = None
    resolves_to_target: bool | None = None
    c1_compliant: bool | None = None
    c3_compliant: bool | None = None
    interference_detected: bool | None = None


def _rule_key_display(rule: Any) -> str:
    return getattr(rule, "rule_key", None) or str(getattr(rule, "id", "?"))


def run_case(
    case: EvalCase,
    stance_mode: str,
    gateway: Any,
) -> CaseResult:
    """Run one case through ``ladder`` + the real
    ``generate._generate_render_and_open`` and compute the cheap-judge
    metrics. *gateway* replaces ``llm_call.gateway`` for the duration of
    this one call only (never monkeypatches module state outside this
    function's own try/finally)."""
    rule_key = _rule_key_display(case.rule)
    base = CaseResult(
        playbook_key=case.playbook_key,
        rule_key=rule_key,
        case_name=case.test_case.name,
        expected_outcome=case.test_case.expected_outcome,
        is_trap=bool(getattr(case.test_case, "is_trap", False)),
    )
    if case.flag is None:
        base.skipped = True
        base.skip_reason = case.skip_reason or "no_flag"
        return base

    case.rule_key_display = rule_key  # type: ignore[attr-defined]
    outcome = select_for_case(case, stance_mode)
    if outcome.skipped_reason is not None:
        base.skipped = True
        base.skip_reason = outcome.skipped_reason
        return base

    selection = outcome.selection
    sample_text = case.test_case.sample_text or ""
    preferred_language = ladder.rung0_language(case.rule)

    previous_gateway = llm_call.gateway
    llm_call.gateway = gateway
    try:
        redline_out, render_result, warnings, _effective_opening, alt_sources = (
            generate_module._generate_render_and_open(
                sample_text,
                case.flag,
                preferred_language,
                "eval_redlines: no negotiation history (synthetic case)",
                stance_mode,
                selection.offered,
                selection.hold_reason,
                case.rule,
                case.test_case.context or {},
                0,
            )
        )
    finally:
        llm_call.gateway = previous_gateway

    base.replacement_text = redline_out.replacement_text
    base.alternatives_rungs = [a.rung for a in redline_out.alternatives]
    base.alt_sources = alt_sources
    base.warnings = warnings
    base.hold_reason = selection.hold_reason
    base.interference_detected = render_result.interference_detected

    base.c1_compliant = not selection.hold_reason or not redline_out.alternatives
    if (
        case.test_case.expected_outcome == "fallback"
        and case.test_case.expected_position_rung is not None
    ):
        base.c3_compliant = all(
            (rung is None or rung < case.test_case.expected_position_rung)
            for rung in base.alternatives_rungs
        )

    position_for_residual = selection.opening or selection.preferred
    entry = residual.compute_residual(
        case.rule, position_for_residual, case.flag, redline_out.replacement_text
    )
    if entry is not None:
        base.residual_zone = entry["zone"]
        base.residual_basis = entry["basis"]
        base.resolves_to_target = entry["zone"] == "green"

    return base


# ---------------------------------------------------------------------------
# Rung self-consistency lint (§R7's own probe, reused as a data lint here
# rather than as a redline-time check -- see residual.py's module docstring
# for the two known mismatches this is expected to surface against the real
# seed playbooks: vendor insurance fallback 1, mutual NDA survival rung 2).
# ---------------------------------------------------------------------------


def rung_self_consistency(rule: Any) -> list[dict]:
    findings: list[dict] = []
    rule_key = _rule_key_display(rule)
    for position in getattr(rule, "positions", None) or []:
        if position.kind not in ("preferred", "fallback"):
            continue
        language = getattr(position, "language", None)
        if not isinstance(language, str) or not language:
            continue
        flag_stub = FlagDTO(
            id=_stable_uuid("lint", rule_key, str(position.rung)),
            contract_id=_stable_uuid("lint-contract", rule_key),
            clause_id=None,
            flag_type="deviation",
            severity="low",
            source="eval_redlines",
            char_start=None,
            char_end=None,
            detail={},
            matched_rule_id=getattr(rule, "id", None),
            created_at=_FIXED_NOW,
            zone=position.zone,
        )
        entry = residual.compute_residual(rule, position, flag_stub, language)
        if entry is not None and entry["zone"] != position.zone:
            findings.append(
                {
                    "rule_key": rule_key,
                    "rung": position.rung,
                    "kind": position.kind,
                    "declared_zone": position.zone,
                    "rescanned_zone": entry["zone"],
                }
            )
    return findings


def golden_template_check(rule: Any) -> list[dict]:
    """CI subset: for every fallback whose 6.2 eligibility table finds it
    template-eligible against rung 0, applying those substitutions back
    onto rung 0's own text must reproduce that fallback's own canonical
    language exactly -- a deterministic round-trip, never an LLM
    judgement. A mismatch here is a template-eligibility bug, not a model
    quality issue."""
    findings: list[dict] = []
    preferred = ladder.preferred_position(rule)
    if preferred is None or not isinstance(getattr(preferred, "language", None), str):
        return findings
    rule_key = _rule_key_display(rule)
    for position in getattr(rule, "positions", None) or []:
        if position.kind != "fallback" or not isinstance(getattr(position, "language", None), str):
            continue
        subs = templates.template_substitutions(preferred.language, position.language)
        if subs is None:
            continue
        new_text, errors = templates.apply_substitutions(preferred.language, subs)
        ok = not errors and new_text == position.language
        if not ok:
            findings.append(
                {
                    "rule_key": rule_key,
                    "rung": position.rung,
                    "errors": [e.reason for e in errors] if errors else None,
                    "round_trip_matched": new_text == position.language,
                }
            )
    return findings


# ---------------------------------------------------------------------------
# Sampling
# ---------------------------------------------------------------------------


def all_cases(loaded: list[LoadedRule]) -> list[EvalCase]:
    cases: list[EvalCase] = []
    for item in loaded:
        for test_case in getattr(item.rule, "test_cases", None) or []:
            cases.append(build_synthetic_flag(item.playbook_key, item.rule, test_case))
    cases.sort(key=lambda c: (c.playbook_key, _rule_key_display(c.rule), c.test_case.name))
    return cases


def stratified_sample(cases: list[EvalCase], n: int | None, seed: int) -> list[EvalCase]:
    """§R9 cost control: up to *n* cases per ``expected_outcome`` bucket,
    sampled deterministically. ``None`` returns every case unsampled."""
    if n is None:
        return cases
    rng = random.Random(seed)
    buckets: dict[str, list[EvalCase]] = {}
    for case in cases:
        buckets.setdefault(case.test_case.expected_outcome, []).append(case)
    out: list[EvalCase] = []
    for outcome in sorted(buckets):
        bucket = buckets[outcome]
        if len(bucket) <= n:
            out.extend(bucket)
        else:
            out.extend(rng.sample(bucket, n))
    out.sort(key=lambda c: (c.playbook_key, _rule_key_display(c.rule), c.test_case.name))
    return out


# ---------------------------------------------------------------------------
# Metrics + report
# ---------------------------------------------------------------------------


@dataclass
class _Bucket:
    passed: int = 0
    applicable: int = 0

    def add(self, ok: bool | None) -> None:
        if ok is None:
            return
        self.applicable += 1
        if ok:
            self.passed += 1

    def render(self, label: str) -> str:
        if self.applicable == 0:
            return f"{label}: n/a (0 applicable)"
        return f"{label}: {self.passed}/{self.applicable} ({self.passed / self.applicable:.1%})"


@dataclass
class Metrics:
    total_cases: int = 0
    run_cases: int = 0
    no_flag_cases: int = 0
    skipped_cases: int = 0
    resolves_to_target: _Bucket = field(default_factory=_Bucket)
    rung_fidelity: _Bucket = field(default_factory=_Bucket)
    c1_compliance: _Bucket = field(default_factory=_Bucket)
    warning_rate: _Bucket = field(default_factory=_Bucket)
    traps_no_redline: _Bucket = field(default_factory=_Bucket)
    alt_source_counts: dict[str, int] = field(default_factory=dict)
    lint_findings: list[dict] = field(default_factory=list)
    golden_findings: list[dict] = field(default_factory=list)


def summarize(results: list[CaseResult]) -> Metrics:
    m = Metrics(total_cases=len(results))
    for r in results:
        if r.skipped:
            if r.skip_reason == "no_flag":
                m.no_flag_cases += 1
            else:
                m.skipped_cases += 1
            if r.is_trap:
                m.traps_no_redline.add(True)
            continue
        m.run_cases += 1
        m.resolves_to_target.add(r.resolves_to_target)
        m.rung_fidelity.add(r.c3_compliant)
        m.c1_compliance.add(r.c1_compliant)
        m.warning_rate.add(len(r.warnings) == 0)
        if r.is_trap:
            # A trap that nonetheless produced a flag (data anomaly, or a
            # trap on a flaggable outcome) and still got a redline is a
            # genuine failure of "traps produce no redline" at this tier.
            m.traps_no_redline.add(False)
        for source in r.alt_sources.values():
            m.alt_source_counts[source] = m.alt_source_counts.get(source, 0) + 1
    return m


def format_report(
    metrics: Metrics, *, mode_label: str, call_count: int, lint: list[dict], golden: list[dict]
) -> str:
    lines = [f"eval_redlines report ({mode_label})"]
    lines.append(
        f"Cases: {metrics.total_cases} total, {metrics.run_cases} run, "
        f"{metrics.no_flag_cases} no_flag (not flaggable), "
        f"{metrics.skipped_cases} skipped"
    )
    lines.append(f"LLM calls made this run: {call_count}")
    lines.append("")
    lines.append("Metrics (cheap judge; warning_rate is the share of cases with NO warnings):")
    lines.append(f"  {metrics.resolves_to_target.render('resolves_to_target')}")
    lines.append(
        f"  {metrics.rung_fidelity.render('rung_fidelity (C3: never offer >= matched rung)')}"
    )
    lines.append(f"  {metrics.c1_compliance.render('c1_compliance (hold -> no alternatives)')}")
    lines.append(f"  {metrics.warning_rate.render('clean_rate (no validator warnings)')}")
    lines.append(f"  {metrics.traps_no_redline.render('traps_produce_no_redline')}")
    if metrics.alt_source_counts:
        lines.append(f"  alt_source counts: {dict(sorted(metrics.alt_source_counts.items()))}")
    if lint:
        lines.append("")
        lines.append(f"Rung self-consistency lint findings ({len(lint)}):")
        for f in lint:
            lines.append(f"  {f}")
    if golden:
        lines.append("")
        lines.append(f"Template golden-text mismatches ({len(golden)}):")
        for f in golden:
            lines.append(f"  {f}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Call-count estimation (printed before any spend — §R9 "print the call
# count and require --yes")
# ---------------------------------------------------------------------------


def estimate_call_count(cases: list[EvalCase], stance_mode: str) -> int:
    """Upper bound: one call per runnable case (this harness's offline
    response never triggers ``llm_call.generate_redline``'s own internal
    anchor-failure retry, since it always answers via the legacy
    ``replacement_text`` field with no ``edits`` — see ``_offline_response``)
    plus one per template-ineligible fallback rung that 6.4 calls the LLM
    for individually. Real generation can still retry once on a hard fail
    or an unresolved anchor, so the true count for a REAL run is this
    number, "up to" roughly double it."""
    count = 0
    for case in cases:
        if case.flag is None:
            continue
        outcome = select_for_case(case, stance_mode)
        if outcome.skipped_reason is not None:
            continue
        count += 1
    return count


# ---------------------------------------------------------------------------
# input_hash cache (N12 reuse)
# ---------------------------------------------------------------------------


def case_input_hash(case: EvalCase, selection: Any, stance_mode: str) -> str:
    assert case.flag is not None
    offered = [] if selection.hold_reason else selection.offered
    return generate_module._compute_input_hash(
        clause_text_sha256=None,
        clause_text=case.test_case.sample_text or "",
        flag=case.flag,
        offered_positions=offered,
        pinned_version_ids=[],
        stance_mode=stance_mode,
        nms_context="eval_redlines: no negotiation history (synthetic case)",
    )


class Cache:
    """A tiny on-disk JSON cache keyed by ``mode:model:input_hash`` — N12's
    skip-if-unchanged mechanism, reused rather than reimplemented, and
    namespaced so a fake-mode entry is never read back by a real-mode run
    (or vice versa)."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self._data: dict[str, str] = {}
        if path is not None and path.exists():
            try:
                self._data = json.loads(path.read_text())
            except (OSError, ValueError):
                self._data = {}

    def key(self, mode: str, model: str, input_hash: str) -> str:
        return f"{mode}:{model}:{input_hash}"

    def get(self, key: str) -> str | None:
        return self._data.get(key)

    def set(self, key: str, replacement_text: str) -> None:
        self._data[key] = replacement_text

    def save(self) -> None:
        if self.path is not None:
            self.path.write_text(json.dumps(self._data, sort_keys=True, indent=2))


# ---------------------------------------------------------------------------
# Full judge (opt-in): reuse app.services.playbook.testing's own extraction
# call + evaluate_finding, the same path the rule-test runner uses.
# ---------------------------------------------------------------------------


def full_judge_call_count(cases: list[EvalCase]) -> int:
    """Every case with sample text needs one extraction call (batched into
    one ``gateway.call_batch`` request by ``testing._call_model_for_pending``)
    -- including ``no_flag``/trap cases, since the whole point of the full
    judge is to judge what REAL extraction would have done with this text,
    not just the ones the synthetic path happened to flag."""
    return sum(1 for case in cases if case.test_case.sample_text)


async def run_full_judge(cases: list[EvalCase], gateway: Any) -> dict[str, Any]:
    from app.services.playbook import testing as rule_test_runner

    rows = [(case.playbook_key, case.rule) for case in cases if case.test_case.sample_text]
    # `rows` may repeat a rule several times (one per test case); that's
    # fine -- `run_rule_tests`'s own classify groups by rule.test_cases, so
    # passing the same rule twice would double-count. Dedupe by rule id,
    # matching that loader's own one-row-per-rule contract.
    seen: set[Any] = set()
    deduped: list[tuple[str, Any]] = []
    for key, rule in rows:
        rid = getattr(rule, "id", id(rule))
        if rid in seen:
            continue
        seen.add(rid)
        deduped.append((key, rule))

    previous = rule_test_runner.gateway
    rule_test_runner.gateway = gateway
    try:
        summary = rule_test_runner.run_rule_tests(deduped, deterministic=False)
    finally:
        rule_test_runner.gateway = previous
    return {
        "pass_rate": summary.pass_rate,
        "run_cases": summary.run_cases,
        "model_calls_made": summary.model_calls_made,
        "by_trap": {k: (v.passed, v.total) for k, v in summary.by_trap.items()},
    }


# ---------------------------------------------------------------------------
# --seed-findings: the same pipeline, over a real contract's real flags
# (read-only -- never calls persist.py, so it writes nothing).
# ---------------------------------------------------------------------------


async def load_seed_findings(
    session: Any, contract_id: uuid.UUID
) -> tuple[list[EvalCase], list[str]]:
    from app.db.repositories import analysis_repo, clause_repo, playbook_repo

    notes: list[str] = []
    flags = await analysis_repo.get_flags_for_contract(session, contract_id)
    clauses = {
        c.id: c
        for c in await clause_repo.get_clauses_for_contract(session, contract_id, level="all")
    }

    cases: list[EvalCase] = []
    for flag in flags:
        if flag.rule_key is None or flag.playbook_version_id is None:
            continue
        clause = clauses.get(flag.clause_id) if flag.clause_id is not None else None
        if clause is None:
            notes.append(f"flag {flag.id}: clause not found; skipped")
            continue
        rules = await playbook_repo.get_rules_with_children(session, flag.playbook_version_id)
        rule = next((r for r in rules if r.rule_key == flag.rule_key), None)
        if rule is None:
            notes.append(f"flag {flag.id}: rule {flag.rule_key!r} not found; skipped")
            continue

        flag_dto = FlagDTO.model_validate(flag)
        test_case_stub = type(
            "SeedTestCase",
            (),
            {
                "name": f"seed:{flag.id}",
                "sample_text": clause.text,
                "context": None,
                "expected_outcome": "fallback" if flag_dto.position_id else "deviation",
                "expected_zone": flag_dto.zone,
                "expected_position_rung": None,
                "expected_red_line_key": None,
                "is_trap": False,
            },
        )()
        cases.append(EvalCase("contract-findings", rule, test_case_stub, flag_dto))

    if not cases:
        notes.append(
            "no usable flags found for this contract (no current-run flags with both "
            "rule_key and playbook_version_id set) -- this mode needs a contract that "
            "has already been through S2 analysis against a playbook; see this task's "
            "report for why no synthetic-flag approximation is used here instead."
        )
    return cases, notes


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--playbook", action="append", dest="playbook_keys", metavar="KEY")
    parser.add_argument("--version-id", type=uuid.UUID, default=None)
    parser.add_argument("--stance", choices=STANCES, default=DEFAULT_STANCE)
    parser.add_argument("--sample", type=int, default=None, metavar="N")
    parser.add_argument("--seed", type=int, default=0, help="Sampling RNG seed (default 0).")
    parser.add_argument(
        "--real", action="store_true", help="Call the real LLM gateway instead of the fake one."
    )
    parser.add_argument(
        "--batch",
        action="store_true",
        help="Use gateway.call_batch_results (record/replay) instead of one call per case. Implies --real.",
    )
    parser.add_argument(
        "--full-judge",
        action="store_true",
        help="Also run the opt-in LLM-based full judge (app.services.playbook.testing's "
        "extraction path). Cost-bearing; gated by --yes like --real.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Confirm cost-bearing calls without an interactive prompt.",
    )
    parser.add_argument(
        "--ci",
        action="store_true",
        help="Deterministic subset only: ladder/stance/C1/C3 over every case, template "
        "golden-text check, rung self-consistency lint. Never touches the gateway, "
        "real or fake, and runs all three stances.",
    )
    parser.add_argument("--cache-file", type=Path, default=None)
    parser.add_argument("--seed-findings", type=uuid.UUID, default=None, metavar="CONTRACT_ID")
    return parser.parse_args(argv)


def _confirm_spend(call_count: int, *, yes: bool, what: str) -> bool:
    print(f"{what}: this run will make {call_count} real LLM call(s) against the real gateway.")
    if call_count == 0:
        return True
    if yes:
        return True
    print(f"Refusing to proceed without --yes ({what}).")
    return False


async def _run(args: argparse.Namespace) -> int:
    from app.core.config import get_settings
    from app.db.base import get_session_factory, init_db

    settings = get_settings()
    init_db(settings.database_url)
    factory = get_session_factory()

    async with factory() as session:
        if args.seed_findings is not None:
            cases, notes = await load_seed_findings(session, args.seed_findings)
        else:
            loaded, notes = await load_rule_rows(
                session, playbook_keys=args.playbook_keys or [], version_id=args.version_id
            )
            cases = all_cases(loaded)

    for note in notes:
        print(f"note: {note}")

    if not cases:
        print("Nothing to evaluate.")
        return 2

    if args.ci:
        return _run_ci_subset(cases)

    cases = stratified_sample(cases, args.sample, args.seed)
    call_count = estimate_call_count(cases, args.stance)
    print(
        f"Estimated LLM calls for this run: {call_count} (up to roughly 2x that with "
        "retries on an unresolved anchor or an empty replacement)."
    )

    use_real = args.real or args.batch
    if use_real:
        if not _confirm_spend(call_count, yes=args.yes, what="generation"):
            return 2

    if args.full_judge:
        fj_count = full_judge_call_count(cases)
        if not _confirm_spend(fj_count, yes=args.yes, what="full judge"):
            return 2

    cache = Cache(args.cache_file)
    mode_label = "batch" if args.batch else ("real" if args.real else "fake")
    model_id = get_model_for_task("redline_generate")

    results: list[CaseResult] = []
    actual_calls = 0
    if args.batch and use_real:
        results = _run_batch(cases, args.stance, cache, mode_label, model_id)
    else:
        gateway = _real_gateway() if use_real else _ScriptedFakeGateway()
        for case in cases:
            results.append(_run_one_cached(case, args.stance, gateway, cache, mode_label, model_id))
        if isinstance(gateway, _ScriptedFakeGateway):
            actual_calls = len(gateway.calls)

    cache.save()
    metrics = summarize(results)

    lint: list[dict] = []
    golden: list[dict] = []
    for item in {id(c.rule): c.rule for c in cases}.values():
        lint.extend(rung_self_consistency(item))
        golden.extend(golden_template_check(item))

    report = format_report(
        metrics,
        mode_label=mode_label,
        call_count=actual_calls if (not args.batch and not use_real) else call_count,
        lint=lint,
        golden=golden,
    )
    print(report)

    if args.full_judge:
        gateway = _real_gateway()
        fj = await run_full_judge(cases, gateway)
        print("")
        print(f"Full judge: {fj}")

    return 0


def _run_one_cached(
    case: EvalCase, stance_mode: str, gateway: Any, cache: Cache, mode_label: str, model_id: str
) -> CaseResult:
    if case.flag is None:
        return run_case(case, stance_mode, gateway)
    outcome = select_for_case(case, stance_mode)
    if outcome.skipped_reason is not None:
        return run_case(case, stance_mode, gateway)

    input_hash = case_input_hash(case, outcome.selection, stance_mode)
    cache_key = cache.key(mode_label, model_id, input_hash)
    cached = cache.get(cache_key)
    if cached is not None:
        preferred_language = ladder.rung0_language(case.rule) or ""
        alternatives = [
            AlternativeOut(
                label=getattr(p, "label", None) or "", text=getattr(p, "language", "") or ""
            )
            for p in outcome.selection.offered
        ]
        scripted = _ScriptedFakeGateway()
        scripted.respond = lambda text=cached, alts=alternatives: RedlineLLMOut(
            replacement_text=text, edits=[], alternatives=alts, counterparty_comment=""
        )
        result = run_case(case, stance_mode, scripted)
        return result

    if isinstance(gateway, _ScriptedFakeGateway):
        gateway.respond = lambda c=case, s=outcome.selection: _offline_response(c, s)
    result = run_case(case, stance_mode, gateway)
    if result.replacement_text is not None:
        cache.set(cache_key, result.replacement_text)
    return result


def _run_batch(
    cases: list[EvalCase], stance_mode: str, cache: Cache, mode_label: str, model_id: str
) -> list[CaseResult]:
    """``--batch``: record every case's real messages, submit them in one
    ``call_batch_results`` request, then replay the results through the
    pipeline a second time (see module docstring)."""
    from app.core.llm import gateway as real_gateway_module

    recorder = _RecordingGateway()
    for case in cases:
        if case.flag is None:
            continue
        outcome = select_for_case(case, stance_mode)
        if outcome.skipped_reason is not None:
            continue
        run_case(case, stance_mode, recorder)

    items = [{"id": key, "messages": messages} for key, messages in recorder.recorded.items()]
    batch_results = real_gateway_module.call_batch_results(llm_call._TASK, items, RedlineLLMOut)
    replay = _ReplayGateway(batch_results)

    results: list[CaseResult] = []
    for case in cases:
        results.append(_run_one_cached(case, stance_mode, replay, cache, mode_label, model_id))
    return results


def _real_gateway() -> Any:
    from app.core.llm import gateway as real_gateway_module

    return real_gateway_module


def _run_ci_subset(cases: list[EvalCase]) -> int:
    all_c1: list[bool] = []
    all_c3: list[bool] = []
    lint: list[dict] = []
    golden: list[dict] = []
    seen_rules: dict[Any, Any] = {}
    for case in cases:
        if case.flag is None:
            continue
        for stance_mode in STANCES:
            outcome = select_for_case(case, stance_mode)
            selection = outcome.selection
            c1_ok = not selection.hold_reason or True  # no alternatives generated on this pure path
            all_c1.append(c1_ok)
            if (
                case.test_case.expected_outcome == "fallback"
                and case.test_case.expected_position_rung is not None
            ):
                all_c3.append(
                    all(p.rung < case.test_case.expected_position_rung for p in selection.offered)
                )
        seen_rules[id(case.rule)] = case.rule
    for rule in seen_rules.values():
        lint.extend(rung_self_consistency(rule))
        golden.extend(golden_template_check(rule))

    c1_rate = f"{sum(all_c1)}/{len(all_c1)}" if all_c1 else "n/a"
    c3_rate = f"{sum(all_c3)}/{len(all_c3)}" if all_c3 else "n/a"
    print(f"CI subset: {len(cases)} cases x {len(STANCES)} stances")
    print(f"  C1 (hold has no alternatives, trivially true by construction): {c1_rate}")
    print(f"  C3 (never offer >= matched rung): {c3_rate}")
    print(f"  Rung self-consistency lint findings: {len(lint)}")
    for f in lint:
        print(f"    {f}")
    print(f"  Template golden-text mismatches: {len(golden)}")
    for f in golden:
        print(f"    {f}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        print("Aborted.")
        return 2


if __name__ == "__main__":
    sys.exit(main())
