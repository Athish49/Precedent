# Contract Analysis (S2) — Plan

**Date:** 2026-11-17
**Status:** plan only. No code has been changed. Next document: `contract_analysis_implementation.md` (step-by-step tasks).

This document has two parts.

| Part | Question it answers | Item IDs |
|---|---|---|
| **A. Audit and fixes** | What is weak in Contract Analysis today, and how do we fix it with deterministic code first? | P1-A…P1-H, P2-A…P2-O, P3 |
| **B. Integration** | How must Contract Analysis change to plug into the new Playbook and Document Processing plans, and what can it now do better? | C1…C11 (collisions), N1…N16 (new work), §B4 data model, §B5 upstream adjustments |

Part B builds on Part A. Where an item exists in both, Part B says "extends P-x". Section references inside Part B (`§B4`) refer to Part B. Part A's own section numbers (`## 3`, etc.) are unchanged below.

Sources: four code audits (Layer 1, Layer 2, evaluator/scoring/gate, service/API/persistence), three integration analyses against `playbook_plan.md`, `playbook_implementation.md`, `document_processing_plan.md`, `document_processing_implementation.md`, and `contract_analysis_status.md`. Principles: deterministic code first, LLM only where judgment is needed, no local ML models or heavy dependencies (free-tier deploy), do not touch what already works.

---

# Part A — Audit and fixes


**Date:** 2026-11-17
**Basis:** four read-only audits (Layer 1, Layer 2, evaluator/scoring/gate, service/API/persistence) run against the working tree. Several items were reproduced with scripts. Nothing has been edited.
**Principles:** deterministic code first, LLM only where judgment is needed, no local ML models or heavy dependencies (free-tier deploy). Items already working are listed at the end and are not to be touched.

### 0. Correction to `contract_analysis_status.md`

The status doc says the three-zone gate, evaluator and phase-4 columns were merged in `db562d7` on 2026-08-26. Git does not support that:

- `evaluator.py` and migrations 010–013 are **untracked**.
- `gate.py`, `service.py`, `scoring.py`, `layer1_structural.py`, `layer2_content.py`, `rule_matcher.py`, `review_pipeline.py` and `redlines.py` are **modified but uncommitted**.
- `gate.py` at `db562d7` contains no mention of zones.
- Migration 012 is applied in the live DB.

So the phase-4 code exists and works locally, but it is not in history. **No commits are made during this project.** The owner reviews and commits everything manually at the end. Implementation task 0.1 takes a reference snapshot outside git instead, so changes can still be compared.

### 1. Verdict

The architecture is sound: the model extracts, code assigns zones, and the gate keys off the worst zone. The weaknesses are at the seams and in input handling, and several of them make the system fail open (a contract looks safer than it is) or fail loud with false red flags. Nothing here needs a rewrite.

### 2. Priority 1 — correctness defects

#### P1-A. Clause families that S1 never produces → false red "missing" (Layer 1) — CRITICAL
- `document_processing/clause_types.py` emits 20 types. Playbooks require `breach_notification`, `data_transfers`, `non_solicitation`, `publicity`, `security`, `subprocessors`. Every contract gets false red "missing" flags for these, and Layer 2 never sees those rules.
- Compound headings ("Indemnification by Vendor", "Limitation of Liability and Indemnification") fall to `other`.
- **Fix:** add synonyms for the six families. Add a deterministic token-containment pass (normalise heading, longest synonym phrase on word boundaries) before the fuzzy match. In `_check_missing`, downgrade to a medium "no_classified_clause" flag instead of red when unclassified (`other`) clauses exist.
- Needs a decision: should S1 remain the owner of classification, with this fix landing in the document-processing pillar? (It is the same file the previous review covered.)

