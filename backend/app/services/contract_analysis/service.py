"""S2 analysis orchestrator — wires Layers 1+2, scoring, and persistence (T-044)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError
from app.core.config import get_settings
from app.core.llm.registry import get_model_for_task
from app.db.models.analysis import AnalysisRun, Flag, RiskScore
from app.db.models.ingest_run import IngestRun
from app.db.repositories import (
    analysis_repo,
    clause_repo,
    contract_repo,
    field_repo,
    playbook_repo,
    taxonomy_repo,
)
from app.schemas.analysis import AnalysisResult, FlagDTO, RiskDTO, RuleAssessmentDTO
from app.schemas.playbook import ResolveResponse
from app.services.contract_analysis import dependencies as dependency_pass
from app.services.contract_analysis import field_binding
from app.services.contract_analysis.exceptions import (
    apply_exception_reuse,
    find_approved_exceptions,
    rungs_for_position_ids,
)
from app.services.contract_analysis.exceptions import (
    exceptions_fingerprint as _exceptions_fingerprint,
)
from app.services.contract_analysis.flag_dedup import dedup_key, merge_duplicates
from app.services.contract_analysis.layer1_structural import (
    group_rules_by_clause_type,
    rule_scope_red_line_hits,
    run_layer1,
    unanchored_families_from_warnings,
)
from app.services.contract_analysis.layer2_content import PROMPT_VERSION, run_layer2
from app.services.contract_analysis.models import effective_clause_families
from app.services.contract_analysis.party_role import (
    derive_party_role_detail,
    own_org_not_found_assumption,
    party_role_assumption,
)
from app.services.contract_analysis.rule_matcher import MATCHING_VERSION, match_clauses_to_rules
from app.services.contract_analysis.scoring import WEIGHTS_VERSION, score_flags
from app.services.playbook.routing import resolve

# Task 4.3: the model identifier recorded on analysis_run. Resolved once here
# (not per-call) since it's also a component of input_hash below.
_ANALYSIS_MODEL = get_model_for_task("clause_analysis")

_STRUCTURAL_CONDITION_TYPES = frozenset({"phrase", "regex"})

# Forward progress order for contract.status (task 1.12 / N1 / C2). "failed"
# is handled separately (always rejected, never a valid starting point for
# analyze()) rather than ranked here, since there is no forward status after
# it to compare against.
_STATUS_ORDER: dict[str, int] = {
    "processing": 0,
    "ready": 1,
    "analyzed": 2,
    "redlined": 3,
    "executed": 4,
}


def _descendant_families_by_top_clause(all_clauses: list[Any]) -> dict[uuid.UUID, frozenset[str]]:
    """Task 5.1: ``{level-1 clause.id: {family, ...}}`` -- every level>=2
    descendant's own ``clause_type``/``issue_keys``, walked up via
    ``parent_id`` to its level-1 ancestor (covers depth 3+, not just an
    immediate child) and unioned there.

    This is sound because a level-1 clause's own ``char_end`` is never
    truncated by its children -- confirmed against real segmenter output
    (``document_processing.sections.segment`` on the ``msa_styled_docx``
    fixture: a level-1 section's range fully contains both its ``(a)``/
    ``(b)`` children's ranges) -- so the parent's ``.text`` already
    contains every descendant's text verbatim, and matching a descendant's
    family against that same text is exactly as sound as matching a
    compound heading's secondary (``issue_keys``) family would be. See
    ``models.effective_clause_families``'s docstring for the full
    reasoning, including why this is currently a no-op on real ingest
    output (a level>=2 draft is always built with no title of its own, so
    it always inherits its parent's exact type).
    """
    by_id = {c.id: c for c in all_clauses}
    result: dict[uuid.UUID, set[str]] = {}
    for clause in all_clauses:
        if clause.level == 1:
            continue
        node = clause
        while node.level != 1 and getattr(node, "parent_id", None) is not None:
            parent = by_id.get(node.parent_id)
            if parent is None:
                break
            node = parent
        if node.level != 1:
            continue  # orphaned/broken parent_id chain -- skip defensively
        result.setdefault(node.id, set()).update(effective_clause_families(clause))
    return {k: frozenset(v) for k, v in result.items()}


async def _scope_red_lines(session: AsyncSession, resolved: ResolveResponse) -> list[Any]:
    """Every playbook-scope red line of each playbook that contributed a rule
    to *resolved*, plus every global-scope red line, deduplicated by id.

    Rule-scope red lines are not fetched here: they already travel on each
    ``ResolvedRule.red_lines``.
    """
    source_playbook_ids = {r.source_playbook_id for r in resolved.rules}
    fetched: list[Any] = []
    for playbook_id in source_playbook_ids:
        fetched.extend(await playbook_repo.list_red_lines_for_playbook(session, playbook_id))
    fetched.extend(await playbook_repo.list_global_red_lines(session))

    seen: set[Any] = set()
    red_lines: list[Any] = []
    for rl in fetched:
        if rl.scope not in ("playbook", "global") or rl.id in seen:
            continue
        seen.add(rl.id)
        red_lines.append(rl)
    return red_lines


def _split_scope_red_lines(
    red_lines: list[Any],
) -> tuple[list[Any], list[Any], list[Any]]:
    """Split playbook/global red lines by who evaluates them.

    Returns ``(playbook_structural, global_structural, semantic)``:

    - ``phrase``/``regex`` -> Layer 1 (``run_layer1``'s
      ``playbook_red_lines``/``global_red_lines``), text-matched against
      every clause in the contract.
    - ``semantic`` -> Layer 2's once-per-contract LLM check.
    - ``parameter`` -> neither. A parameter condition needs a value
      extracted for one specific rule, and a playbook/global red line is not
      tied to any rule. Global parameter red lines are rejected by the seed
      validator (``red_line.global_parameter``) and the seed has no
      playbook-scope red lines at all, so this drops nothing today.
    """
    playbook_structural: list[Any] = []
    global_structural: list[Any] = []
    semantic: list[Any] = []
    for rl in red_lines:
        if rl.condition_type == "semantic":
            semantic.append(rl)
        elif rl.condition_type in _STRUCTURAL_CONDITION_TYPES:
            (playbook_structural if rl.scope == "playbook" else global_structural).append(rl)
    return playbook_structural, global_structural, semantic


async def _latest_ingest_warnings(
    session: AsyncSession, contract_version_id: uuid.UUID | None
) -> list[str]:
    """Task 5.3: Document Processing's own ingest warnings for this
    version. No repo function covers ``ingest_run`` yet (``field_repo.py``
    and friends don't touch it) — a single scoped ``SELECT ... LIMIT 1``
    here is lighter than adding a new repo module for one read; a future
    task that needs more than this one query should factor it out.
    """
    if contract_version_id is None:
        return []
    result = await session.execute(
        select(IngestRun.warnings)
        .where(IngestRun.contract_version_id == contract_version_id)
        .order_by(IngestRun.started_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none() or []


async def _synonyms_for_families(
    session: AsyncSession, family_keys: Iterable[str]
) -> dict[str, list[str]]:
    """Real ``clause_family.synonyms`` for the given family keys, for
    Layer 1's "is this unclassified clause plausibly this family" fallback
    (pending_fixes.md #4). ``taxonomy_repo.list_clause_families`` returns
    every family (a small reference table; there is no per-key read), so
    this just filters to the ones this contract's resolved rules actually
    cover rather than adding a new narrower query for one caller.
    """
    wanted = set(family_keys)
    families = await taxonomy_repo.list_clause_families(session)
    return {f.key: list(f.synonyms or []) for f in families if f.key in wanted}


def _collect_needs_review_reasons(
    resolved: ResolveResponse,
    all_flags: list[Any],
    ingest_warnings: list[str] | None = None,
) -> list[str]:
    """Task 2.7 / N13 (extended by task 5.3): surface every reason this
    run's output deserves a second look, gathered from signals earlier
    tasks already produce but never previously summarised in one place.

    - Task 2.1's ``context_notices``: a rule kept despite a contract missing
      one of its ``applies_when`` context keys.
    - Task 1.7's ``not_assessed`` flags: a clause or rule the model omitted
      even after a re-ask.
    - Task 1.5's unverifiable quotes/parameters: ``detail["needs_review"]``
      or ``detail["quote_verified"] is False`` on any flag.
    - Task 5.3's ingest warnings: ``low_anchor_rate`` (Document Processing
      anchored under 80% of its section hints), ``own_org_not_found`` (the
      own party couldn't be matched), and any ``dropped:{field}:{reason}``
      (a field value Document Processing extracted but threw out as
      invalid) — all plain strings, not the structured shape the plan
      assumed (see ``unanchored_families_from_warnings``).
    """
    reasons: list[str] = []
    for notice in resolved.context_notices:
        reasons.append(
            f"Rule {notice.rule_key} kept despite missing context key(s) "
            f"{sorted(notice.missing_keys)}"
        )
    for flag in all_flags:
        if flag.flag_type == "not_assessed":
            reasons.append(flag.detail.get("reason") or "A clause or rule was not assessed")
        elif flag.detail.get("needs_review") or flag.detail.get("quote_verified") is False:
            rule_key = flag.rule_key or "an ungoverned clause"
            reasons.append(f"Unverified extraction for {rule_key} on clause {flag.clause_id}")
    for warning in ingest_warnings or []:
        if warning == "low_anchor_rate":
            reasons.append("Document Processing anchored fewer than 80% of expected sections")
        elif warning == "own_org_not_found":
            reasons.append("Document Processing could not identify the own party")
        elif warning.startswith("dropped:"):
            reasons.append(f"Document Processing dropped an extracted field ({warning})")
    return reasons


def _compute_input_hash(
    clauses: list[Any],
    resolved: ResolveResponse,
    paper_origin: str,
    fields_in_force: dict[str, Any] | None = None,
    *,
    contract_context: dict[str, Any] | None = None,
    party_role: str | None = None,
    counterparty_id: uuid.UUID | None = None,
    exception_reuse_enabled: bool = False,
    exceptions_fingerprint: str = "",
) -> str:
    """Task 4.3: a stable fingerprint of everything that determines
    ``analyze()``'s output, so an identical rerun can be recognised and
    skipped. Changing any component below (a clause's text, which rule
    versions resolved, which paper filed, a field value a bound parameter
    reads, or the prompt/model/scoring formula itself) must change the
    hash — recomputed deterministically, never persisted independently of
    the run row that carries it.

    ``MATCHING_VERSION`` (task 5.1) is included alongside the other
    versions below for the same reason ``PROMPT_VERSION``/``WEIGHTS_VERSION``
    are: a logic change to how clauses are matched to rules changes
    `analyze()`'s output for the *same* clause/rule rows, which the
    per-clause/per-rule fingerprinting below can't detect on its own —
    without this, a run completed under the old, narrower matching logic
    would wrongly cache-hit and be served back unchanged.

    Task 8.9 / U11: ``contract_context``, ``party_role`` and
    ``counterparty_id`` all feed ``resolve()``/the evaluator and (for
    ``counterparty_id``) exception-reuse lookup, so a change to any of them
    can change ``analyze()``'s output for the exact same clause/rule rows
    (e.g. a ``context`` edit flips which fallback rungs are permitted —
    see ``evaluator.py``'s "rung not permitted for this deal context").
    None of the three is otherwise reflected in the hash (``resolved.rules``
    only fingerprints which rules/versions were pinned, not the context used
    to resolve them), so without this a context change would wrongly
    cache-hit and be served back unchanged. ``exception_reuse_enabled`` is
    included too: flipping the setting changes whether a yellow flag comes
    back annotated ``pre_approved``, a difference in output a cached run
    predating the flip must not paper over.

    ``exceptions_fingerprint`` (``exceptions.exceptions_fingerprint``, over
    whatever ``find_approved_exceptions`` returned for this contract's
    counterparty) closes a related gap: approving a new exception, or an
    existing one expiring, is otherwise invisible to this hash entirely, so
    a rerun right after an approval would cache-hit the pre-approval run
    and never pick up the new ``pre_approved`` annotation.
    """
    parts: list[str] = [
        paper_origin,
        PROMPT_VERSION,
        _ANALYSIS_MODEL,
        WEIGHTS_VERSION,
        MATCHING_VERSION,
        f"party_role:{party_role or ''}",
        f"counterparty_id:{counterparty_id or ''}",
        f"exception_reuse_enabled:{exception_reuse_enabled}",
        f"exceptions:{exceptions_fingerprint}",
        f"context:{json.dumps(contract_context or {}, sort_keys=True, default=str)}",
    ]
    for clause in sorted(clauses, key=lambda c: str(c.id)):
        # Task 5.5: prefer the precomputed text_sha256 when Document
        # Processing has set one — cheaper to hash into the fingerprint
        # than the full clause text, and just as sensitive to a real
        # change (same hash in, same hash out). Falls back to the raw
        # text for clauses/fixtures that predate that column.
        text_fingerprint = getattr(clause, "text_sha256", None) or clause.text
        parts.append(f"clause:{clause.id}:{text_fingerprint}")
    for rule in sorted(resolved.rules, key=lambda r: r.rule_key):
        parts.append(f"rule:{rule.rule_key}:{rule.source_version}")
    # Task 5.2: a contract_field's value in force changing — a user
    # correction, or a re-extraction landing a different extract/derived
    # value — must invalidate a cached run that bound a parameter to it,
    # not silently keep serving the old analysis forever.
    for field_key, field in sorted((fields_in_force or {}).items()):
        parts.append(f"field:{field_key}:{field.source}:{field.value!r}")
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8"))
    return digest.hexdigest()


async def _find_reusable_run(
    session: AsyncSession,
    contract_id: uuid.UUID,
    input_hash: str,
    current_version_id: uuid.UUID | None,
) -> AnalysisRun | None:
    """A prior ``completed`` run with the same ``input_hash`` means nothing
    that could change the outcome has changed since — the LLM call (and the
    rest of the pipeline) can be skipped entirely (task 4.3 / P2-O).

    R1 fix item 9 (S2 side): also scoped to *current_version_id* — a run
    that analyzed a version the contract has since moved on from (a newer
    version was promoted) must never be served back as a cache hit for the
    current version, even if its ``input_hash`` happens to match.
    """
    for run in await analysis_repo.list_runs(session, contract_id):
        if (
            run.status == "completed"
            and run.input_hash == input_hash
            and run.contract_version_id == current_version_id
        ):
            return run
    return None


async def _complete_run_respecting_promotion(
    session: AsyncSession, contract_id: uuid.UUID, run: AnalysisRun
) -> AnalysisRun:
    """Mark *run* ``completed``, but only flip ``is_current`` when the
    contract's ``current_version_id`` still points at the version this run
    analyzed (R1 fix item 9 / S2 side).

    Guards the race where a slow run against version v1 is still in flight
    when v2 gets uploaded and promoted mid-analysis: the v1 run must still
    finish and persist its results (callers rely on that), but it must not
    override v2's own current run by marking itself current too.
    """
    fresh_contract = await contract_repo.get_contract(session, contract_id)
    current_version_id = getattr(fresh_contract, "current_version_id", None)
    if (
        run.contract_version_id is not None
        and current_version_id is not None
        and run.contract_version_id != current_version_id
    ):
        run.status = "completed"
        run.completed_at = datetime.now(UTC)
        await session.flush()
        return run
    return await analysis_repo.complete_run(session, run)


async def analyze(
    session: AsyncSession,
    contract_id: uuid.UUID,
    *,
    review_run_id: uuid.UUID | None = None,
) -> AnalysisResult:
    """Run full S2 analysis for a contract and persist results against a new
    ``analysis_run`` row (task 4.3).

    History-preserving, not re-entrant-by-deletion: unlike the pre-4.3
    behaviour, a rerun never deletes prior flags/risk rows — it creates a
    new run and flips ``is_current`` to it, so earlier runs survive for
    history/analytics. An identical rerun (same clause text, resolved rule
    versions, paper_origin, prompt/model/weights version) is detected via
    ``input_hash`` and short-circuits to the existing completed run without
    calling the LLM again.

    *review_run_id* (task 1.6 / U10) is optional provenance: when the caller
    is driving this ``analyze()`` from a Redline & Suggestion review run, it
    is written onto every flag this call persists (``flag.review_run_id``).
    Both ``workflows/review_pipeline.py`` and ``workflows/review_runner.py``
    now pass it (their own ``review_run.id``); the bare direct-API caller
    (``api/routes/analysis.py``) still omits it, so flags from that path
    carry no ``review_run_id``. A cache-hit rerun below returns the prior
    run's already-persisted flags unchanged, so it has no effect on a
    cache-hit's flags even when passed.
    """
    contract = await contract_repo.get_contract(session, contract_id)
    if contract is None:
        raise AppError(404, "contract_not_found", f"Contract {contract_id} not found")

    # Status/version guard (task 1.12 / N1 / C2): `processing` must stay
    # allowed — synchronous ingest leaves every new contract there until
    # analysis runs — but `failed` ingestion, and a contract with no level-1
    # clauses yet (ingest still running, or genuinely empty), both produce
    # false "missing" reds instead of a real analysis, so both are rejected
    # rather than silently analyzed.
    if contract.status == "failed":
        raise AppError(
            409,
            "contract_not_ready",
            f"Contract {contract_id} failed ingestion and cannot be analyzed",
        )

    # Task 5.1: fetched once at every level so the missing-clause check can
    # count a family present via a level>=2 child's type/issue_keys too
    # (`_check_missing`'s `all_clauses`); `clauses` stays level-1-only --
    # the only level Layer 1/2 ever match text against (C4).
    all_clauses = await clause_repo.get_clauses_for_contract(session, contract_id, level="all")
    clauses = [c for c in all_clauses if c.level == 1]
    if not clauses:
        raise AppError(
            409,
            "contract_not_ready",
            f"Contract {contract_id} has no clauses to analyze",
        )

    # Concurrency guard (task 1.12 / P1-G), kept alongside the run table's
    # own partial-unique-index-on-"running" rather than removed: the lock
    # serialises the read-check-then-insert sequence below (list_runs then
    # create_run) against a second concurrent call, which the unique index
    # alone would only catch *after* both had already done the wasted
    # resolve()/Layer 1/Layer 2 work and raced on the INSERT. Released
    # automatically at transaction end.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:contract_id, 0))"),
        {"contract_id": str(contract_id)},
    )

    party_role, party_role_guessed, party_role_basis = await derive_party_role_detail(
        session, contract
    )
    resolved = await resolve(
        session,
        contract.contract_type or "",
        party_role,
        contract.paper_origin,
        contract.context,
    )
    assumptions = (
        [party_role_assumption(party_role, party_role_basis or "")] if party_role_guessed else []
    )

    # Task 5.2: loaded here (before the hash) so a user's field correction
    # — or a re-extraction that changes an extract/derived value — changes
    # `input_hash` and invalidates the cached run, instead of a stale
    # analysis reusing a bound parameter's old value forever.
    version_id = getattr(contract, "current_version_id", None)
    fields_in_force = (
        await field_repo.values_in_force(session, version_id) if version_id is not None else {}
    )
    # R4 fix item 3: `own_org_not_found` already reaches `needs_review_reasons`
    # below (via `_collect_needs_review_reasons`), but that silently dropped
    # it as an `assumptions` entry -- surfaced here too, read early (and
    # again below for `_collect_needs_review_reasons`/Layer 1's grading) so
    # it's available to both the cache-hit and fresh-run returns.
    own_org_assumption = own_org_not_found_assumption(
        await _latest_ingest_warnings(session, version_id)
    )
    if own_org_assumption is not None:
        assumptions.append(own_org_assumption)

    # Task 8.9 / U11: looked up *before* the hash (and reused below, rather
    # than re-queried) so a newly approved (or newly expired) exception
    # changes `input_hash` -- "approve, then re-analyse" must not be served
    # back the pre-approval run's cached flags just because nothing else
    # about the contract changed. Over every resolved rule_key, not just
    # ones that end up flagging on this run, since which rule_keys flag at
    # all is exactly the thing a reused exception can change.
    exceptions_by_rule_key: dict[str, list] = {}
    reuse_enabled = get_settings().exception_reuse_enabled
    if reuse_enabled:
        all_rule_keys = {r.rule_key for r in resolved.rules if r.rule_key}
        if all_rule_keys:
            exceptions_by_rule_key = await find_approved_exceptions(
                session, contract.counterparty_id, all_rule_keys
            )

    input_hash = _compute_input_hash(
        clauses,
        resolved,
        contract.paper_origin,
        fields_in_force,
        contract_context=contract.context,
        party_role=party_role,
        counterparty_id=contract.counterparty_id,
        exception_reuse_enabled=reuse_enabled,
        exceptions_fingerprint=_exceptions_fingerprint(exceptions_by_rule_key),
    )
    reusable_run = await _find_reusable_run(session, contract_id, input_hash, version_id)
    if reusable_run is not None:
        await _complete_run_respecting_promotion(session, contract_id, reusable_run)
        await session.commit()
        cached_flags = await analysis_repo.get_flags_for_contract(
            session, contract_id, run_id=reusable_run.id
        )
        cached_risk = await analysis_repo.get_risk_score_for_run(session, reusable_run.id)
        risk_dto = (
            RiskDTO(
                score=cached_risk.score,
                max_clause_severity=cached_risk.max_clause_severity,
                weights_version=cached_risk.weights_version,
                max_zone=getattr(cached_risk, "max_zone", None),
            )
            if cached_risk is not None
            else None
        )
        # pending_fixes.md #3: this used to return a materially less
        # complete AnalysisResult than a fresh run (no assessments/
        # needs_review/needs_review_reasons) -- read the fresh run's own
        # stored `detail` back verbatim instead, so a cache hit and the
        # original run it's standing in for look identical to a caller.
        # getattr, not direct access: test doubles for reusable_run (e.g. a
        # bare SimpleNamespace) may predate this column, same convention as
        # persisted_risk.max_zone below.
        cached_detail = getattr(reusable_run, "detail", None) or {}
        cached_needs_review_reasons = cached_detail.get("needs_review_reasons") or []
        cached_assessments = [
            RuleAssessmentDTO.model_validate(a) for a in cached_detail.get("assessments") or []
        ]
        return AnalysisResult(
            flags=[FlagDTO.model_validate(f) for f in cached_flags],
            risk=risk_dto,
            assessments=cached_assessments,
            needs_review=bool(cached_needs_review_reasons),
            needs_review_reasons=cached_needs_review_reasons,
            assumptions=assumptions or None,
        )

    run = await analysis_repo.create_run(
        session,
        contract_id,
        contract_version_id=getattr(contract, "current_version_id", None),
        playbook_version_ids=[str(v) for v in resolved.pinned_version_ids],
        prompt_version=PROMPT_VERSION,
        model=_ANALYSIS_MODEL,
        weights_version=WEIGHTS_VERSION,
        input_hash=input_hash,
    )

    try:
        # Task 5.3: Document Processing's ingest warnings for this version
        # widen Layer 1's missing-clause grading (a family DP flagged as
        # unanchored is treated the same as evidence-backed, not silently
        # red) and feed `needs_review_reasons` below.
        ingest_warnings = await _latest_ingest_warnings(
            session, getattr(contract, "current_version_id", None)
        )
        families_by_key = group_rules_by_clause_type(resolved.rules)
        # pending_fixes.md #4: the bare family key alone (e.g.
        # "subprocessors") shares no token with several real synonyms
        # (e.g. "subcontractors") -- fetch the real list once so both the
        # ingest-warning match below and run_layer1's own fallback see it.
        synonyms_by_family = await _synonyms_for_families(session, families_by_key.keys())
        unanchored_families = unanchored_families_from_warnings(
            ingest_warnings, families_by_key.keys(), synonyms_by_family
        )

        # Playbook/global red lines: phrase/regex ones are checked
        # structurally by Layer 1 against every clause; semantic ones by
        # Layer 2's per-contract LLM check.
        playbook_structural, global_structural, semantic_red_lines = _split_scope_red_lines(
            await _scope_red_lines(session, resolved)
        )

        # Task 5.1: every level>=2 descendant's own family, folded onto its
        # level-1 ancestor's id -- feeds both Layer 1's red-line check and
        # rule_matcher below, since a level-1 clause's text already
        # contains every descendant's text verbatim.
        descendant_families_by_clause = _descendant_families_by_top_clause(all_clauses)

        # Layer 1 gets every resolved rule, grouped by clause family (not the
        # one-rule-per-clause_type routing.rules_by_clause_type collapse), so
        # every rule's red lines are checked and a family is "missing" only
        # when none of its required rules is matched.
        layer1_flags = run_layer1(
            contract_id,
            clauses,
            families_by_key,
            playbook_red_lines=playbook_structural,
            global_red_lines=global_structural,
            unanchored_families=unanchored_families,
            synonyms_by_family=synonyms_by_family,
            all_clauses=all_clauses,
            descendant_families_by_clause=descendant_families_by_clause,
        )
        matches = match_clauses_to_rules(clauses, resolved, descendant_families_by_clause)

        # Task 5.2: `fields_in_force` was already loaded above (it also
        # feeds `input_hash`) — build the field-first parameter bindings
        # from it now that `matches` exists.
        field_bindings = field_binding.build_bindings(matches, fields_in_force)

        # Task 5.1 / C1: S2 never writes clause rows. Which issues apply to
        # each clause used to be recorded by mutating `clause.issue_keys`
        # directly here, which collided with Document Processing's own
        # writer of that column for compound-family keys (clause rows are
        # immutable once ready — doc-proc invariant 9) and destroyed S1's
        # data on every rerun. The (clause_id, rule_key) pairing this used
        # to compute is already fully recoverable from `assessments` below
        # (task 2.7), produced for every rule offered per clause whether or
        # not it raises a flag — `issue_key_for_rule` is a pure function of
        # the rule, so a consumer derives the same issue keys from that list
        # without S2 touching `clause` at all.
        # Task 1.7 / X4: run_layer2 makes a synchronous, blocking LLM call
        # (call_structured inside its own ThreadPoolExecutor) -- wrapped in
        # asyncio.to_thread here so analyze()'s event loop isn't blocked for
        # its duration too.
        layer2_flags, assessments = await asyncio.to_thread(
            run_layer2,
            contract_id,
            contract.paper_origin,
            matches,
            contract.context,
            semantic_red_lines,
            layer1_red_line_hits=rule_scope_red_line_hits(layer1_flags),
            field_bindings=field_bindings,
        )

        all_flags = layer1_flags + layer2_flags

        # Task 6.3 / N9: deterministic dependency post-pass over the
        # per-rule assessments Layer 2 produced (task 2.7) — "requires"/
        # "conflicts_with" raise a new yellow `dependency` flag naming both
        # rules; "trade_against" attaches the related rule's traded value
        # onto this rule's own existing flag. Layer 1 does not produce
        # RuleAssessment rows (task 2.7's scope was Layer 2 only), so a
        # dependency on a rule whose only coverage is a Layer 1 phrase/
        # regex match is not evaluated here — a pre-existing gap in what
        # assessments exist, not something this pass can see around.
        clause_type_by_id = {c.id: getattr(c, "clause_type", "") for c in clauses}
        dependency_flags = dependency_pass.evaluate_dependencies(
            contract_id, resolved.rules, assessments, all_flags, clause_type_by_id
        )
        all_flags.extend(dependency_flags)

        # Exception reuse (task 6.4 / N16), opt-in and off by default: a
        # yellow flag whose rule_key already has an approved, unexpired
        # exception for this counterparty at the same rung and limits gets
        # annotated pre_approved instead of raising a fresh request. Red
        # flags (block red lines, non-negotiable deviations) are untouched.
        # `exceptions_by_rule_key` was already looked up above (feeding
        # `input_hash`) -- reused here rather than re-queried.
        if reuse_enabled and exceptions_by_rule_key:
            yellow_flags = [f for f in all_flags if f.zone == "yellow" and f.rule_key]
            if yellow_flags:
                # Task 8.9 / U11: match on the stable `rung` column, not the
                # version-specific `position_id` FK -- see exceptions.py.
                position_ids = {f.position_id for f in yellow_flags if f.position_id}
                rungs_by_position_id = await rungs_for_position_ids(session, position_ids)
                apply_exception_reuse(all_flags, exceptions_by_rule_key, rungs_by_position_id)

        needs_review_reasons = _collect_needs_review_reasons(resolved, all_flags, ingest_warnings)
        # Task 5.3: contract_field only distinguishes high/low confidence
        # (no "verified" tier exists yet), so a low-confidence contract_type
        # extraction gets the same binary treatment. Reuses the
        # `fields_in_force` already loaded above for task 5.2's bindings.
        contract_type_field = fields_in_force.get("contract_type")
        if contract_type_field is not None and contract_type_field.confidence == "low":
            needs_review_reasons.append("Extracted contract_type has low confidence")
        # Score against every rule resolved for this contract (task 4.5;
        # playbook_plan.md section 5.3) — the normalising denominator needs
        # every surviving rule_key, and several rule_keys commonly share one
        # clause_type.
        contract_score = score_flags(contract_id, all_flags, resolved.rules)

        # Task 5.5: `flag.clause_key` lets a consumer trace a flag back to
        # its clause across a reprocess (`clause_id` alone can't — a
        # reprocessed clause gets a new row with a new `id`). `clause_key`
        # is carried forward by `clause_matching.match_clauses` (task 7.8's
        # ingest hook), not a bare section/title equality check; an
        # unmatched clause gets a fresh `uuid4()` instead. Built here, not
        # on `AnalysisFlag` itself, since every clause involved is already
        # in `clauses` — no need to thread it through both layers' many
        # flag-construction call sites for a value derivable from
        # `clause_id` alone.
        clause_key_by_id = {c.id: getattr(c, "clause_key", None) for c in clauses}
        # Task 1.6 / U10: the playbook version a flag's rule actually
        # resolved from. Keyed by rule_key (not matched_rule_id) since not
        # every flag carries a matched_rule_id (e.g. dependencies.py's
        # "dependency" flags set only rule_key), and rule_key is unique
        # within one resolve() call's merged rule set.
        playbook_version_id_by_rule_key = {
            r.rule_key: r.playbook_version_id for r in resolved.rules if r.rule_key
        }

        flag_rows = [
            Flag(
                contract_id=f.contract_id,
                analysis_run_id=run.id,
                contract_version_id=run.contract_version_id,
                review_run_id=review_run_id,
                clause_id=f.clause_id,
                clause_key=clause_key_by_id.get(f.clause_id),
                flag_type=f.flag_type,
                severity=f.severity,
                source=f.source,
                char_start=f.char_start,
                char_end=f.char_end,
                # Fold clause_type into detail — the flag table has no
                # clause_type column. Missing-clause flags have
                # clause_id=None, so this is the only durable record of
                # which clause type was absent.
                detail={**f.detail, "clause_type": f.clause_type},
                matched_rule_id=f.matched_rule_id,
                rule_key=f.rule_key,
                position_id=f.position_id,
                red_line_id=f.red_line_id,
                zone=f.zone,
                parameter_values=f.parameter_values,
                playbook_version_id=playbook_version_id_by_rule_key.get(f.rule_key),
                clause_type=f.clause_type,
                needs_review=bool(
                    f.detail.get("needs_review") or f.detail.get("quote_verified") is False
                ),
                non_negotiable=f.non_negotiable,
                needs_judgment=f.needs_judgment,
            )
            for f in all_flags
        ]
        # Task 1.1 / X0: compute each row's dedup_key and collapse any
        # duplicates before persisting -- the final backstop in front of
        # `uq_flag_run_dedup_key` (migration M1), covering any duplicate
        # shape Layer 1's own per-red-line merge doesn't see (e.g. across
        # Layer 1/Layer 2/dependency flags).
        for row in flag_rows:
            row.dedup_key = dedup_key(row)
        flag_rows = merge_duplicates(flag_rows)
        persisted_flags = await analysis_repo.bulk_create_flags(session, flag_rows)

        risk_row = RiskScore(
            contract_id=contract_id,
            analysis_run_id=run.id,
            score=contract_score.score,
            max_clause_severity=contract_score.max_clause_severity,
            weights_version=contract_score.weights_version,
            max_zone=contract_score.max_zone,
            red_count=contract_score.red_count,
            yellow_count=contract_score.yellow_count,
        )
        persisted_risk = await analysis_repo.create_risk_score(session, risk_row)
    except Exception:
        await analysis_repo.fail_run(session, run)
        await session.commit()
        raise

    assessment_dtos = [RuleAssessmentDTO.model_validate(a) for a in assessments]

    # pending_fixes.md #3: everything computed above that isn't a Flag/
    # RiskScore row of its own -- stored on the run itself, once, here --
    # so a future cache-hit rerun (`_find_reusable_run`) can return the
    # IDENTICAL AnalysisResult shape by reading it back verbatim, rather
    # than recomputing `needs_review_reasons` a second way that could
    # drift from what this run actually produced.
    run.detail = {
        "assessments": [dto.model_dump(mode="json") for dto in assessment_dtos],
        "needs_review_reasons": needs_review_reasons,
    }
    await _complete_run_respecting_promotion(session, contract_id, run)

    # Never move status backwards: a contract already `redlined`/`executed`
    # stays there even though its flags were just refreshed.
    if _STATUS_ORDER.get(contract.status, -1) < _STATUS_ORDER["analyzed"]:
        contract.status = "analyzed"
    await session.commit()

    flag_dtos = [FlagDTO.model_validate(f) for f in persisted_flags]
    risk_dto = RiskDTO(
        score=persisted_risk.score,
        max_clause_severity=persisted_risk.max_clause_severity,
        weights_version=persisted_risk.weights_version,
        # getattr, not direct access: test doubles for persisted_risk (e.g.
        # a bare SimpleNamespace) may predate this column.
        max_zone=getattr(persisted_risk, "max_zone", None),
    )
    return AnalysisResult(
        flags=flag_dtos,
        risk=risk_dto,
        assessments=assessment_dtos,
        needs_review=bool(needs_review_reasons),
        needs_review_reasons=needs_review_reasons,
        assumptions=assumptions or None,
    )


async def list_flags(
    session: AsyncSession,
    contract_id: uuid.UUID,
    *,
    flag_type: str | None = None,
    severity: str | None = None,
    zone: str | None = None,
    rule_key: str | None = None,
) -> list[FlagDTO]:
    """Return flags for a contract filtered in SQL (task 1.14 / P2-K).

    Unlike :func:`get_analysis`, this never fetches the risk score — callers
    that only want the flag list (``GET /analysis/{id}/flags``) don't pay
    for a row they discard.
    """
    contract = await contract_repo.get_contract(session, contract_id)
    if contract is None:
        raise AppError(404, "contract_not_found", f"Contract {contract_id} not found")

    flags = await analysis_repo.get_flags_for_contract(
        session,
        contract_id,
        flag_type=flag_type,
        severity=severity,
        zone=zone,
        rule_key=rule_key,
    )
    return [FlagDTO.model_validate(f) for f in flags]


async def get_analysis(session: AsyncSession, contract_id: uuid.UUID) -> AnalysisResult:
    """Return stored analysis for a contract.

    Returns empty flags and null risk when no analysis has been run yet.
    Raises 404 only if the contract itself does not exist.
    """
    contract = await contract_repo.get_contract(session, contract_id)
    if contract is None:
        raise AppError(404, "contract_not_found", f"Contract {contract_id} not found")

    flags = await analysis_repo.get_flags_for_contract(session, contract_id)
    # Task 8.9 / U11: scoped to the contract's current analysis_run, same as
    # `get_flags_for_contract` just above -- `get_risk_score_for_contract`
    # (used here before this task) picks the most recently *created*
    # risk_score row regardless of which run it belongs to, which can hand
    # back a stale/wrong-version run's score (e.g. a slow run against a
    # superseded version that happens to persist its risk row after the
    # current run's) instead of the one that matches the flags just read.
    current_run = await analysis_repo.get_current_run(session, contract_id)
    risk = (
        await analysis_repo.get_risk_score_for_run(session, current_run.id)
        if current_run is not None
        else None
    )

    flag_dtos = [FlagDTO.model_validate(f) for f in flags]
    risk_dto = (
        RiskDTO(
            score=risk.score,
            max_clause_severity=risk.max_clause_severity,
            weights_version=risk.weights_version,
            max_zone=getattr(risk, "max_zone", None),
        )
        if risk is not None
        else None
    )
    return AnalysisResult(flags=flag_dtos, risk=risk_dto)
