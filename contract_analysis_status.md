# Contract Analysis (S2) — Ground-Truth Status

**Generated:** 2026-11-17. **Updated:** 2026-11-30, after the Contract Analysis revamp project (`contract_analysis_plan.md` / `contract_analysis_implementation.md`, Stages 1–4 and most of Stage 6) completed.
**Scope:** Service 2 (Contract Analysis) and everything it directly touches — Layer 1/2 pipeline, zone evaluator, scoring, persistence, API, and its position inside the Review Pipeline / Three-Zone Gate.
**Method:** Three parallel code audits (file:symbol level) against the live repository at `backend/`, re-verified against git history, followed by the revamp project's own wave-by-wave implementation and test verification.

---

## 0. Headline finding

**Git history does not support the idea that S2's three-zone gate, evaluator and phase-4 columns shipped in one historical commit well ahead of the PRD.** As of 2026-11-17, `evaluator.py` and migrations 010–013 were untracked, and `gate.py`/`service.py`/`scoring.py`/`layer1_structural.py`/`layer2_content.py`/`rule_matcher.py`/`review_pipeline.py`/`redlines.py` were modified-but-uncommitted working-tree changes — not part of any prior merged commit. The code existed and ran locally at that point, but was not yet in git history.

Since then, two separate pillar overhauls (`playbook_overhaul`, PR #2, and `document_processing_revamp`, PR #3) were merged to `main`, and by 2026-11-29 every file above was committed as part of those merges — current `main` already contains a working three-zone gate, zone evaluator, family-aware Layer 1 matching, and populated phase-4 `flag`/`risk_score` columns. The PRD's §8 "not yet built" framing, and Architecture.md's matching status table, were stale descriptions of a `playbook_implementation.md` phase that had, by the time those docs were last edited, already landed in the working tree (just not yet in git).

On top of that baseline, a dedicated revamp project (`contract_analysis_plan.md` Part A + Part B, executed via `contract_analysis_implementation.md`) has now **implemented and verified Stages 1–4 in full, plus Stage 6 tasks 6.1/6.2 and 6.4**, closing most of the fail-open defects, seam inconsistencies, and data-model gaps the original audits found. That work sits in the working tree as of 2026-11-30 and, per the implementation plan's own working agreement, **has not been committed** — the repository owner commits it manually. Everything below describes the code as it exists in the working tree today, and calls out explicitly which parts are long-committed history versus this project's pending-commit work.

**Bottom line for planning purposes:** Contract Analysis is a complete, hardened, three-zone, severity-weighted pipeline, run-scoped with history preservation, wired end-to-end into the review pipeline and the gate. Stage 5 (5.1–5.6) and Stage 6 (6.1–6.4) are now all implemented — none of the former "blocked on another stream" items turned out to still be blocked once checked against current code (see §7). The remaining open items are Stage 7's documentation/final-verification tasks (7.2 is an explicit owner decision, not auto-executed) and the dated caveats this document and `pending_fixes.md` call out explicitly.

---

## 1. What Contract Analysis actually is, end to end

Contract Analysis (S2) sits between Document Processing (S1) and Redline Generation (S3) inside the Review Pipeline. Given a contract's clauses and a resolved playbook rule set, it produces **flags** (findings), each carrying a **zone** (green/yellow/red — now validated through `normalize_zone`, fail-closed to red on any unrecognised value) assigned by deterministic code, plus a **severity-weighted, normalised risk score** for the contract. The model is used only to *extract facts* (which position a clause matches, parameter values, yes/no answers on semantic/parameter red lines, and free-standing risk/vagueness/inconsistency flags on text no rule governs) — it never decides a zone.

```mermaid
flowchart TD
    S1([Service 1 — Document Processing\nclauses[] + type_source + clause_key + metadata + paperOrigin]) --> SVC
    S6[("Service 6 — Playbook\nrouting.resolve()\nbase + agreement + overlay merge\nfail-closed on missing context")] --> SVC

    subgraph SVC [Service 2 — analyze(contract_id) · app/services/contract_analysis/service.py]
        direction TB
        PREFILTER["rule_prefilter.filter_rules()\ndeterministic keyword signal\nper clause/rule family"]
        L1[Layer 1 — Structural\nlayer1_structural.py\nfamily-aware missing-clause + red-line scoping\nregex-safety-validated · negation-hardened]
        RM["match_clauses_to_rules()\nrule_matcher.py\nfamily-aware: every rule per clause_type\nfor Layer 2"]
        L2[Layer 2 — Content Extraction\nlayer2_content.py\nbatched call_structured splits\nrules rendered once per batch\npaper_origin branch]
        EVAL[Zone Evaluator\nevaluator.py :: evaluate_finding\n5-step ladder + parameter red lines\n+ negotiable/judgment overrides — deterministic]
        SCORE[Scoring\nscoring.py :: score_flags\nseverity-weighted v2, capped 1.0\nzone/severity normalised, deduped, max_zone computed]
        RUNTBL[analysis_run — one row per analyze() call\ninput_hash dedup, is_current flag\nreplaces delete-then-insert]
        PERSIST[Persist Flag rows + RiskScore row\nscoped to analysis_run_id\nhistory preserved across reruns]

        PREFILTER --> L1
        PREFILTER --> RM
        RM --> L2
        L1 --> EVAL
        L2 --> EVAL
        EVAL --> SCORE
        SCORE --> RUNTBL
        RUNTBL --> PERSIST
    end

    SVC --> OUT([AnalysisResult\nflags[] + risk + assessments[] + needs_review\nrule_key · zone · position_id · red_line_id\n· parameter_values · max_zone · analysis_run_id])
    OUT --> S3W([Service 3 — Redline generation\nvia review_pipeline.py, keyed by flag.rule_key])
    OUT --> GATE([Three-Zone Gate\napp/workflows/gate.py\nreads non_negotiable])
    OUT --> S9([Service 9 — Analytics\nv_portfolio_risk + v_rule_usage views])

    style L2 fill:#fff3ee,stroke:#eb6c36
```

### 1.1 Layer 1 — deterministic structural checks (`app/services/contract_analysis/layer1_structural.py`)

- **Missing-clause detection**: flags a required clause family absent from the contract, reported once per family. A family's rules are grouped via `group_rules_by_clause_type` (family-aware — every rule in a family is considered, not a single collapsed one). Grading is evidence-based: a family with no classified clause and no plausible unclassified ("other"/`type_source='none'`) match is red `missing`; a family with an unclassified clause whose heading/text token-contains the family name is yellow `unverified_missing` instead of a false red.
- **Phrase/regex red-line matching**: evaluated at rule, playbook (`source_playbook_id`), and global scope, for every rule in a clause's family — not a single collapsed rule. Phrase matching runs against a length-invariant "matching view" (curly quotes, markdown table pipes, and unicode whitespace folded) so cosmetic differences in source text no longer suppress a match. Regex conditions are validated against ReDoS-unsafe shapes (nested quantifiers, alternation-under-quantifier, oversized patterns) before compilation; an unsafe pattern is skipped and recorded as a structured warning, never silently compiled, and scanning is capped at 20,000 characters per clause.
- **Negation guard**: checks a 40-character window ending at the nearest sentence/clause boundary (digit/section-number aware, so "6.1" or "$1.5M" are not treated as sentence ends), with benign idioms ("not later than", "without limitation", etc.) blanked out before the negation search, and an extended negation word list (`cannot`, `n't`, `none`, `nor`, `neither`, `exclude`, `excluding`, plus the original set). A leading heading line is stripped from the negation scope so a heading like "No Waiver" does not suppress the paragraph that follows it.
- The Layer 1 offset assumption — that `clause.text` is the verbatim `[char_start:char_end]` slice from Service 1's output — is **verified sound** against `document_processing/segmentation.py`.

### 1.2 Clause ↔ Rule Matcher (`rule_matcher.py`)

`match_clauses_to_rules()` pairs every clause with every resolved rule sharing its `clause_type` — the family-aware shape, used by Layer 2. A deterministic pre-filter (`rule_prefilter.filter_rules`) narrows this further per clause using a cheap keyword/unit signal before any rule reaches the LLM prompt, always keeping required rules and rules with semantic red lines, and never offering zero rules for a matched family. Rules the pre-filter skips are tracked as `not_offered` assessments, distinct from rules the model was asked about but omitted (`not_assessed`).

### 1.3 Layer 2 — LLM content extraction (`layer2_content.py`)

- Rules are rendered **once per batch** in a shared "Rules" section and referenced by clauses via `rule_key`, rather than repeating full rule text per clause — this materially shrinks prompt size (see §4).
- Numeric parameter values are parsed by a dedicated unit-aware parser (`parameter_values.py`) that converts durations/currency/percentages correctly (e.g. "18 months" → 540 days, "$2M" → 2,000,000, "Net-30" → +30 days, not −30) and verifies the parsed number actually appears in the model's quote or the clause text before trusting it; an unverifiable or invented number is treated as unverified (fails safe to red) rather than silently accepted.
- Quote location (`match_text.find_quote`) tries exact match, then a cosmetically-normalised view, then whitespace-insensitive matching, then a bounded fuzzy fallback — all returning offsets into the original text — so curly quotes, double spaces, and minor transcription differences no longer cause a located citation to be lost.
- Completeness is checked explicitly: an omitted clause or (clause, rule) pair is re-asked once; if still missing, it is recorded as a yellow `not_assessed` flag rather than silently reading as compliant. Each prompt split runs via `call_structured` on a small thread pool (not the 24-hour Message Batches API) with one retry per split; a split that still fails marks its clauses `not_assessed` rather than discarding the whole analysis.
- Free-standing flags (`high_risk`/`vague`/`inconsistent`) get a zone derived from severity (high→red, medium→yellow, low→green) instead of `zone=None`, so an ungoverned-but-high-risk clause can no longer be silently auto-applied by the gate.
- `addressed: bool` on the model's per-rule output distinguishes "not addressed" from "addressed but matches nothing" — a required rule the model marks unaddressed produces a `missing` flag through the same evaluator path a wholly-absent clause gets, rather than a `default_zone` guess.
- `non_standard`/`deviation` classification continues to happen in code, not the model, keyed on `paper_origin`. The LLM-echoed `rule_key` is still validated against the rules actually offered.
- `preamble`/`signature_block`-typed clauses are excluded from both the LLM units and the inconsistency-candidate scan, now that Document Processing actually populates those types.

### 1.4 Zone Evaluator (`app/services/contract_analysis/evaluator.py`)

`evaluate_finding` implements the five-step ladder (red line → parameter breach → preferred/acceptable-variant no-finding → fallback rung → `default_zone` deviation), with every emitted zone passed through `normalize_zone` (fail-closed to red on an unrecognised value). Beyond the base ladder:

- A parameter breach and a matched fallback position on the same clause reconcile to the **worse** of the two zones.
- `parameter`-type red lines (`is_absent`/comparison operators against the unit-parsed value) are evaluated alongside `semantic` red lines, not skipped.
- Among several matched red lines, a `block`-action one is preferred over the first-seen one, so a later, more severe red line is never hidden from the gate.
- A rule marked `negotiable=False` escalates any actual deviation (yellow/red) to red regardless of `default_zone`, carrying `non_negotiable=True`.
- A rule marked `needs_human_judgment` never resolves silently to "no finding" — it floors at yellow with the rule's `judgment_note` attached and `needs_judgment=True`.
- A matched fallback rung whose own `conditions` don't match the deal context is treated as not actually offerable, escalating to the worse of the rung's zone and the rule's `default_zone` rather than being accepted as a valid match.
- `context_overrides.preferred_value` is honoured in `_effective_limits`, and `exact`/`set_membership` comparisons are case/whitespace-normalised.
- A parameter comparison against a malformed value (string vs. number, etc.) fails safe to red instead of raising.
- An all-green-parameters, no-position, no-red-line clause returns "no finding" rather than a spurious `default_zone` deviation — but only when at least one parameter was actually extracted; a wholly-unassessed clause still falls through to the fail-safe deviation.

### 1.5 Scoring (`scoring.py`)

Implements the same severity-weighted v2 formula (`points = severity_base × risk_weight`, normalised and capped at 1.0, `WEIGHTS_VERSION = "v2"`), hardened: an unknown zone is treated as red and an unknown severity as high in `max_zone_for_flags`/the point calculation (never silently ranked as compliant); `risk_weight` is clamped to [1, 10] at read time; duplicate findings (same clause/rule/red-line, or same clause/flag-type for ungoverned flags) are de-duplicated before scoring, keeping the highest severity; the returned `ContractScore` additionally carries `red_count`, `yellow_count`, and per-zone point totals.

### 1.6 Internal models (`models.py`)

`AnalysisFlag` carries every phase-4 field plus `non_negotiable`, `needs_judgment`, and `reason` (additive, from the evaluator's rule-level overrides). `RuleAssessment` is new: one record per rule *offered* to Layer 2 — including compliant rules that raise no flag, and rules skipped by the pre-filter or omitted by the model — carrying `rule_key`, `clause_id`, `addressed`, `matched_kind`, `rung`, `params`, `zone`, `needs_review`, and `reasons`. `VALID_ZONES`/`normalize_zone`/`worse_zone` are the single source of truth for zone validation, used throughout the evaluator, scoring, and Layer 1/2.

### 1.7 Orchestration & persistence (`service.py`)

`analyze(contract_id)` is now **run-scoped**, not delete-then-insert:

1. A status/readiness guard rejects `failed` contracts or ones with no level-1 clauses (HTTP 409 `contract_not_ready`); `processing` stays allowed, since synchronous ingest leaves new contracts there. Status never moves backwards (`processing < ready < analyzed < redlined < executed`).
2. An `input_hash` (clause texts + resolved rule ids/versions + paper_origin + prompt/model/weights version) is computed; if a completed `analysis_run` with the same hash already exists for the contract, it's marked current and returned with **zero LLM calls** — reruns on unchanged input are free.
3. Otherwise, a `pg_advisory_xact_lock` serialises concurrent calls, a new `analysis_run` row is created (`status='running'`), the full Layer 1 → Layer 2 → evaluator → scoring pipeline runs against the family-aware resolved rule set (both layers; the old Layer-1-only collapsed-shim feed has been retired), and flags/risk are persisted scoped to `analysis_run_id` with provenance (`contract_version_id`, `clause_type`, `playbook_version_id`, `needs_review`, `non_negotiable`, `needs_judgment`).
4. **Prior flags are never deleted.** The new run's `is_current` flag flips on success; on failure, the run is marked `failed` and the previous current run is left untouched. Full analysis history is preserved per contract.
5. The returned `AnalysisResult` carries `assessments`, `needs_review`, `needs_review_reasons` (folding in context notices from playbook resolution, `not_assessed` omissions, and unverified-quote markers), and `assumptions` — all additive/optional for backward compatibility.

`flag.clause_type` remains folded into the `detail` JSONB rather than a dedicated column — a deliberate, documented shape choice, not an oversight.

### 1.8 Prompts & LLM schema

`analysis_own_paper.md` / `analysis_counterparty.md` now describe the shared once-per-batch "Rules" section (referenced by clauses via `rule_key`) and the `addressed` field. Both still explicitly state the model does not decide the zone and must not invent positions/parameters/red lines not offered. `app/core/llm/schemas/analysis.py`'s `RuleExtractionOut` gained `addressed: bool = True` (backward compatible with any previously-recorded fixture). `ClauseFlagOut.flag_type` remains model-restricted to `high_risk`/`vague`/`inconsistent`; `non_standard`/`deviation` classification stays in code.

### 1.9 LLM gateway (`core/llm/gateway.py`, `registry.py`)

`temperature=0` is now set per-task for classification-like extraction tasks (including `clause_analysis`), via a registry lookup, while creative/drafting tasks keep their existing behaviour — zones no longer flip between identical reruns due to sampling variance. `call_batch_results()` returns per-item success/error instead of raising for the whole batch on one bad item, handles `expired`/`canceled` states, and has a configurable polling deadline (default 30 minutes); a thin `call_batch()` wrapper preserves the old all-or-nothing raising behaviour for any caller that still wants it. The "TEMPORARY DEV BYPASS" file-queue reroute remains present and untouched, gated off by default via `settings.llm_file_queue_bypass` — its removal remains an explicit owner decision, not made here.

### 1.10 Test coverage

Tests live flat under `backend/tests/unit/`, using a fake LLM gateway (no live API calls), and now number in the low thousands across the whole backend suite. Dedicated new modules (`parameter_values.py`, `match_text.py`, `regex_safety.py`, `rule_prefilter.py`) each carry their own test file. A deterministic rule-test-case harness (`services/playbook/testing.py`, extended) runs trap/red-line/missing/numeric cases without any model call and reports per-category pass rates; a separate record-once/replay-many harness (`tests/replay_harness.py`) covers model-dependent cases offline, keyed by `(case id, prompt version)`, with a manual-only (never CI-triggered) recording-refresh path.

---

## 2. S2's place in the Review Pipeline & Three-Zone Gate

```mermaid
sequenceDiagram
    participant ART as review_pipeline.run_pipeline()
    participant S6 as routing.resolve() (S6)
    participant S1R as clause_repo (S1 output)
    participant S2 as contract_analysis.analyze() (S2)
    participant S3 as Redline loop (ladder → llm_call → render → persist)
    participant GATE as gate.evaluate_gate()

    ART->>ART: create review_run (status=running)
    ART->>S6: resolve(contract type, party role, context) — fail-closed on missing context
    ART->>S1R: get_clauses_for_contract (concurrent with S6)
    S6-->>ART: ResolveResponse (rules + pinned_version_ids + context_notices)
    S1R-->>ART: clauses[]
    ART->>S2: analyze(contract_id)
    S2-->>ART: AnalysisResult (flags + risk + assessments, incl. max_zone, analysis_run_id)
    loop per flagged clause
        ART->>S3: look up rule by flag.rule_key → generate_redline / render / persist (keyed on analysis_run_id+flag_id, cleared before re-insert)
    end
    ART->>GATE: evaluate_gate(PipelineResult)
    Note over GATE: worst_zone = max_zone_for_flags(flags)<br/>block red line → forced general_counsel<br/>non_negotiable deviation → forced escalation<br/>quality failure (interference_detected) → forced escalated<br/>approval request row(s) created per (rule_key, clause)
    GATE-->>ART: gate_decision ∈ {auto_applied, needs_approval, escalated}<br/>+ gate_reason, playbook_version_ids + analysis_run_id recorded on review_run
```

- **Orchestration** (`app/workflows/review_pipeline.py`): creates the `review_run` first, then calls — concurrently `routing.resolve` (S6) + clause fetch (S1 output) — `contract_analysis_service.analyze` (S2) — per-flag redline generation, now keyed off `flag.rule_key` via `routing.rule_for_flag`/`rules_by_rule_key` rather than the lossy clause-type shim, with the matching `review_run_id`/`analysis_run_id` threaded through to redline persistence and decision events.
- **Gate** (`app/workflows/gate.py`, `evaluate_gate()`) remains a separate, later-invoked module, genuinely three-outcome (`auto_applied`/`needs_approval`/`escalated`), driven by `max_zone_for_flags(flags)`. `block`-action red lines force the general-counsel approver; a `non_negotiable` deviation now forces the same escalation a `block` red line gets, since a non-negotiable term has no yellow-approvable middle ground; a redline quality failure (`interference_detected`) forces `escalated` regardless of zone. On any non-`auto_applied` decision, the gate now creates one `playbook_exception` request row per `(rule_key, clause_id)` among the worst-zone flags, reusing the already-resolved approver role/SLA/required-info rather than re-querying per flag; when no approver resolves, the row is created with `status='unassigned'` and a null role instead of a fabricated placeholder.
- **Version pinning**: `review_run.playbook_version_ids` is populated from `routing.resolve()`'s real `ResolveResponse.pinned_version_ids` — actual published version IDs. `review_run` now also carries `analysis_run_id`/`contract_version_id`, linking the gate decision back to the specific analysis run it acted on.
- **Playbook resolution** (`app/services/playbook/routing.py::resolve()`): a real base+agreement+overlay merge by precedence. A rule whose `applies_when` key is absent from the contract's context is now **kept, with a recorded notice** (`ResolveResponse.context_notices`), rather than silently dropped — only a present-but-mismatched key still excludes the rule. An overlay that would replace a stricter base/agreement rule on the same `rule_key` is now compared axis-by-axis (red-line count, `negotiable`, `required`, `default_zone` rank, parameter limits) and tightened where the overlay would otherwise be looser, with the merge logged.
- **Redline idempotency**: regenerating redlines for a contract clears any prior redline for the same `(analysis_run_id, flag_id)` before inserting, scoped to the current run — calling the endpoint twice yields one redline per flag, never duplicates, and decision events are never deleted.
- **LLM gateway**: unchanged structurally (single abstraction, errors surfaced on refusal/malformed output), now with per-task temperature control and resilient batch handling as described in §1.9.
- **S9 Analytics**: `v_portfolio_risk` now drives from `contract` with LEFT JOINs to each contract's current completed run, reports `max_zone` and red/yellow counts sourced from `flag.zone` (not a separate ad-hoc severity weighting), and aligns its weights with `scoring.py`'s real formula; a new `v_rule_usage` view rolls up flags/decision-events/exceptions by rule key, rung, and version.

---

## 3. Data model — current columns and migration history

### `flag`

Carries the original baseline columns plus the phase-4 set (`rule_key`, `position_id`, `red_line_id`, `zone`, `parameter_values`), all populated on every `analyze()` call, plus the run-table generation added by this project: `analysis_run_id` (NOT NULL, CASCADE), `contract_version_id`, `clause_key`, `playbook_version_id`, `clause_type`, `approver_role_id`, `needs_review`, `non_negotiable`, `needs_judgment`, `dedup_key`. `zone` is NOT NULL with a CHECK against the valid zone set. A unique index on `(analysis_run_id, clause_key, rule_key, red_line_id)` prevents duplicate findings within a run. Indexes exist on `(analysis_run_id, zone)`, `(contract_id, zone)`, `rule_key`, `(playbook_version_id, rule_key)`, `position_id`, and `red_line_id`.

### `risk_score`

Carries `score` (always `v2`-normalised `[0,1]`), `max_clause_severity`, `weights_version` (always `"v2"`), `max_zone`, plus `analysis_run_id` (NOT NULL, UNIQUE), `red_count`, and `yellow_count`.

### `analysis_run` (new)

One row per `analyze()` call: `id`, `contract_id`, `contract_version_id`, `review_run_id`, `playbook_version_ids`, `prompt_version`, `model`, `weights_version`, `status` (`running`/`completed`/`failed`), `input_hash`, `is_current`, `started_at`, `completed_at`. Partial unique indexes enforce at most one `running` and one `is_current` run per contract. This table is what replaced the old delete-then-insert rerun strategy and gives Contract Analysis full history preservation.

### `playbook_exception`

Gained `flag_id` (FK), `requested_by`, `sla_due_at`, `required_info`; `approver_role_id`/`approved_by`/`approved_at` are now nullable, since a freshly-created request has nothing agreed or approved yet — the previous `approved_by="pending"` string placeholder has been removed.

### Migration chain (relevant segment, current head)

Migrations run through `019_doc_proc_drop_legacy_columns.py` (Document Processing's own chain) and then this project's own three migrations, applied in order on top of that real head (not the `013` the original audit assumed, which predates the Playbook and Document Processing merges): `020_analysis_run.py` (the new table and nullable columns, with a backfill of one synthetic completed run per contract that already had flags/risk, and `flag.zone` backfilled from severity where null), `021_analysis_run_constraints.py` (the NOT NULL/CHECK/unique/index tightening described in §3, plus the `v_portfolio_risk`/`v_rule_usage` view rewrite), `022_playbook_exception_requests.py` (the exception-model nullability and new columns above). Every migration has a working `downgrade()`, verified offline via `alembic upgrade head --sql`; none has been applied to any database by this project, per its own working agreement.

### API schemas and routes

`AnalysisResult` gained `assessments`, `needs_review`, `needs_review_reasons`, `assumptions` (all optional/additive). `GET /analysis/{contract_id}/flags` now accepts `zone` and `rule_key` query parameters (validated against the real zone set), with all filtering pushed to SQL via `analysis_repo.get_flags_for_contract` rather than fetched-then-filtered in Python, and no longer fetches the risk score for a flags-only request.

---

## 4. Prompt economy

A measurement pass against the 12 synthetic halcyon seed contracts found every one of them exceeded the 60,000-character single-call prompt budget (ranging 90,600–236,200 characters), with rule text averaging 76% of prompt content across the corpus — confirming the prompt-economy work was worth doing, not merely theoretical. Two changes landed as a result: a deterministic candidate-rule pre-filter (keyword/unit signal, no embeddings or model calls) that narrows which rules are even offered to the model per clause, and rendering each distinct rule once per batch in a shared "Rules" section referenced by key, rather than repeating full rule text per clause. The response contract to the model is unchanged by either change. A follow-on review found the existing system-prompt cache marker is *not* a no-op (both prompts measure ~1,100 tokens, above the model's minimum cacheable prefix), and found that layering "an omitted rule means compliant" on top of the completeness/`not_assessed` safety net already built would create two contradictory interpretations of the same signal — so that half of the optional output-size work was deliberately left undone.

---

## 5. Leave alone (reviewed and found sound)

The model never assigns a zone; the five-step ladder with inclusive boundaries and fail-safe-to-red on an unset `default_zone`; worse-of reconciliation between a parameter breach and a matched fallback; `rule_key`/position allowlisting in Layer 2 against hallucinated values; the gate's three outcomes, `block` red-line override, and quality-failure escalation; the paper-origin prompt split; `rule_matcher.match_clauses_to_rules`'s family-aware shape; `routing.resolve()`'s determinism; the Layer 1 offset invariant (verified sound against Document Processing's segmentation).

---

## 6. Deviations & gaps still worth tracking

- **`flag.clause_type`** remains folded into the `detail` JSONB rather than a first-class column — a deliberate, documented shape choice; worth confirming nothing downstream (analytics, UI) actually needs it queryable outside that JSON.
- **The dev-only LLM bypass** (`gateway.py`, gated by `settings.llm_file_queue_bypass`, default off) is still present and untouched — its removal is an explicit owner decision, not made by this project.
- **`services/redline/stance.py::queue_clauses`** still collapses to one representative flag per clause before the rule lookup runs, so a clause carrying flags from two different rules still only ever sends one redline to generation today — the rule lookup itself is correct (keyed on `flag.rule_key`), but `stance.py` upstream of it is not owned by any task in this project and remains a real, open gap.
- **A table-sort `SAWarning`** surfaced during this project: `analysis_run` and `review_run` each hold a nullable FK to the other, which SQLAlchemy's metadata sorter cannot currently resolve into a strict order. It is a warning today, not a failure, but is worth a look before a future SQLAlchemy upgrade turns it into one.
- **`field_binding._evidence_within_clause` (5.2) has a latent gap found while verifying 5.1's parent/child text relationship, not fixed here (out of scope for this task):** it returns `field.clause_id == clause.id` as soon as `field.clause_id` is set, without ever falling through to the char-offset check. If Document Processing's field extraction ever attributes a field's evidence to a level>=2 child clause's id rather than its level-1 parent's, that field would never bind to the parent — even though its offsets may genuinely fall inside the parent's range (confirmed: a level-1 clause's text contains all its descendants' text). Worth checking which `clause_id` DP's `map_fields` actually records before relying on this path for a multi-level clause.

---

## 7. Stage 5/6 cross-stream items — status after this project

Document Processing's own overhaul (merged as PR #3) landed most of what Stage 5 originally called "blocked": `clause.type_source`, `clause.level`, `clause.clause_key`, `clause.parent_id`, and a `contract_field` model all now exist, and the old `clause_types.py` heading-synonym classifier has been replaced by `document_processing/clause_typing.py`. That unblocked the Stage 5 S2-side tasks, and — unlike an earlier draft of this document — **this project went on to implement all of them**: `clause.issue_keys` mutation removed, and 5.1's compound-family matching completed (see below); ingest-warning-driven `needs_review` reasons (5.3); party-role derivation from `contract_party.role_label` (5.4); `clause_key`/`text_sha256` on flags (5.5); and the reprocess-endpoint `RiskScore` fix (5.6). Field-first parameter evaluation (5.2) was also implemented, in `field_binding.py` — see the caveat below.

**Correction: 5.1 was never actually blocked on a `secondary_families` column.** An earlier pass through this project reported it that way, but the plan's premise was stale: Document Processing's `clause_typing.type_clause` doesn't add a new column at all — it repurposes the existing `clause.issue_keys` JSONB column (originally meant for task 1.3's issue-level keys) to hold a compound heading's *secondary clause-family* keys instead. A clause titled "Governing Law and Disputes" gets `clause_type="governing_law"`, `issue_keys=["dispute_resolution"]` — confirmed against the real seeded `clause_family.synonyms` data, not a hand-built fixture. 5.1 is now fully implemented: `rule_matcher.match_clauses_to_rules` and `layer1_structural`'s missing-clause and red-line checks all match a clause's primary `clause_type` *and* any secondary family on `issue_keys`, deduped by `rule_key`. The missing-clause check additionally counts a family present if it shows up anywhere at any clause level (`service._descendant_families_by_top_clause` folds a level>=2 descendant's own type onto its level-1 ancestor for the same reason — a level-1 clause's `.text` was confirmed, against real segmenter output, to already contain every descendant's text verbatim, so a descendant's family is matched against the ancestor's text the same way a secondary `issue_keys` family is). In practice this descendant path is currently a no-op on real ingest output, since Document Processing never gives a level>=2 draft its own title, so it always inherits its parent's exact type — the mechanism is still correctly in place for if that changes. A new `MATCHING_VERSION` constant is folded into `service._compute_input_hash` so a run completed under the old, narrower matching logic is never served back from cache after this fix.

`RuleDependency` is **no longer blocked**: migration `024_rule_dependency_machine_readable.py` added structured `trigger`/`requirement` JSON columns alongside the existing free-text `relation`/`note`, and the Stage 6 dependency post-pass is implemented in `app/services/contract_analysis/dependencies.py`. **Caveat (`pending_fixes.md` #1):** the real playbook seed/authoring pipeline (`seed/playbooks/models.py`, `load.py`) doesn't yet have a way to set `field_key`, `trigger`, or `requirement` on a real rule — both this feature and 5.2's field-first evaluation are correct and unit-tested, but currently exercise only their own fallback defaults against the real halcyon seed corpus, not the new logic. See `pending_fixes.md` for the fix.