#### P1-B. Numeric parsing is unit-blind and sign-blind (Layer 2) — HIGH, fail-open
- `_parse_parameter_value` (`layer2_content.py:348-375`) takes the first number and drops the unit. "18 months" and "2 years" are read as 18 and 2 days, which come out green. "$2M" becomes 2. "Net-30" becomes -30, which is green under `lower_is_better`. "10-15 days" takes 10.
- **Fix, no LLM:** parse number plus unit. Convert day/week/month/year to days. Handle k/M/million/billion. Allow a sign only at a token start. For ranges use the worst-case end. If a unit is present and cannot be converted, return None, which already fails safe to red.
- **Better, cheaper extraction:** for number/percent/duration/currency parameters, regex-extract candidates from the clause first and use the LLM only for enum, boolean and ambiguous cases. This also cuts output tokens.
- Verify the parsed number actually appears in the model's quote or the clause text; otherwise treat it as None.

#### P1-C. Unknown zone/severity and ungoverned flags are invisible to the gate — HIGH, fail-open
- An unknown zone (`amber`, `none`) ranks 0 in `max_zone_for_flags`, so `max_zone` is None and the gate returns `auto_applied`.
- Free-standing LLM flags (`high_risk`, `vague`, `inconsistent`) are created with `zone=None`, so a contract whose only finding is a high-severity ungoverned flag is auto-applied.
- **Fix:** treat any non-None zone outside {green, yellow, red} as red, and coerce at the evaluator source. Assign a zone to free-standing flags from severity (high→red, medium→yellow), or have the gate treat zone-None high-severity flags as red.

#### P1-D. Silent drops and all-or-nothing failure in Layer 2 — HIGH
- `_to_flags` never checks that every submitted clause and every offered rule key came back. An omitted item reads as compliant.
- One failed or refused batch item raises `LLMError` and discards the other batches. There are no retries, and batch polling has no timeout or expired-status handling.
- The Message Batches API (up to 24h) is used for a synchronous pipeline whenever the prompt exceeds 60k chars.
- **Fix:** after parsing, compute missing clause ids and (clause, rule_key) pairs, re-ask only those once, then persist a "needs_review" flag instead of dropping them. Return per-item errors from `call_batch`. Replace batch use in the request path with a small thread pool of `call_structured` calls; keep `call_batch` for offline jobs. Add a polling deadline.

#### P1-E. Redlines and decision events use the wrong rule — HIGH
- `review_pipeline.py:57,75` and `redlines.py:64,74` use `rules.get(clause.clause_type)`, which keeps only the first rule per type. A flag under `limitation_of_liability.consequential_damages_exclusion` produces a redline built from `cap_amount`, and the decision event is written with the wrong `rule_key`/`position_id`. This poisons NMS and exception tracking.
- **Fix:** look up by `flag.rule_key` using `{r.rule_key: r}`; fall back to the shim only when `rule_key` is None. Consider one redline flag per (clause, rule_key) instead of one per clause.

#### P1-F. Layer 1 uses the lossy shim and skips whole scopes — HIGH
- The one-rule-per-type shim drops three DPA phrase red lines entirely and skips the missing check for SaaS MSA `indemnification`/`intellectual_property` and DPA `security` where the surviving rule is optional.
- `service.py:46` never passes playbook-scope or global red lines, so that code in `layer1_structural.py` is dead.
- **Fix:** give `run_layer1` the full `resolved.rules` list, group by clause family, and evaluate red lines for every rule. Missing check: flag the family if any rule in it is required. Fetch and pass playbook-scope and global red lines.
- P1-E and P1-F are one change: finish the clause↔rule unification so Layer 1, Layer 2 and the redline generator all use the same family-aware shape.

#### P1-G. Concurrent reruns duplicate flags — HIGH
- Two simultaneous `POST /analysis/{id}` calls both delete, then both insert. Result: duplicate flags and two `risk_score` rows.
- **Fix:** `SELECT ... FOR UPDATE` on the contract row, or `pg_advisory_xact_lock`, before the delete. Add a unique index on `risk_score(contract_id)`.

#### P1-H. Regex denial of service (Layer 1) — HIGH
- User-supplied regex has no timeout. `(a+)+$` against 28 `a`s plus `!` took 19 s.
- **Fix:** reject nested quantifiers and alternation-under-quantifier at save and compile time, cap pattern length (~200) and scanned text (~20k chars), and validate flag letters.

### 3. Priority 2 — quality and robustness

| ID | Issue | Fix |
|---|---|---|
| P2-A | Negation guard suppresses real violations ("not later than", "no less than", "without limitation"; headings like "No Waiver" inside the 60-char window; `;` and newlines don't end the scope) | Blank benign idioms before the search; add `;` and newline as sentence boundaries; extend the word list (`cannot`, `n't`, `none`, `nor`); shorten window or stop at comma |
| P2-B | Phrase matching misses curly quotes, double spaces, line breaks inside phrases | Pattern from `r"\s+".join(map(re.escape, phrase.split()))`; 1:1 `str.translate` for quotes so offsets hold; add `\b` edges |
| P2-C | Only the first matched semantic red line is reported; a later `block` is never seen by the gate | Prefer a `block` action, then the first remaining one |
| P2-D | A clause with all-green parameters but no labelled position becomes a `default_zone` deviation | If all extracted parameters are green and no red line fired, return no finding |
| P2-E | Double counting: one flag per regex match, plus an overlapping Layer 2 flag | De-duplicate in `score_flags` by (clause_id, rule_key, red_line_id), max severity |
| P2-F | Non-numeric limit with a numeric value raises `TypeError` and aborts the analysis | Wrap comparisons; return red |
| P2-G | `set_membership`/`exact` are case-sensitive | Normalise strings |
| P2-H | `temperature` not pinned; zones can flip between reruns | Set `temperature=0` for `clause_analysis` |
| P2-I | Quotes matched by exact find only; invented quote and whitespace mismatch look the same; a `triggered:true` red line with no verifiable quote still goes red | Normalise whitespace and quotes, add a difflib fallback, log quote-miss rate; mark unverifiable red lines for review |
| P2-J | `review_run_id` is always NULL on flags and redlines | Create the review run first and pass its id through, or drop the column |
| P2-K | `GET /flags` filters in Python; no `zone`/`rule_key` filters | Push filters to `analysis_repo`; drop the pointless risk-score fetch |
| P2-L | Schema: no CHECK on `zone`; no indexes on `rule_key`, `(contract_id, zone)`, `position_id`, `red_line_id`; `clause_id`/`review_run_id` have no FK; new FKs have no ON DELETE | Delivered as the S2 migrations in implementation tasks 4.1 and 4.5 (numbers allocated from the real alembic head at that time): backfill `zone`, add CHECK and indexes, add FKs with sensible ON DELETE. The `clause_id` foreign keys are **not** added by S2: Document Processing migration A owns them |
| P2-M | `v_portfolio_risk` ignores `zone`/`max_zone`, uses its own 3/2/1 weights, and drops flag-less contracts from averages | Drive from `contract` with LEFT JOINs; add red/yellow counts and `max_zone` |
| P2-N | Redline generation is not idempotent; repeats add duplicates | Clear or upsert prior redlines per contract |
| P2-O | Rerun repays the full LLM cost | Cache on a hash of clause text + resolved rule ids/versions + paper_origin + prompt version + model |

### 4. Priority 3 — optional, do only if measured

- **Score discrimination:** with 60 rules, one red flag scores 0.017. The gate ignores the score, so this only affects reporting. Prefer reporting `max_zone` plus red/yellow counts as the primary metrics; normalise over applicable rules only if the numeric score matters to analytics.
- **Output size:** allow the model to omit non-matching rules (safe default is "not matched"). Try the cheaper tier only after an eval shows parity.
- **Prompt cache:** the cached prefix is likely below the minimum cacheable length. Check before relying on it.
- Honour `context_overrides.preferred_value`, which the evaluator's docstring promises but never applies. Add a playbook-config check that limits are ordered correctly.
- Cross-clause issues under batching are inherently incomplete; accept and document.
- Clean up stale comments and the status doc/PRD; remove the dev LLM bypass before production.

### 5. Sequencing

The order of work, the parallel waves and the file-conflict rules are defined in `contract_analysis_implementation.md` (§2 and the task list), which supersedes any ordering suggested elsewhere in this document. Part A items map to tasks as follows (a complete item-to-task table is at the end of that document).

Where Part B's run table (§B4) supersedes a Part A item (P1-G, P2-J, P2-N, P2-O, and the schema part of P2-L), the implementation delivers the Part B form. P1-G also gets an interim advisory-lock fix (task 1.12) so it is not left open until the run table lands. P1-A is split: the S2 side (grade `missing` by evidence, task 2.5) is implemented here, and the clause-family and heading-typing side belongs to the Playbook and Document Processing streams (cross-stream item X1).

### 6. Tests to add (none of the issues above are covered today)

Unit conversion and sign parsing; unknown zone → red; ungoverned flag → gate; missing clause/rule in model output; partial batch failure; multi-rule clause redline lookup; shim vs family-aware Layer 1 on the seed playbooks; ReDoS pattern rejection; negation idioms; curly-quote phrase; concurrent analyze.

### 7. Leave alone (audited and sound)

The model never assigns a zone; the 5-step ladder, inclusive boundaries and fail-safe-to-red on None; worse-of reconciliation; rule_key and position allowlists in Layer 2; offsets computed in code (the S1 slicing invariant was verified, so the status doc's open question on this is closed); `max_zone_for_flags` ordering; the gate's three outcomes, block red-line override and quality escalation; the paper-origin prompt split; replace-on-rerun inside a single transaction (only the lock is missing); `rule_matcher.match_clauses_to_rules`; `resolve()` determinism.

### Caveats

- The evaluator/gate agent's pytest run hung (likely needs a DB), so test results for those suites were not collected.
- The nullable-`zone` handling in `max_zone_for_flags` and a `zone IS NULL` row count were not verified against the DB.
- Layer 1 shim findings come from simulating against the seed YAML, not a live playbook.


---

# Part B — Integration with the Playbook and Document Processing plans


**Date:** 2026-11-17
**Builds on:** Part A (audit fixes P1-A…P2-O, referenced below by those IDs).
**Basis:** three read-only analyses against `playbook_plan.md`, `playbook_implementation.md`, `document_processing_plan.md`, `document_processing_implementation.md` and the current code. Nothing has been edited. Findings are from reading plans and code; none were executed.

### 1. Mental model: how the three pillars connect

```
 S1 Document Processing (planned)                 S6 Playbook (planned)
 Extend Parse+Extract → canonical text            clause_family / clause_issue
 sections.py → clause (level 1/2, clause_key,     playbook (base/agreement/overlay) → versions
   type_source, issue_keys, preamble/signature)   playbook_rule (negotiable, needs_human_judgment,
 contract_field (value, evidence, confidence)       default_zone, applies_when, risk_weight 1-10)
 contract_metadata, contract_party(role), ingest_run rule_position (ladder, conditions, approver)
        │                                           rule_parameter, red_line, objection,
        │                                           dependency, test_case
        │                                           approver_role, escalation_policy
        └──────────────┬───────────────────────────┘
                       ▼
              S2 Contract Analysis
   Layer 1 (deterministic)  →  Layer 2 (LLM extraction)  →  evaluator (zone)  →  scoring
                       │
                       ▼
   flag / risk_score → gate (approver, SLA) → redline → decision_event / playbook_exception → analytics + playbook feedback
```

Main conclusion: S2 already consumes most of the new shape (rule_key, zone, position, red-line ids, version pinning, three-zone gate). The work is (a) closing seams so S2 uses the **remaining** upstream data, (b) fixing places where the planned upstream shape would **break** S2, and (c) adding a few deterministic mechanisms that the richer data makes possible. No rewrite is needed.

### 2. Collisions: planned upstream shape vs current S2

| # | Conflict | Where | Resolution |
|---|---|---|---|
| C1 | **`clause.issue_keys` has two writers.** `service.py:54-55` overwrites it with rule issue keys today (playbook impl 4.4), and this plan removes that write in implementation task 5.1, while document processing writes compound-family keys into the same column (DP 5.4). S2 would destroy S1's data and break DP invariant 9 (clause rows immutable once ready) | `service.py` | S1 gets a separate `secondary_families` column. S2 never writes clause rows; issue matches go on the flag (or a side table) |
| C2 | **No status guard.** `analyze()` runs on contracts with zero clauses (or, once the async ingest exists, `failed` ones), producing false reds, then sets `analyzed`. It can also downgrade `redlined`/`executed`. Note: today the contract status check allows only `processing`, `analyzed`, `redlined`, `executed`, and synchronous ingest leaves new contracts in `processing`, so the guard must not reject `processing` until Document Processing introduces `ready`/`failed` | `service.py:25-34,103` | 409 `contract_not_ready` unless status ∈ {ready, analyzed}; never regress later statuses; record the `contract_version_id` analysed |
| C3 | **Preamble / signature_block go to the LLM** as ungoverned clauses → false `vague`/`high_risk` flags | `rule_matcher.py:43`, `layer2_content.py:193-200` | Exclude both from LLM units and inconsistency candidates; keep preamble for global phrase red lines; never raise `missing` for them |
| C4 | **Compound clauses break at three points:** rule matching (family only), Layer 1 missing check, and the redline lookup `rules.get(clause.clause_type)` (builds the NMS pattern under the wrong family) | `rule_matcher.py:41-44`, `layer1:202/251`, `review_pipeline.py:75-88`, `redlines.py:74` | Match rules for `clause_type ∪ secondary_families` (and child-level types), dedupe by `rule_key`; look up by `flag.rule_key`. Extends P1-E/F |
| C5 | **Markdown tables in clause text.** "No." in a table header suppresses a red-line match; `[.!?]` treats "6.1", "2." and "$1.5M" as sentence ends; a model quote that omits pipes fails the exact search | `layer1:46-49`, `layer2:515-525` | Build a length-preserving matching view of clause text (pipes and separator rows → spaces, curly quotes folded) used by Layer 1 and `_locate_quote`. Extends P2-A/B/I |
| C6 | **Reprocess orphans flags.** `flag.clause_id` is `SET NULL`, and null-clause flags look identical to `missing` flags (skipped by the redline loop) | DP impl 1.1.5, `review_pipeline.py:69` | Define `reprocess?force=true` as: delete flags, redlines, risk_score; reset status. Migration A must clear `flag.clause_id`/`redline.clause_id` before adding the FKs |
| C7 | **Migration numbering and ownership.** Both other plans say "head is 009" or "check heads" (stale; head is 013). Both DP migration A and our 014 add `fk_flag_clause`/`fk_redline_clause`; the second fails. A `zone` CHECK fails on legacy rows with NULL zone | all three plans | One head chain: playbook → DP A → DP B → S2 014a → S2 014b → DP C. DP A owns the clause FKs. 014 backfills `zone` from severity first, then NOT NULL, then CHECK |
| C8 | **Cascade deletes.** Playbook cascade removes rules while `flag.matched_rule_id` has no FK (dangles) and `decision_event.rule_id`/`playbook_exception.rule_id` block the delete. Contract cascade would take `decision_event` history with it. `playbook_exception.rule_id` and `approver_role_id` are NOT NULL but the S2/redline code uses `approved_by="pending"` and can lack an approver | playbook plan, DP plan, `operations.py` | Block deletion of playbooks/versions referenced by any flag, exception or decision_event (409); `decision_event.contract_id` deliberately SET NULL; make `approved_by`/`approved_at` nullable; snapshot `rule_key` and version onto S2 rows |
| C9 | **Fail-open on unknown context.** `routing.matches()` drops a rule whose `applies_when` key is absent from `contract.context` (`routing.py:78`), silently weakening the review; position `conditions` vanish the same way when context is `{}` | `routing.py` | Keep the rule and emit a "context missing" notice in `ResolveResponse`; check context completeness at pipeline start |
| C10 | **Exhibits after the signature page** would never be analysed because `signature_block` is defined as running to the end of the document (DP 5.3.4). DPA security exhibits and schedules are typically there | DP plan | Add `exhibit`/`schedule` families and bound `signature_block`. This is a change to the document-processing plan |
| C11 | **Silent defaults for party role and playbook choice.** `party_role` defaults to "vendor" and counterparty to "", flipping every direction-sensitive rule | `service.py:31-32`, `review_pipeline.py:41/51`, `redlines.py:52/60` | Derive `party_role` from the own party's `role_label` (supplier→vendor, customer/client→customer); no silent default; return an `assumptions` list |

### 3. New and changed S2 work (adds to the audit plan)

#### Tier A — fail-open or blocking; do with or before the audit P1 items

- **N1. Status/version guard** (C2). Small, high value.
- **N2. S2 stops mutating clause rows; `issue_keys` ownership split** (C1).
- **N3. Family-aware matching including secondary families and child sections; redline lookup by `flag.rule_key`** (C4; folds into P1-E/F).
- **N4. Skip preamble/signature_block for the LLM; grade `missing` by evidence** (C3, extends P1-A). Rule: `missing` is red only when no clause with `type_source='none'` exists and no ingest warning names an unanchored section of that family; otherwise yellow `unverified_missing`. `dictionary`-typed clauses count as present. **Staged:** until Document Processing provides `type_source` and structured warnings, the same rule is applied using clauses typed `other` plus a token-containment match on the family name (implementation task 2.5, with a hook for the later inputs in task 5.3).
- **N5. Evaluator completeness.**
  - `parameter`-type red lines are evaluated (today Layer 1 skips them at `layer1:54`/`138`, and Layer 2 only handles `semantic`). The playbook's own authoring standard prefers `parameter` red lines, so without this most would never fire.
  - `negotiable=false` → a deviation is red regardless of `default_zone`, tagged `non_negotiable`; no concessions in redlines; yellow approvers cannot clear it.
  - `needs_human_judgment` → never a silent "no finding"; floor the zone at yellow, copy `judgment_note` to the flag, skip the auto-redline.
  - Position `conditions` enforced in evaluation, not only in redlines (`ladder.py:72`): a matched fallback whose conditions fail the deal context becomes `max(rung zone, default_zone)` with reason "rung not permitted for <context>". The prompt still shows all rungs but tags disallowed ones.
  - Required rule whose issue is absent from a present clause → `missing` (add `addressed: bool` to the extraction schema; today `match_kind` has no "not addressed").
- **N6. Fail-closed context handling** (C9) and context-completeness check at pipeline start.
- **N7. Deterministic parameter path.** Bind a rule parameter to a registry field (`rule_parameter.field_key` plus a unit-transform table). If the `contract_field` value in force has evidence inside a clause of the rule's family, use it as `parameter_values` with its quote and offsets and omit that parameter from the prompt. If confidence is low, still ask the model; on mismatch take the worse zone and mark `needs_review`. Do the audit's unit-aware regex extraction (P1-B) in the same change. This also gives user corrections to fields (`source='user'`) an immediate effect, and an edit should mark the analysis stale.

#### Tier B — quality and reuse

- **N8. Per-rule assessments** (all rules, including compliant ones): `rule_key, addressed, matched_position (kind, rung), params, zone, rule/version`. Persist as JSONB or a small table. It feeds the dependency pass, test harness, analytics and decision events (today only the deciding parameter is kept).
- **N9. Deterministic dependency post-pass over N8.** `requires` (A conceded, B red or missing → yellow `dependency` flag naming both), `conflicts_with` (both conceded → flag), `trade_against` (attach B's `give_get` to A's flag). Needs the machine-readable dependency shape in §B5.
- **N10. Test cases as the S2 evaluation harness.**
  - Deterministic runner, no LLM: Layer 1 phrase/regex red lines including `is_trap` negation cases, missing cases, the evaluator driven by an oracle extraction, numeric cases via the unit-aware extractor.
  - Everything else via the replay fake gateway: record model output once per (case, prompt version) and assert zone/rung/red-line key.
  - Optional live-eval mode on a sampled subset to track accuracy per prompt or model change.
  - The 95% publish gate gets per-category floors (100% on traps and red-line cases) so negation failures cannot hide in the average.
- **N11. Prompt economy** (at ~130 rules the 60k-char limit is routinely hit, pushing Layer 2 onto the slow batch path): define each rule once per batch and reference it by key from clauses; add a deterministic per-rule pre-filter (keywords and regex from `detection_hints`/parameter patterns) so a clause is offered only candidate rules; gate `semantic` red lines behind that pre-filter; cap them at ≤2 per rule in authoring. Run splits through `call_structured` (audit P1-D).
- **N12. Provenance on every flag:** `playbook_version_id`, `contract_version_id`, `clause_key`, `clause_type`, `approver_role_id`, `needs_review`, plus `non_negotiable`/judgment marks. Key the Layer 2 cache on `text_sha256` + rule versions + paper_origin + prompt + model (extends P2-O).
- **N13. `needs_review` confidence** on `AnalysisResult`, derived from ingest warnings (`section_not_anchored`, `low_anchor_rate`, `own_org_not_found`, dropped fields) and a low-confidence extracted contract type.
- **N14. Overlay safety:** a stricter-or-equal guard when an overlay overrides a baseline rule by `rule_key` (today a looser overlay silently wins). Enforce at publish as well as authoring.
- **N15. Approval requests persisted deterministically.** The gate already computes approver, SLA and required info but stores them only in `review_run.gate_reason`. Persist one request per (rule_key, clause) for the worst-zone flags, with `approver_role_id`, `sla_due_at`, `required_info`, `status='requested'`, `flag_id`, `review_run_id`. If no approver is configured, still create it with a NULL role and an `unassigned` status shown in the UI. Fix the `playbook_exception` placeholders (C8). S2 should derive the nearest covering rung for a yellow parameter breach so `position_id` and approver are set; otherwise the matrix lookup is blind.
- **N16. Exception reuse (opt-in).** If an approved, unexpired `playbook_exception` exists for the same counterparty and `rule_key` (same rung or limits), annotate the yellow flag "pre-approved, exception <id>". Never downgrade a red or a `block` line; key on `rule_key` so it survives version upgrades.

#### Tier C — nice to have

- Scoring guidance (clamp `risk_weight` to 1–10, report zone counts as the primary metric, since one red weight-10 flag on ~70 applicable rules scores ≈0.02); `v_rule_usage` view (flags × decision_event × exception by `rule_key`, rung, version) after P1-E, because decision events currently carry the wrong rule key.

### 4. S2-owned data model changes

Replace delete-then-insert on rerun with a run table. This also covers audit P1-G (concurrency), P2-J (`review_run_id`) and the rerun cache key.

- **`analysis_run`** (new): `id`, `contract_id` (CASCADE), `contract_version_id`, `review_run_id` (SET NULL), `playbook_version_ids`, `prompt_version`, `model`, `weights_version`, `status` (running/completed/failed), `input_hash`, `is_current`, `started_at`, `completed_at`. Partial unique indexes: one `running` and one `is_current` per contract.
- **`flag`** gains: `analysis_run_id` (NOT NULL, CASCADE), `contract_version_id`, `clause_key`, `clause_id` (FK SET NULL, owned by DP migration A), `playbook_version_id` (RESTRICT), `matched_rule_id` (FK SET NULL), `clause_type`, `approver_role_id`, `needs_review`, `dedup_key`; `zone` NOT NULL with CHECK. Unique on (`analysis_run_id`, `clause_key`, `rule_key`, `red_line_id`) (NULLS NOT DISTINCT). Indexes on `(analysis_run_id, zone)`, `(contract_id, zone)`, `rule_key`, `(playbook_version_id, rule_key)`, `position_id`, `red_line_id`.
- **`risk_score`**: `analysis_run_id` NOT NULL UNIQUE (replaces the contract-level uniqueness), drop the vestigial `clause_id`, add `red_count`, `yellow_count`.
- **`redline`**: `analysis_run_id`; `flag_id` a real FK so a rerun no longer orphans redlines (today `analyze()` deletes flags and leaves `redline.flag_id` dangling).
- **`review_run`**: `analysis_run_id`, `contract_version_id`; review_run remains the parent of the gate decision, analysis_run the parent of findings.
- **Views:** `v_portfolio_risk` drives from `contract` with LEFT JOINs to the current completed run, adds `max_zone` and red/yellow counts from `flag.zone` (not severity), and uses the same weights as scoring. `views.sql` is already schema-aware. Doc-processing migration C drops old `contract_metadata` columns that `v_contract_value` and `v_tabular_review` read; recreate those views in the same migration.

#### Migration sequence (one writer at a time)

1. No commits. Take a reference snapshot of the working tree (implementation task 0.1); the owner commits everything at the end. Migrations 010–013 are untracked today and stay as they are.
2. Playbook migrations (own `flag.rule_key`/`zone`/`position_id`, `playbook_version`).
3. DP migration A (clause columns, clause FKs; first clears `flag.clause_id`/`redline.clause_id`), then DP B.
4. **S2 014a:** create `analysis_run`; add new columns nullable; backfill `zone` from severity and one synthetic run per existing contract; de-duplicate `risk_score`.
5. **S2 014b:** NOT NULL, CHECKs, unique constraints, indexes, remaining FKs, and the views rewrite (same migration as the model change).
6. DP migration C, with its view recreation.
7. Every migration has a downgrade; run `alembic upgrade head --sql` before applying anything. No migration runs against the remote database without your go-ahead.

### 5. Adjustments to the upstream plans (to serve S2)

**Playbook plan**
1. Add `rule_position.parameter_values` (e.g. `{"cap_multiple_months": 18}`) so the rung can be derived deterministically from extracted numbers and cross-checked against the model's label; unlocks LLM-free numeric test cases.
2. Make `rule_dependency` machine-readable (`trigger` and `requirement` jsonb next to the note); `requires` and `conflicts_with` fail validation without one.
3. Publish lint: parameter `green_limit`/`yellow_limit` must agree with the rung ladder; `context_overrides` must stay at least as strict as the base.
4. One shape for `context_overrides` (a list of `{when, …}`); the playbook plan's §3.6 and §3.11 currently describe different shapes and the seed uses a third. Also needed: `context_overrides.preferred_value` is ignored by the evaluator today.
5. Add test-case outcomes `not_addressed` and a `context_missing` variant.
6. State resolve-time behaviour for absent `applies_when` keys (keep and warn).
7. Record that S2 must put `rule_key`, `position_id`, `matched_rule_id`, `playbook_version_id`, `clause_type` and the non-negotiable/judgment marks on the flag.

**Document processing plan**
1. Exhibits and schedules after the signature page (C10).
2. Structured ingest warnings `{code, section_number, family}`, persisting unanchored hints, so S2 can suppress `missing` for them (currently strings).
3. Playbook-aligned field keys and normalised enums: playbook parameters use `cap_multiple_months`, `governing_law_jurisdiction`, `late_fee_percent_per_month`, `data_destruction_days`, `audit_notice_days`, while the registry has `liability_cap_basis` and free-text `governing_law`. Add a test that every field key bound to a playbook parameter exists in the registry.
4. A `verified` confidence tier for numeric or enum values that are regex-derivable from their own quote (on the Light tier, `high` only means the quote was found).
5. Carry `clause_key` over on same-version reprocess when section number plus normalised title, or `text_sha256`, matches; otherwise flag history by `clause_key` is useless.
6. Persist `contract.party_role_source`.
7. State that S2 never writes clause rows.

### 6. Recommended order

See `contract_analysis_implementation.md` §2 (stages, waves, file-conflict table, migration ownership). That document is authoritative for ordering. In summary: baseline snapshot (no commits) → fail-open fixes that need no upstream work → playbook-field consumption → prompt economy (measure first) → run table, provenance and approvals → Document Processing integration (blocked until it lands) → test harness and dependency checks → docs and final verification.

### 7. Caveats

- Findings are from reading plans and code; no code was run and the DB was not queried for this part.
- Several items depend on upstream tables that do not exist yet (`contract_field`, `rule_position.conditions` in the DB, `analysis_run`), so they cannot be implemented or tested until those migrations land.
- Whether the live database is in `public` or `precedent` is still unverified.

## Deliberately deferred (not in the implementation plan)

Deterministic defined-term candidates from the Definitions section and preamble (to replace the title-case regex for inconsistency candidates); an informational flag when `contract_signatory` shows an unsigned or missing signature; a model-tier downgrade for extraction-only clauses (only after an eval shows parity). Redline rung filtering by deal context already exists in `services/redline/ladder.py`; only the evaluation-side enforcement (task 2.2) was missing.
