# Redline & Suggestion (S3) — Plan

**Date:** 2026-12-05
**Status:** plan only. No code has been changed. The next document is `redlining&suggestion_implementation.md`, which will hold the step-by-step tasks.

This document has three parts.

| Part | Question it answers | Item IDs |
|---|---|---|
| **A. Audit and fixes** | What is weak in Redline & Suggestion today, and how do we fix it deterministically first? | P1-A…P1-F, P2-A…P2-K, P3, X1…X7 |
| **B. Integration** | How must S3 plug into the overhauled Playbook (S6), Document Processing (S1) and Contract Analysis (S2), and what upstream data can it now consume? | C1…C10 (collisions), N1…N17 (new work, split P2 and P3), §B4 data model, U1…U12 (upstream asks) |
| **C. Root causes and fixes** | What are the root causes of the cross-stream blockers (X1, X2, X3, own-org) and the owner-decision items, and what is the right fix for each? | R1…R10 |

Part B builds on Part A. Where an item appears in both, Part B says "extends P-x". Part B also corrects Part A in places; those corrections have been applied to Part A directly and are marked *(corrected by Part B)*. Part C designs the fixes for the cross-stream blockers and the owner-decision items in depth; Parts A and B point to it where it supersedes them.

**Basis (Part A):**
- Four parallel audits, all read-only:
  1. S3 core service and API.
  2. Orchestration: review pipeline, gate and `review_run` lifecycle.
  3. Diff engine, Version Comparison, redline history, negotiation memory (NMS) views and the data model, including live DB introspection.
  4. Industry and state-of-the-art research.
- Each audit checked the claims in `redlining&suggestion_status.md` against the code. Several items were reproduced with scripts. The scripts are in the session scratchpad and are not part of the repo.

**Principles:**
- Deterministic code first. Use the LLM only where judgment is needed.
- No local ML models or heavy dependencies (the target is a free-tier deploy).
- Do not touch what already works. §6 lists what was verified as working.

**Basis (Part B):** three integration analyses, one per upstream pillar. Each read that pillar's plan and implementation documents (recovered from git: `c7d272b^` for Playbook and Document Processing, `ff3d25c^` for Contract Analysis) and checked them against the code at HEAD (migration 026), the seed playbooks and fixtures, and the live DB (read-only).

**Test baseline:** 176 S3-scope unit tests pass when run in alphabetical order. The ordering and integration-test problems are covered in §8.

---

# Part A — Audit and fixes

## 0. Corrections to `redlining&suggestion_status.md`

| Status doc says | Actually |
|---|---|
| `reconcile_alternatives` stops the model inventing positions. | Only when at least one fallback rung is offerable. When a rule matched but no rung survives (non-negotiable rule, rung conditions fail, or a context key is missing), `redline_generate.md:18` tells the model to "produce 2 or 3 alternative formulations of your own", and those become toggle rungs (C1). |
| The non-interference check is "real but dormant". | **It is live and it is broken.** Flag offsets are positions in the whole contract: `layer1_structural.py:676`, and `layer2_content.py:1368` (`clause.char_start + match.start`). `render.render()` compares them against diff offsets computed on `clause.text`, which start at 0 for each clause. The gate reads the result and forces `escalated`. The earlier verification run (`git show c7d272b^:playbook_verification.md`) recorded **77 of 111 redlines with `interference_detected`, and `quality_failure` on all 12 contracts**. That run is from Nov 18, before the S2 overhaul, so treat it as an indicative baseline only. It guessed "coarser spans" as the cause; the offset mismatch is the real one. The tests pass only because they put clauses at contract offset 0, the one case where both offset systems agree. |
| "No retry/backoff anywhere in the LLM path." | The SDK client keeps its default `max_retries=2`, so 429, 5xx and connection errors are retried. Refusals and schema-parse failures are not. |
| The system prompt is "cached … so repeated calls amortize cost". | `redline_generate.md` is about 700 tokens and `redline_refine.md` about 450. The `smart` tier is `claude-sonnet-4-6`, whose minimum cacheable prefix is about 1,024 tokens, so `cache_control` very likely has no effect. The gateway never logs `cache_read_input_tokens`, so nobody can see this today. |
| The rule lookup might use the one-rule-per-type shim (S2 item P1-E). | **Fixed for flags that carry a `rule_key`.** Both call sites use `routing.rule_for_flag(flag.rule_key, …)`. For flags with a null `rule_key` (global and playbook red lines, `vague`/`high_risk`), the clause-type fallback still attaches an unrelated rule (C10, Part B). |
| "Pipeline re-runs analysis every time." | S2 reuses a cached `analysis_run` on an `input_hash` hit. **S3 does not**: every run and every `POST /redlines` regenerates every queued flag with a fresh `smart`-tier call, and deletes the previous redline even when it was already accepted or rejected (P1-C). |
| Version Comparison is wrong only when both compared versions are non-current. | It is also wrong in the normal "previous vs current" case. A clause inserted at the top shifts every later clause, and changes get attributed to the wrong clause (reproduced). In addition, uploading a new version never re-ingests it, so the current version has **no clauses at all** (cross-stream item X1). |
| Redline history should be backed by the `counterparty_pattern` view. | The old frontend expects **one row per decision event**: `clause_type`, `position_offered`, `recommended_stance`, `outcome`, `final_text`, `created_at`, oldest first (`frontend/lib/api/types.ts:257`). The aggregate view would break both panels that read this endpoint. |

**Environment caveat:**
- The live Neon DB is at migration 019 (`s9t0u1v2w3x4`). Code HEAD is at 026.
- The live data is seeded: 876 `decision_event` rows, all dated 2026-11-17.
- So the live numbers quoted below are illustrative only. New migration numbers must be taken from the real alembic head when the work is done.

---

## 1. Verdict

The S3 core is sound and should stay as it is. Three items are partly wrong, as Part B found; see C1, C2 and C4:

- The stance filter's severity logic. Its eligibility rules are wrong (C2).
- The ladder selection, apart from the empty-ladder case.
- The reconcile step, when at least one rung is offerable (C1).
- One bundled LLM call per clause.
- The deterministic rationale.
- Ladder-stepping on toggle.
- The refine→toggle labelling fix.
- Yellow-zone acceptance creating a `playbook_exception`.

The weaknesses are at the seams.

1. **The redline quality check is wrong.** It compares offsets from two different reference points, so the gate escalates almost every review. As a result `auto_applied` cannot be reached in practice. This is the single most load-bearing defect in the pillar.
2. **Human work is not protected.**
   - Regenerating deletes decided redlines.
   - Decisions have no state machine: a double-accept creates duplicate exceptions, and toggle changes text after it was accepted.
   - A failed run is left stuck at `running` forever.
3. **The request path is synchronous and fragile.**
   - LLM calls block the event loop.
   - Clauses are processed one at a time.
   - One bad clause throws away every paid call made before it.
4. **The negotiation memory feeds the model skewed statistics.** Pending events count in the accept-rate denominator, and rejected text can be returned as "last agreed".
5. **S3 consumes too little of the overhauled upstream data, and misreads some of it** (Part B):
   - It ignores `negotiable`, `needs_judgment`, the counterparty's matched rung and the pinned playbook versions.
   - It sends the model a raw dict dump instead of the flag reason and limits.
   - It offers a comment that contradicts the redline.
6. **The edit model creates its own problems.** The model rewrites the whole clause, and a character-level diff then produces tracked changes that split words (`thir[-ty-]{+six+}…`). Industry practice has moved to anchored edits applied deterministically by code, shown as word-level changes.

None of this needs a rewrite. Most fixes land in one place once the duplicated per-flag body is consolidated (P1-B).

---

## 2. Priority 1 — correctness defects

### P1-A. Non-interference compares contract offsets with clause offsets — CRITICAL

- **Evidence:**
  - `render.py:29-52` diffs `clause.text`, so its offsets start at 0 for the clause. `flag.char_start`/`char_end` are positions in the whole contract.
  - `gate.py::_quality_failure` turns any `interference_detected` into `escalated`.
  - Repro: a one-word edit strictly inside the flagged quote, with the clause at contract offset 5000, gives `interference_detected=True`. The same edit with clause-relative offsets gives `False`.
- **Fix:**
  - In `render`, rebase the flag offsets: `flag.char_start - clause.char_start`. Pass `clause_char_start` in explicitly; do not change S2's contract-level convention.
  - Fix `test_render.py`, `test_gate.py` and `test_review_pipeline.py` so they put the clause at a **non-zero** offset.
- **Then measure, without the LLM:**
  - Write a one-off script that recomputes `interference_detected` for the existing `redline` rows. It uses `clause.text`, `replacement_text` and the flag span, so no LLM calls are needed.
  - Report the new rate against the 77/111 baseline.
  - That number decides how urgent P2-A (anchored edits) is.
- **Same wave, because it becomes reachable once this is fixed:**
  - The gate's quality-failure-only branch (`gate.py:400-413`) creates approval requests for *every flag in the worst zone*, which can be green ones (reproduced: three `green`/`unassigned` rows). It also hardcodes `approver_source="none_configured"`.
  - Fix: on a quality-only escalation, create requests only for the flags of the interfering redlines, and run them through `_resolve_approver`.

### P1-B. Consolidate the duplicated per-flag body into `services/redline/generate.py` — HIGH (enabler)

- **Evidence:** `routes/redlines.py:89-140` and `review_pipeline.py:129-179` duplicate the entire per-flag body:
  - rule lookup
  - ladder selection
  - objection selection
  - NMS fetch and context build
  - generate
  - render
  - delete
  - persist
- **Fix:**
  - Create one function, `generate_for_flags(session, contract, flags, stance, analysis_run_id, review_run_id, force=False) -> GenerateResult(redlines, skipped, failed)`.
  - The NMS read moves inside S3, which is what Architecture.md intended.
  - P1-A's rebase, P1-C, P1-E and P2-E then each land once instead of twice.

### P1-C. Regeneration destroys human decisions and is not idempotent — HIGH

- **Evidence:**
  - `redline_repo.delete_redline_for_flag_in_run` (`redline_repo.py:46-60`) deletes by `(analysis_run_id, flag_id)` with no status filter. Re-running a review, or calling `POST /redlines/{contract_id}` again, wipes redlines that were accepted, rejected, toggled or refined, and recreates them as `proposed` with different text (generation is not temperature-pinned).
  - With `analysis_run_id=None`, nothing is deleted, so every call adds duplicates.
  - There is no unique constraint per flag.
  - Two concurrent runs can each miss the other's uncommitted insert.
- **Fix:**
  - Skip a flag that already has a non-`proposed` redline in the run.
  - Without `force=true`, also skip a flag that has a `proposed` redline built from the same inputs (see the `input_hash` in P2-F).
  - Delete only `status='proposed'` rows.
  - Add a partial unique index on `redline(analysis_run_id, clause_id) WHERE clause_id IS NOT NULL`, which matches the one-redline-per-clause grain (C5). Add a second one on `(analysis_run_id, flag_id) WHERE clause_id IS NULL` for insertion redlines (N6). *(corrected by Part B)*
- **More urgent than it looks** *(Part B)*: an S2 cache hit re-uses the **same** `analysis_run` and the same flag ids. So today every unchanged re-review hits the delete and wipes decisions, not just explicit regenerations. On a real S2 rerun the flag ids are new: decisions stay on the old run and everything is regenerated (N13 carries them forward).
  - Filter `GET /redlines/{contract_id}` and `GET /review/runs/{id}` to the relevant run. Today they return rows from every run (`review.py:62-63`).

### P1-D. Decisions have no state machine and the redline row is not locked — HIGH

- **Evidence:** reproduced as follows.
  - Accepting the same yellow redline twice creates two `playbook_exception` rows and two `decision_event` rows.
  - Changing accepted to rejected is allowed.
  - Toggle still works after accept, changing the accepted text while the status stays `accepted`.
  - `DecisionRequest.outcome` and `GenerateRedlinesRequest.stance_mode` are plain `str`. A bad value hits a DB CHECK constraint or a `ValueError` and returns 500 instead of 422.
  - `playbook_exception` has no uniqueness constraint. Live data already has duplicates on `(contract_id, rule_key, position_id)`, possibly from the seed.
- **Fix:**
  - Type both fields as `Literal[...]`.
  - Allow toggle, refine and decision only while `status == 'proposed'`, otherwise return 409.
  - Load the row with `SELECT … FOR UPDATE`.
  - In `_create_exception_for_acceptance`, set `flag_id`. Before inserting, look up an open (`requested`/`unassigned`) exception for the same `(contract_id, rule_key, flag_id)` and update it rather than adding a second one. This also deduplicates against the gate's own producer.
  - Add a partial unique index on `playbook_exception(contract_id, rule_key, clause_key) WHERE status IN ('requested','unassigned','approved')`. *(Corrected by Part B, §B4: originally keyed on `flag_id`. **Superseded by §R3's `dedup_key` index**, which also separates red-line flags whose `rule_key` is null.)*

### P1-E. `review_run` gets stuck at `running` — HIGH

- **Evidence:**
  - `review_pipeline.py:73` creates the row.
  - S2's `analyze()` commits internally, which also commits the review run in its `running` state.
  - Everything after that point has no `try`/`except`.
  - `review_run_repo.fail_review_run` has zero callers.
  - Repro: an `LLMError` during S3 leaves `status='running'`.
- **Fix:**
  - Commit the row as soon as it is created.
  - Wrap the pipeline and the gate as follows: on exception, roll back, re-read the run, call `fail_review_run` (record the error class and message in `gate_reason`), commit, then re-raise.
  - **Required:** a read-time rule that reports a run still `running` after N minutes as `failed`. A worker killed on a free host, or a background task that dies when the host sleeps, never reaches an `except` block.

### P1-F. Negotiation-memory statistics are skewed — MEDIUM-HIGH (it is fed to the model)

- **Evidence:** the `counterparty_pattern` view (`004_nms_tables.py:27-31`) is wrong in three ways.
  - `accept_rate = accepted / count(*)`. The denominator includes the `pending` event that `persist.py:133` writes for every generation, and every regeneration adds another. Live, for example, insurance shows **0.53 in the view against 1.00 over decided events only**.
  - `last_closed_text` takes any event with `final_text`, including pending and rejected ones.
  - Ties on `created_at` give non-deterministic results.
- **Fix (new migration):**
  - Filter the denominator to `outcome IN ('accepted','rejected','countered')`.
  - Take `last_closed_text` only from `accepted`/`countered` events, ordered by `created_at DESC, id DESC`.
  - Add a `decided_count` column. In `build_nms_context`, state the rate only when `decided_count ≥ 3`; otherwise say "limited history (n=…)".
- **Semantics** *(Part B)*:
  - `decision_event` records whether *our reviewer* accepted *our own* redline, not whether the counterparty agreed.
  - But `build_nms_context` labels it "Historical acceptance rate" and pairs it with "move toward playbook position where counterparty has shown flexibility". So the model reads it as counterparty behaviour.
  - Cheap fix now: relabel the string ("our team accepted N of M proposed redlines for this clause type").
  - **Two steps, so memory never goes empty:**
    - **Wave 3 (this item):** fix the denominator and `last_closed_text`, keep the reviewer events, and relabel them as our team's acceptance rate.
    - **With N14** (§R2, Wave 5 / P3): add `decision_event.actor`, then split the view into `counterparty_pattern` (`actor='counterparty'`) and a reviewer-stats view.
    - Do **not** filter to `actor='counterparty'` before N14 is producing events, or the view returns nothing.
  - Also, `OWN_ORG_NAMES` is unset, so every fresh ingest gets `counterparty_id=NULL` and memory is empty for real uploads (U8).
- **Grain:** keep `(counterparty_id, clause_type)` as the primary grain, because the prompt and the frontend both use it.
  - Optionally, prefer a `(counterparty_id, rule_key)` row when it has `decided_count ≥ 3`, and fall back to clause type otherwise. Decided events carry `rule_key` 100% of the time.
  - Do not add recency weighting yet: there is no evidence on what weighting to use, and the data is seeded.

---

## 3. Priority 2 — quality, robustness, cost

### P2-A. Anchored edits instead of whole-clause rewrites — HIGH quality (sequenced after the P1-A measurement)

- **Why:**
  - The model is never told where the flagged span is. `_build_user_message` sends only `flag.detail`, not the quote or its offsets.
  - The prompt asks it to adapt rung-0 language across the clause, so even with correct offsets a faithful whole-clause rewrite "interferes".
  - Rewrite-then-diff is also the pattern the literature associates with over-editing.
  - Harvey, Vaquill and adeu all have the model propose `{target_text, new_text}` edits and apply them deterministically.
- **Fix:**
  1. Send the flagged quote, `clause.text[span]`, to the model.
  2. Change the model-facing schema to `edits: [{find, replace}]` plus `explanation` and `counterparty_comment`.
  3. In code:
     - Each `find` must occur exactly once in the clause, matched exactly or after normalising whitespace and quote characters.
     - Reject overlapping edits.
     - Apply the edits in reverse order to rebuild `replacement_text`.
  4. Persist, diff and toggle keep working unchanged.
  5. Keep a `replace_span` op for wholesale playbook fallback text. Record it as `rationale.full_rewrite=true`, not as interference.
  6. Widen the allowed region to the sentence that contains the quote.
- **Result:** non-interference holds by construction. The post-hoc check stays as a safety net and can then run `strict` in the pipeline.
- **On failure:** if an anchor is not found after one retry, persist the redline with `rationale.validation_warnings` and do not fail the whole request.
- **Decision rule:** if P1-A's recompute shows interference is already near zero, this becomes a quality upgrade (fewer over-edits, more readable output) rather than a correctness fix. Schedule it accordingly.

### P2-B. Word-level tracked changes — MEDIUM

- **Evidence:** `differ.py` is character-level with `diff_cleanupSemantic`. Actual output:
  - `upon [-thir-]{+six+}ty ([-3-]{+6+}0) days'`
  - `Licens[-ee-]{+or+}`
  - `twe[-lve (12-]{+nty-four (24+})`
- **Fix:**
  - Add `diff(old, new, mode="word")`. It tokenises on `\w+|\s+|[^\w\s]`, maps tokens to characters (the `diff_linesToChars` trick), and maps the result back to character offsets so the `Change` contract is unchanged. That is about 30 lines with no new dependency.
  - Also set `Diff_Timeout = 0` so the output is deterministic.
  - S3 uses word mode. Version Comparison adopts it as part of P2-H.

### P2-C. All of a clause's flags should reach the model — MEDIUM

- **Evidence:** `stance.queue_clauses` keeps one flag per clause, so issues raised by other `rule_key`s on the same clause are silently left unaddressed.
- **Fix:**
  - Keep one redline per clause, built on the primary (highest-severity) rule's ladder.
  - Pass every qualifying flag's quote and detail into the prompt as additional anchored issues.
  - Record the secondary `flag_id`s in `rationale.addressed_flag_ids`.

### P2-D. Deterministic checks on model output — MEDIUM

About 40 lines of regex and set-difference checks, run after every generate and refine. The results go to `rationale.validation_warnings`.

- **Hard fail, one retry:**
  - empty `replacement_text`
  - text identical to the original after normalisation
- **Warn:**
  - Numbers, currency amounts, percentages or durations that are in the original but missing from the replacement, and not explained by the chosen position's language.
  - Capitalised defined terms that were dropped, or new ones introduced.
  - `Section X.Y` cross-references that no longer resolve.
  - Unfilled `[placeholder]` or `{{var}}` markers left from the playbook text.
  - An alternative that is identical to `replacement_text`.
- **Do not** add an LLM judge. Reference-free judges perform poorly (LeMAJ, arXiv 2510.07243). Revisit only for red-zone clauses, using the position text as the reference.

### P2-E. Don't block the event loop; get partial success — HIGH operationally (latency unmeasured)

- **Evidence:**
  - `gateway.call_structured` uses the synchronous `anthropic.Anthropic` client, called directly inside `async def` routes and the pipeline. It also builds a new client on every call.
  - There are about 9 redlines per contract (14 at most), each a sequential `smart` call.
  - One `LLMError` aborts the request before `commit`, so every earlier paid call is thrown away.
  - The wall-clock risk against free-tier proxy limits is estimated, not measured.
- **Fix, in three phases inside `generate_for_flags`:**
  1. **Prepare**, sequentially, on the session: rule, ladder and NMS reads.
  2. **Generate:** `asyncio.to_thread(llm_call.generate_redline, …)` under `asyncio.Semaphore(3)` with `gather(return_exceptions=True)`. This is safe because `generate_redline` is pure and has no DB access.
  3. **Persist** the successes sequentially, and return `failed: [flag_id, error]`.
- **Also:**
  - Cache the client in the gateway.
  - `POST /review/run` returns 202 with `run_id` and runs pipeline plus gate in a FastAPI `BackgroundTasks` job with its own session factory, the same pattern as `run_ingest` (`documents.py:158`). P1-E's failure wrapper and stale-run rule apply there. The client polls the existing `GET /review/runs/{id}`.
  - The manual `POST /redlines` can stay synchronous once it is concurrent and returns partial results.
- **Do not** use the Batches API for S3; its latency is wrong for interactive use.
- **Verify (superseded by C6, which removes this `gather` by loading pinned rules):** `review_pipeline.py:85` runs `asyncio.gather(routing.resolve(session, …), get_clauses_for_contract(session, …))`, and `resolve` awaits on that same `AsyncSession`. SQLAlchemy does not allow concurrent operations on one session. Write a test to confirm; it may only fail intermittently. Either way, make the two calls sequential or give one of them its own session.

### P2-F. Cost: skip unchanged clauses; confirm caching — MEDIUM

- **Fix:**
  - Compute an `input_hash` over:
    - the clause text
    - the flag ids and quotes
    - the rule, position ids and version
    - the stance
    - the NMS context string
    - the prompt version
  - Store it in `rationale`. When `generate_for_flags` finds a `proposed` redline with the same hash, it skips the LLM call; `force=true` overrides.
  - Add `cache_creation_input_tokens` and `cache_read_input_tokens` to gateway logging to confirm whether caching ever triggers.
  - Do **not** pad the prompt to reach the cache minimum.
  - Remove `position_id`/`rung` from the model-facing schema, since reconcile overwrites them anyway. They cost output tokens and invite the model to fill them in.

### P2-G. Keep refine and toggle consistent — MEDIUM

- **Evidence (reproduced or read):**
  - `refine` overwrites the playbook's canonical objection response with the model's comment while `objection_id` stays set.
  - `rationale` (`interference_detected`, `playbook_position`) is never recomputed after a toggle or refine.
  - The refine prompt demands "exactly 2 or 3 alternatives", but the code matches them by index, so extras are silently dropped.
  - Refine never receives the flag, the preferred language or the ladder.
- **Fix:**
  - Keep `objection.response` when `objection_id` is set.
  - Re-run render and P2-D after every change, and update `rationale`.
  - Tell the refine prompt N = `len(redline.alternatives)` and pass it the flag quote.
  - Under P2-A, refine also returns anchored edits.

### P2-H. Version Comparison — HIGH correctness, sequenced after cross-stream X2

*(Superseded by the measured redesign in §R2: per-version clause loading, `renumbered`, LIS move detection, and a new response shape.)*

- **Evidence:**
  - `version_comparison.py:84` fetches current-version clauses and buckets a whole-document diff by offset overlap.
  - It cannot represent inserted, deleted or moved clauses.
  - The insert check is inclusive at both ends, so an insert on a boundary counts in two clauses.
  - The default `Diff_Timeout = 1.0` on large documents makes the result depend on timing.
- **Fix, after X2 (stable `clause_key`):**
  1. Load the clauses of `v_a` and of `v_b` (`version_id=` is already supported).
  2. Align them with the existing `aligner.align()` on `clause_key`.
  3. Run the word-level `differ.diff` per modified pair.
  4. Show inserted and deleted clauses whole.
  5. Detect moves deterministically: take the longest increasing subsequence of matched old ordinals; any matched pair outside it is `moved`.
  6. Emit deletions at their old position.
  7. Add tests with more than one clause: a clause inserted at the top (the repro), a move, and an insert on a boundary.

### P2-I. Redline history endpoint — MEDIUM

- **Fix:**
  - Implement `GET /repository/contracts/{id}/redline-history` from `nms_repo.get_events_for_contract`, filtered to `outcome != 'pending'` and ordered by `created_at, id`.
  - Map each event to the frontend's per-event shape: `clause_type`, `position_offered`, `recommended_stance`, `outcome`, `final_text`, `created_at`.
  - Replace the `RedlineHistoryItem` model and `test_redline_history_returns_empty`, and remove the incorrect "later migration" comment.
  - Cross-contract counterparty patterns, if needed, go in a separate endpoint on the fixed view (P1-F).
- **Needs decision:** this shape is defined by the deprecated `frontend/`. Confirm it before `frontend_v2` builds its own panel.

### P2-J. Manual path: surface the quality signal, don't hard-block — LOW-MEDIUM (after P1-A)

- The manual `POST /redlines` having no gate is acceptable: a human is acting directly.
- **Fix:**
  - Expose `interference_detected` and `validation_warnings` on `RedlineDTO`.
  - On accept, require `acknowledge_warnings=true` when either is set (otherwise return 409).
- Do not hard-block. At today's false-positive rate a block would stop almost everything.
- *(Part B)* Flags whose quote could not be located have no span, so `render` reports no interference and **fails open**. Set `rationale.unanchored=true`, treat it like a validation warning (accept requires acknowledgement), and expose `detail.field_mismatches` on `RedlineDTO`.

### P2-K. Small cleanups (do alongside the work they touch)

- **`RedlineDTO`:** add `position_id`, `objection_id`, `analysis_run_id`, `review_run_id`. Use `AlternativeDTO` for `alternatives`, or delete it, and delete `TrackedChangeDTO` if it stays unused.
- **Stale comments to fix:**
  - The toggle route docstring ("Swap preferred↔fallback").
  - The `db/models/redline.py:22-27` comment about the bare `'fallback'` literal.
- **Record-decision fallback:** when `clause_id` is null, use the flag's clause type instead of writing `clause_type=""` (`routes/redlines.py:208`).
- **`auto_applied`:** it writes only `review_run.gate_decision`. Document it as "no approval needed"; nothing is applied to redlines. `redline.status` values `auto_applied`/`escalated` are allowed by the CHECK but never written. Either drop them or document them as reserved.
- **`v_rule_usage`:** its docstring promises `decision_event` and exception joins that are not in the SQL, and no route reads the view. Either add pre-aggregated LEFT JOIN subqueries (decided events by `rule_key, playbook_version_id, position_id`; exceptions by `rule_key, position_id, status`) or fix the docstring. This is the analytics pillar's (S9) call.
- **`select_best_objection`:** returns nothing when there are no fallbacks, even if an objection exists for the preferred position. Low impact; fix only if it comes up.

---

## 4. Priority 3 — new capability, needs a decision

- **DOCX export with real tracked changes** (`w:ins`/`w:del` with `w:delText`, unique `w:id`/author/date, and `comments.xml` for counterparty comments).
  - Every major tool does this, but it is a new feature, not a fix.
  - Lightweight route: `zipfile` + `lxml` (or `python-docx`, already a dev dependency), about 200 lines. Locate each edit on the stored original DOCX by its text anchor, which P2-A provides; offsets don't map onto DOCX runs. Edits that cannot be located go into an appendix.
  - Reject Python-Redlines, which bundles a .NET binary.
- **Jump-to-rung endpoint** (pick a specific fallback directly rather than stepping through them).
- **"Modified" outcome:** a manual edit should update `replacement_text`/`tracked_changes`, not just `final_text` on the event.
- **Approval workflow UI and endpoints** for `playbook_exception` (see X3).

---

## 5. Cross-stream items (not S3-owned; listed so they are not lost)

| ID | Item | Severity | Owner |
|---|---|---|---|
| X0 | **S2's flag unique index breaks `analyze()`.** `uq_flag_run_clause_rule_redline` (`021_analysis_run_constraints.py:163`) uses `COALESCE`, so NULLs collide. It is violated by (1) Layer 1's one flag per regex/phrase match (`layer1_structural.py:751,758`), (2) two ungoverned flags (`vague` + `high_risk`) on one clause, and (3) a dependency flag that reuses its rule's clause and `rule_key`. It has never run against a real DB: the live DB is at 019, and the migration test mocks `op`. Fix: dedupe before persisting, fill `dedup_key` including `flag_type`, index on `(analysis_run_id, dedup_key)`, and merge repeated matches into one flag with a list of spans. | **CRITICAL, blocks S3** | Contract Analysis |
| X1 | `repository/service.py::store_version` sets `current_version_id` but never runs ingest, so the new version has **zero clauses**. S2, S3 and Version Comparison then see an empty contract. `contract.canonical_text` is not updated. `run_ingest` hardcodes raw keys as `contracts/{id}/v1/…`, so reprocessing v2 overwrites v1's raw files. Fix: schedule `run_ingest(factory, contract_id, version.id)` as a background task, the same way reprocess does, and use `v{version_number}` in the keys. **Traps:** (1) also calling `extract_canonical_text` makes Extend bill twice, so let ingest fill the text; (2) `run_ingest` overwrites `contract.canonical_text`/`counterparty_id` even for a non-current version, so guard it; (3) the storage key uses the raw `filename`, not `safe_filename`, and `storage.put` runs synchronously in async code; (4) switch `current_version_id` only after ingest succeeds. | CRITICAL (latent: every live contract is at v1). **Full root cause and fix: §R1.** | **S7 Repository/Versioning** *(corrected: the DP plan §5.7/§10 #7 scoped this out deliberately)*. The raw-key part (U1) is DP's. |
| X2 | `clause_repo.replace_clauses` assigns `clause_key = uuid4()` on every write. The comment at `contract_analysis/service.py:539-546` claiming carry-forward is false. Fix: a deterministic `match_clauses(prev, new)` in ingest that runs these passes in order: `text_sha256` exact; normalised `(section_number, title)`; same type with `rapidfuzz.token_set_ratio ≥ 85`; any type at ≥ 92; otherwise a new key. Children match only within a matched parent. `rapidfuzz` is already a dependency. Unblocks P2-H, and makes S2's `uq_flag_run_clause_rule_redline` meaningful across reprocessing. The `(section_number, title)` pass cannot match children until U2 lands. The 85/92 thresholds are new (DP's only fuzzy cutoff is 80, for typing); calibrate them on the fixtures. **Superseded by §R2:** a measured matcher that adds a normalised-hash pass and a local 60/10 child pass, with a 0.25 length guard. | HIGH | **S7 Repository/Versioning** *(corrected: DP plan deferred carry-forward to S7; the false claim is S2's comment at `service.py:539-546`)* |
| X3 | No approval endpoint for `playbook_exception` (`requested` → `approved`/`rejected`). `exception_repo.py` defers it to "task 4.8", but the playbook implementation's §4.8 never covered it. Until it exists, `block`→`general_counsel` has nothing to constrain, and S2's opt-in exception reuse can never fire. | HIGH. **Full design: §R3.** | Playbook pillar |
| X4 | `gateway.call_batch` polls with `time.sleep` (deadline 1800 s) inside `analyze()`, inside the request. This blocks the event loop on a cache miss. | MEDIUM | Contract Analysis / gateway |
| X5 | `sentence-transformers` is a runtime dependency (`app/core/embeddings.py`), against the no-local-ML principle. | MEDIUM | Whichever pillar owns embeddings |
| X6 | The live DB is at migration 019 and code HEAD at 026. HEAD code that touches `analysis_run` will fail against it. | Ops | Owner |
| X7 | `frontend_v2` has no redlining UI. The working UI is in the deprecated `frontend/`. | — | Frontend pillar |

---

## 6. Verified working — do not change

- **`stance.queue_clauses`:** the severity filter and the one-flag-per-clause collapse. Severity maps 1:1 from zone, so the filter is correct. P2-C adds secondary flags to the prompt without changing the queue. *Corrected by Part B:* the eligibility rules (which flag types may be queued, and which flag is primary) are wrong; see C2.
- **`ladder.select_offered_positions`** (except C1 and C3), **`position_label`/`rung_from_position`.** *Corrected by Part B:* `select_best_objection` is **removed** from this list (C4).
- **`ladder.reconcile_alternatives`**, applied unconditionally, holds only when at least one rung is offerable (C1).
- **Rule lookup by `flag.rule_key`** (`routing.rule_for_flag`), for flags that have one. The null-`rule_key` fallback is wrong (C10).
- **Deterministic rationale assembly in `persist.py`,** and the objection response overwriting the model's comment.
- **Ladder-stepping in `toggle_fallback`,** and the refine→toggle labelling fix (`_reconcile_refined_alternatives`).
- **`playbook_exception` creation** on yellow-zone acceptance, and the rule, position and version provenance on every `decision_event`.
- **Gate logic:** reuses `scoring.max_zone_for_flags`, the approver resolution chain, `block`/non-negotiable → `general_counsel`, and `playbook_version_ids` pinning.
- **`differ.diff`'s offset bookkeeping.** P2-B adds a mode; it does not replace it.
- **`aligner.align`** is fit for purpose once keys are stable. It needs only move detection and in-place deletions (P2-H).
- **S2's `input_hash` run reuse and `fail_run`.**
- **S5 redline-thread summarisation.**
- **Decisions:** `decision_event` is append-only, and the indexes on `(counterparty_id, clause_type)` and `contract_id` exist.
- **Temperature for `redline_generate`** stays unpinned. It is deliberately creative, and the real problem (decided text being regenerated) is fixed by P1-C.

---

## 7. Sequencing (covers Part A and Part B)

The waves, in order. Items within a wave can run in parallel unless they touch the same files.

0. **Wave 0, upstream blockers (not S3 work, but S3 cannot be verified until they land):**
   - X0: S2's flag unique index. Without it, `analyze()` fails on a fully migrated DB.
   - U8 / §R4: own-org profile and the `derive_party_role` fix. Setting `OWN_ORG_NAMES` is an ops task for the owner; this plan does not edit `.env`.
   - The S2 seed-type fix for `personnel_training_frequency_months` (§R7).
   - Bring the live DB up to the alembic head, or point verification at a fresh DB (X6).
1. **Wave 1, measure and unblock:**
   - P1-A: rebase the offsets, fix the tests, run the LLM-free recompute, report the rate.
   - The gate's quality-only branch fix.
   - P1-E: run failure handling and the stale-run rule.
   - C9: the 409/None guard on toggle and refine (one line each).
2. **Wave 2, consolidate. All of these live in `generate_for_flags`:**
   - P1-B: create `generate_for_flags`, and fold in the following.
     - C1/C3: empty-ladder handling, non-negotiable, and offering only better rungs.
     - C2: the eligibility filter and primary-flag choice.
     - C10: no clause-type fallback for flags without a `rule_key`, plus the deterministic red-line path.
     - C6: pinned playbook versions. This also removes the second `resolve` and the `gather` on one session from P2-E.
     - N1: the prompt-input fix.
   - Then P1-C, with N13's carry-forward and the version provenance from §B4.
   - Then P2-E (to_thread + semaphore, partial success).
   - Then P2-F, with N12's per-clause hash.
   - In parallel, P1-D + C7 (state machine, locking, exception dedupe and complete exception rows). These touch `operations.py`, the routes and the shared approver service, not the generator.
3. **Wave 3, memory and history:**
   - P1-F: fix the view (new migration) and relabel the context string.
   - P2-I: the history endpoint.
4. **Wave 4, quality:**
   - P2-B: word-level diff.
   - P2-D, with N2–N5: validators, glossaries, parameter targets, and the S2 re-check.
   - P2-G, with C4: refine/toggle consistency and objection selection.
   - P2-C: multi-flag prompt.
   - N7–N9: deterministic explanation, rung metadata, and withheld rungs.
   - N10: sub-clause targeting, after the seed data goes through the new ingest.
   - P2-A: anchored edits, sized by the Wave 1 measurement. It lands after P2-D, whose validators it reuses.
   - P2-J and P2-K alongside.
   - N6: insertion redlines, only once S2's false-`missing` rate has been measured on current code.
5. **Wave 5, after cross-stream X1/X2 land:**
   - P2-H: Version Comparison.
   - N14: detecting the counterparty's response in the next version.
6. **P3 and §B3 items:** N11, N14, N15 and N17 are now decided (Part C Decisions log) and scheduled per §R10. The other P3 items stay on the owner's decision: DOCX export, jump-to-rung and the "modified" outcome.
7. **Cross-stream fixes from Part C** (S7, Playbook, DP/S2 streams): see §R10.

**New migrations** (numbers taken from the real alembic head at that time):

- The fixed `counterparty_pattern` view.
- The `redline` partial unique indexes from P1-C (corrected).
- The `redline` provenance columns from §B4.
- The `playbook_exception` partial unique index.
- Optionally, the FK on `redline.review_run_id`.

---

## 8. Tests to add or fix

**Regressions:**

- **Offsets:** render, gate and pipeline with the clause at a **non-zero** contract offset.
- **Regeneration (P1-C):**
  - It keeps accepted and rejected redlines.
  - Repeated calls give one row per clause (one per flag for insertion redlines), including when `analysis_run_id` is null.
  - Concurrent generation leaves no duplicates (unique index).
- **Decisions (P1-D):** a second decision returns 409; toggle or refine after accept returns 409; a bad `outcome` or `stance_mode` returns 422; a double yellow accept leaves one exception.
- **Failed runs (P1-E):** an `LLMError` mid-S3 leaves `review_run.status='failed'` with a reason; a stale `running` run reads as failed.
- **Negotiation memory (P1-F):** pending events are excluded from the rate; rejected text never becomes `last_closed_text`; ties break deterministically.
- **Gate quality-only branch:** no exception rows for green flags; the approver is resolved.
- **Concurrency (P2-E):** one failing clause leaves the other redlines persisted and its flag id listed in `failed`.
- **History (P2-I):** returns closed events oldest first, in the frontend shape.
- **Word diff (P2-B):** a number swap, a party-name swap and a whole-phrase rewrite each give whole-word changes.
- **Validators (P2-D):** each check, with positive and negative cases.
- **Anchored edits (P2-A):** an anchor is not found; an anchor matches twice; edits overlap; whitespace and quote normalisation; `replace_span` for fallback text.
- **Version Comparison (P2-H):** a clause inserted at the top, a move, a deletion, and an insert on a boundary.

**Part B regressions:**

- **C1:** a non-negotiable rule yields no alternatives, and toggle returns 409. A rule whose rungs are all filtered by conditions holds rung 0, and the prompt contains no "of your own" instruction.
- **C2:** `not_assessed`, `needs_judgment`, `pre_approved` and `unverified_missing` flags are skipped and appear in `skipped`. Primary-flag ordering holds on a tie.
- **C3:** a clause matched at rung 2 is offered only rungs 0 and 1.
- **C4:** the comment's objection recommends the active rung, and toggle swaps it.
- **C6:** a playbook republish between analysis and redline does not change the ladder; or it returns 409.
- **C7:** an exception on accept carries `flag_id` and `parameter_values`, and dedupes against the gate's row.
- **C9:** toggle or refine on a redline with a NULL `clause_id` returns 409, not 500.
- **N1:** the user message contains `reason` and the limits, and never a raw dict dump.
- **N4:** a replacement that still contains the breaching value is warned.
- **N6:** an insertion redline has `clause_id=NULL` and a single insert change.

**Test hygiene:**

- `tests/integration/test_review_e2e.py`: all 3 tests fail. They build `PipelineResult` without the now-required `review_run_id`. Update them.
- **Order-dependent pollution:** `test_review_route.py:135` calls `app.dependency_overrides.clear()`, which wipes the module-level override set by `test_redlines_route.py:61`. Running in a different order fails 14 tests. Move the overrides into fixtures.
- `test_render.py` currently encodes the clause-relative convention as its expected behaviour. Rewrite it as part of P1-A.

---

# Part B — Integration with the overhauled upstream pillars

## B1. The upstream model S3 now sits on (as it exists at HEAD, migration 026)

### Playbook (S6)

**Data model**

| Area | What exists at HEAD |
|---|---|
| Playbook layers | base, agreement and overlay, with precedence 10/20/30. Each has `applies_when`, `party_role`, `paper_scope`, and versions (draft, published, superseded). |
| Rule | `rule_key`, `negotiable`, `default_zone`, `needs_human_judgment` + `judgment_note`, `applies_when`, `position_summary`, `risk_rationale`, `risk_weight`. |
| Rule children | `rule_position`, `rule_parameter`, `red_line`, `rule_objection`, `rule_dependency`. |
| `rule_position` | `kind`, `rung`, `zone` (green/yellow), `approver_role_id`, `conditions`, `give_get`, `internal_note`, `summary`. |
| `rule_parameter` | `direction`; preferred, green and yellow limits; `context_overrides` (a list of `{when,…}` objects); `field_key`. |
| `red_line` | Scope: rule, playbook or global. Type: phrase, regex, parameter or semantic. Action: block or escalate. |
| `rule_objection` | `response`, `talking_points`, `recommended_position_id`. |
| `playbook_exception` | `flag_id`, `sla_due_at`, `required_info`, and an `unassigned` status. |

**Logic**

- **`routing.resolve`:**
  - Merges playbooks by `rule_key`, highest precedence first.
  - `merge_rule_strictness` tightens red lines, `negotiable`, `required`, `default_zone` and limits, but never positions.
  - `routing.matches` is strict: if a condition key is missing from the context, it does not match.
- **Approver order:** block → general counsel; non-negotiable → general counsel; then position, red line, matrix.

**Plan vs code drift**

- `rule_position` has no CHECK or unique constraints.
- Nothing checks that a yellow rung has an approver, or that a non-negotiable rule has no fallbacks.
- `rule_position.parameter_values` (S2 plan §B5.1) never landed.

**Seed data**

- 184 rules. 7 are non-negotiable, all with 0 fallbacks.
- 358 fallbacks: 118 green, 240 yellow.
- 136 positions have conditions, mostly `deal_value_band`.
- 29 positions contain `[X]`/`[amount]` placeholders.
- Rungs are templates. For example, the cap rungs differ only in "twelve (12)" → "eighteen (18)" → "twenty-four (24)".

### Document Processing (S1)

**Clause model**

- Clause columns: `level`, `parent_id`, `section_number`, `title`, `page_start`/`page_end`, `type_source`, `text_sha256`, `contract_version_id` (not null), `clause_key` (a fresh UUID on every write), `issue_keys`.
- Clauses are level-1 sections, with sub-clause children that carry exact offsets. **But every child has `section_number`/`title` = None.**

**Other outputs**

| Item | State at HEAD |
|---|---|
| `contract_field` | About 28 keys. Evidence binds to the level-1 clause. |
| Parties | Own vs counterparty is decided by `OWN_ORG_NAMES`, **which is unset**. |
| `contract.context` | Derives only `regimes`. `deal_value_band` comes only from a value the user typed. |
| Defined terms, cross-references | No storage. |
| Raw Extend output | Stored per contract under `…/v1/…`, hardcoded. Word files are converted to PDF before parsing, so there is no paragraph or run mapping back to the DOCX. |

**Live DB caveat:** the 709 live clauses were seeded directly, not ingested. All are level-1 and have no `section_number`.

### Contract Analysis (S2)

**`analysis_run`**

- Status: running, completed or failed. At most one running and one current run per contract, plus an advisory lock.
- `input_hash` covers clause hashes, rule versions, prompts and the model. **It omits `contract.context`, `party_role` and `counterparty_id`.**
- On a cache hit, the old run is made current again with the **same flag ids**.

**Flag columns**

- Typed columns: `zone` (NOT NULL), `rule_key`, `clause_key`, `matched_rule_id`, `position_id` (the counterparty's matched rung), `red_line_id`, `parameter_values` (only the parameter that decided the zone), `needs_review`, `non_negotiable`, `needs_judgment`.
- `detail` keys: `reason`, `quote_verified`, `unverified_parameters`, `field_mismatches`, `judgment_note`, `trade_against`, `pre_approved`/`exception_id`. Red-line flags also carry `red_line_key`, `action` and `matched_text`.
- `flag.playbook_version_id` and `review_run_id` are never written.
- `FlagDTO` lacks `needs_review`, `needs_judgment`, `clause_key`, `clause_type` and `analysis_run_id`.

**Zone logic, applied in order**

1. Any red line → red.
2. A parameter beyond its yellow limit → red; beyond its green limit → yellow.
3. Matches the preferred position or an acceptable variant → no flag.
4. Matches a fallback → that rung's zone (green flags are persisted).
5. Otherwise → `default_zone`.

Two overrides: a non-negotiable rule turns yellow into red, and a judgment rule turns "no finding" into yellow. Severity is a pure function of zone.

**Flags with no clause or no rule**

- `missing` (Layer 1) is red, with `clause_id=None` and `detail.required_rule_keys`.
- Global and playbook red lines have `rule_key=NULL`.
- `not_assessed`, `dependency` and `unverified_missing` are yellow.

**S2 Part B items aimed at S3 files**

| Item | Status |
|---|---|
| Rule lookup by `rule_key` | Landed |
| `review_run_id` on flags | Not written |
| CA-N5 "no concessions / skip auto-redline" | **Never landed in S3** |
| CA-N16 `pre_approved` in the gate | Ignored |

### How S3 should consume this: the target flow

```
analysis_run (current, pinned playbook_version_ids)
  → eligibility filter (C2): drop not_assessed / needs_judgment / pre_approved / unverified_missing;
      dependency → secondary issue; red-line flags → red-line path; missing → insertion path (N6)
  → per clause: primary flag (block RL > non-negotiable > RL > red > yellow > ungoverned)
  → rule from pinned version via flag.matched_rule_id (C6)
  → offerable rungs = better than flag.position_id (C3), conditions met, zone allowed by stance (N11),
      none if non-negotiable (C1); withheld rungs + missing keys recorded (N9)
  → prompt: reason, position_summary, effective limits vs extracted value, quote, defined terms,
      party roles, NMS (relabelled) (N1–N3)
  → LLM (one call) → reconcile → validators incl. S2 re-check (N4/N5) → word diff → persist
      with contract_version_id + clause_key + pinned version provenance (§B4)
  → decision → exception via shared approver service, with parameter_values (C7)
```

---

## B2. Collisions — S3 behaviour that now conflicts with upstream (correctness, P1-level)

| ID | Collision | Evidence | Fix |
|---|---|---|---|
| **C1** | **Empty ladder: the model invents concessions.** This is one causal chain. (1) DP derives no `deal_value_band`, `counterparty_tier` or `data_sensitivity` (53 of 196 seed fallbacks are conditioned on them). (2) Strict `matches` therefore drops those rungs. Non-negotiable rules have no rungs at all. (3) With no rungs, the prompt asks for free-form alternatives, and they become toggle rungs. CA-N5 ("no concessions in redlines") never landed in S3. | `redline_generate.md:18`, `routing.py:81`, `ladder.reconcile_alternatives`, `review_pipeline.py:127` | When a rule matched but nothing is offerable, or `rule.negotiable is False`, or `flag.non_negotiable`: return no alternatives, tell the prompt "hold the preferred position", make toggle return 409, and allow accept only at rung 0. Free-form alternatives stay **only** for flags with no rule. Upstream fix: U4. |
| **C2** | **The wrong flags get redlined.** `queue_clauses` admits `not_assessed`, `needs_judgment` (compliant clauses), `pre_approved`, `unverified_missing` and dependency flags. On a severity tie, a `not_assessed` flag can become the primary. `needs_judgment` is not even on `FlagDTO`. | `stance.py:57-95`, `layer2_content.py:843` | `generate_for_flags` reads the ORM `Flag` rows directly, so this is not blocked on U10. Add a deterministic eligibility filter that returns a `skipped: [{flag_id, reason}]` list. Dependency flags become secondary issues (P2-C). Choose the primary as: block red line > non-negotiable > red line > red > yellow > ungoverned. |
| **C3** | **S3 offers more than the counterparty asked for.** S3 never reads `flag.position_id` or `parameter_values`. If the clause already sits at rung 2, rungs 1–3 are all offered, and rung 3 concedes beyond their ask. | `ladder.select_offered_positions` | Offer only rungs strictly better than the matched rung. Under firm stance (the only stance that queues green flags), a green matched rung with no better rung offerable is skipped, which saves the LLM call. |
| **C4** | **The counterparty comment contradicts the redline.** `select_best_objection` picks the objection recommending the *lowest* offered fallback. For the cap rule its response says "we can offer eighteen months" while the redline proposes twelve. Toggle never re-selects the objection. | `ladder.py:99-130`, `persist.py` | Pick the objection whose recommended position equals the **current** rung, which also makes the 24 rung-0 objections usable. Break ties by id. With no match, use the model's comment. Toggle and refine re-select it. Cross-rule recommendations go to `rationale.related_moves`. Extends P2-G. |
| **C5** | **Redline grain vs flag grain.** S2 keeps one flag per (clause, rule_key). S3 keeps one redline per clause; two whole-clause rewrites can't both be accepted. | — | Keep one redline per clause. Write one `decision_event` per addressed `rule_key`, so negotiation memory and S9 stay per-rule. The unique index moves to `(analysis_run_id, clause_id)` (P1-C corrected). |
| **C6** | **Playbook version drift.** Both call sites call `resolve()` again. After a publish, the flag's `matched_rule_id`/`position_id` and the redline's ladder come from different versions, so the gate, exception reuse and NMS provenance disagree. | `review_pipeline.py:86`, `redlines.py:72` | Load rules from the run's pinned `playbook_version_ids` (U5 `resolve_pinned`), or by `flag.matched_rule_id`. Return 409 if the flag's rule isn't in them. This also removes P2-E's `gather` on one session. |
| **C7** | **Exceptions written on accept are incomplete and keyed inconsistently.** On accept, `_create_exception_for_acceptance`: sets no `flag_id` or `sla_due_at`; uses `parameter_values={}`; ignores the general-counsel rule for non-negotiable and block flags; uses `requested` with a null approver instead of `unassigned`. The gate keys its own row on (rule_key, clause) with the counterparty's rung. S2's exception reuse (CA-N16) matches on `position_id` + `parameter_values`, so it can never match a parameter rule, and it breaks on republish. | `operations.py`, `gate.py`, `contract_analysis/exceptions.py:59-76` | Move `gate._resolve_approver` into a shared service and call it from both. Copy `flag.parameter_values`, `flag_id`, `clause_key` and the rung. Update the gate's open row in place, deduped on §R3's `dedup_key`. In the gate, a `pre_approved` yellow flag creates no request. Extends P1-D. |
| **C8** | **Reprocess destroys decided work.** `reprocess?force=true` deletes every `analysis_run`, and the cascade removes accepted and rejected redlines on every version. A plain reprocess sets `redline.clause_id` to NULL. Reprocess is also the only workaround for X1 today. | `routes/documents.py:384-395` | Upstream U6: refuse while decided redlines exist, or delete only `proposed` ones. |
| **C9** | **Toggle and refine crash on a NULL `clause_id`.** After reprocess, `get_clause(None)` returns None, then `clause.text` raises `AttributeError` → 500. | `routes/redlines.py` toggle and refine handlers | Return 409 `clause_gone` (or use `clause_key` once §B4 lands). |
| **C10** | **Flags with no `rule_key` borrow an unrelated rule.** `rule_for_flag` falls back to the first rule for the clause type. Global and playbook red-line flags and `vague`/`high_risk` flags get unrelated preferred language and ladder. Their `decision_event` records the wrong `rule_key`/position, which poisons negotiation memory. The flow's "red-line path" is otherwise undefined. | `routing.py:449`, `review_pipeline.py:136`, `redlines.py:94` | Null `rule_key` → no clause-type fallback: free-form path with null provenance. **Red-line flags** get a deterministic redline: strike or replace the sentence containing `detail.matched_text` (located with S2's `find_quote`), and add rung-0 language only if the flag's own rule is known. Record the red line and its action in `rationale`. `block` red lines get no alternatives and no negotiation-memory context. Semantic red-line flags with no clause go to `skipped`. |

---

## B3. New work — consuming upstream data

### Correctness-adjacent, do with P1/P2

| ID | Item | Why | Fix (deterministic first) | Priority |
|---|---|---|---|---|
| **N1** | **Send the model what S2 actually produced.** | `llm_call.py:94` reads `flag.detail["explanation"]`/`["detail"]`, keys S2 never writes. The model gets `str(flag.detail)`, a dict dump with UUIDs. | Send `detail.reason`, `rule.position_summary`, the verified quote, the effective limits against the extracted value ("counterparty: 36 months; preferred 12; green ≤ 12; yellow ≤ 24", from S2's `_effective_limits`) and `judgment_note`. Extends P2-A item 1. | **P1 (cheap, high value)** |
| **N2** | **Defined-term glossary.** | The prompt says "adapt to this contract's own defined terms" but sends none. | Extract terms at redline time with a regex (`"X" means`, `(the "X")`). This found all 7 terms in every fixture form and 5–20 per seed contract. Send the terms that appear in the clause or position text. P2-D then uses this list instead of guessing from capitalised words. | P2 |
| **N3** | **Party-role glossary for playbook language.** | Playbook text says "Halcyon"/"Customer", while contracts define them as "Processor", "Business Associate", "Vendor" and so on. | Pass the `contract_party.role_label` mapping to the model alongside the position language. Do not blindly substitute strings. Needs U8. | P2 |
| **N4** | **Re-check output with S2's own pure functions.** | A redline must not re-trigger the rule it fixes. | Run the phrase and regex red-line matcher (with the negation guard) and `parse_parameter_value` + `zone_for_parameter` (with context overrides) over the replacement and every alternative. The replacement must come out green, and each alternative no worse than its rung's zone. Warn `breaching_value_retained` if the flagged value is still present. Fill `[X]`/`[amount]` placeholders from `contract_field` via `field_key`, or warn. Extends P2-D. | P2 |
| **N5** | **Cross-reference integrity.** | Seed contracts have 9–41 `Section N(.M)` references each. | References in the replacement must be a subset of those in the original plus the position text, and must resolve against `section_number` (needs U2). Skip `Article N of GDPR`-style references. Extends P2-D. | P2 (after U2) |
| **N6** | **Insertion redlines for missing clauses, with no LLM.** *(Measured in §R5: 66% of seed flags and 55% of fixture flags are false at HEAD, so N6 stays off.)* | `missing` flags (`clause_id=None`) are dropped today. | Build the new clause from rung-0 language for the rules in `required_rule_keys`. Store `clause_id=NULL`, a single insert as the tracked change, and an anchor (after the related clause, else before the signature block). For an issue that is present but not addressed, append the rung-0 sentence to that clause. **Gate:** do this only after S2's false-`missing` rate is measured on current code. It was the largest false-positive category in the Nov 18 verification (127 flags), and auto-inserting clauses for false misses does real damage. Firm stance only for `unverified_missing`. | P2 (gated) |
| **N7** | **Deterministic explanation.** | The model's explanation duplicates playbook text. | When a rule matched, build the explanation from the position `summary` plus the first sentence of `risk_rationale`, and drop `explanation` from the model schema. Extends P2-F. | P2 |
| **N8** | **Rung metadata on every alternative.** | The UI cannot gate yellow rungs or show give/get. | Attach `zone`, approver role key, `give_get` and `summary` to the active rung and each alternative, with no LLM. `internal_note` goes to the user only, never to the model or the counterparty. | P2 |
| **N9** | **Record withheld rungs.** | Rungs silently vanish when context keys are missing. | Use the existing `routing._match_with_missing_keys` to write `rationale.withheld_rungs=[{rung, missing_keys}]`, so the UI can say "fallback unavailable: deal_value_band unknown". | P2 |
| **N10** | **Target the sub-clause that contains the flag.** | A smaller rewrite means less interference by construction, and it is cheaper than P2-A. | Keep `redline.clause_id` at level 1. Choose the deepest child that fully contains the flag span, send only its text, rebase the offsets to `target.char_start` (extends P1-A), splice the result back into the level-1 text, and record `rationale.target_clause_id`. **Evidence is from fixtures only:** live clauses are seeded level-1. Validate after the seeds go through the new ingest. | P2 |
| **N12** | **Per-clause input hash.** | `run.input_hash` changes when any clause changes, and it omits context. | Hash `target.text_sha256` + the addressed flags' rule/position/parameter values + offered position ids + pinned version ids + stance + NMS string + prompt version. Use `run.input_hash` only as a coarse "nothing changed" check. Extends P2-F. | P2 |
| **N13** | **Carry decisions across runs.** | On a real S2 rerun, the flag ids are new. | Before generating, look for a decided redline from the previous run with the same `(clause_key, rule_key, red_line_id)` and the same clause text hash, and copy it forward or skip. Exact-match only until X2 makes `clause_key` stable. Extends P1-C. | P2 |

### New capability (P3) — N11, N14, N15, N16 and N17 decided on 2026-12-05 (Part C Decisions log)

| ID | Item | Notes |
|---|---|---|
| **N11** | **Stance × zone policy.** | Today stance changes only the queue and the prompt wording. Suggested default: Firm offers green rungs only; Balanced offers green and yellow; Light opens at the highest offerable green rung; never offer a rung outside green/yellow. |
| **N14** | **Counterparty response detection on the next version** (after X1/X2). | For each matched `clause_key` on v2: if the v2 `text_sha256` equals the hash of our accepted v1 replacement, they took it; if it equals the original, they ignored it; otherwise they countered. This is the *real* counterparty signal for negotiation memory (see P1-F semantics). Decide whether it writes `decision_event` rows or a separate outcome table. |
| **N15** | **Post-redline residual risk.** | Residual zone = the worst of: the accepted rung's zone; a Layer 1 red-line re-scan of the new text; and a parameter re-parse. Store it in the rationale. Compute a projected contract worst-zone at read time, and never write S2's `risk_score`. A green residual on accept could withdraw the gate's open request. |
| **N16** | **Template-diff alternatives.** *(Re-sized in §R8: only about 20% of rungs are near-templates, so the saving is about 10–20% of output tokens.)* | Rungs are templates. Word-diff canonical rung 0 against rung n, then apply that diff to the model's adapted rung 0 via P2-A's anchor apply. Call the LLM only when an anchor fails. If every defined term in rung 0 already exists in the contract, use the position language verbatim with no LLM call. This cuts most of the alternatives' output tokens (redlines were about 60% of the verification run's cost). |
| **N17** | **Offline S3 eval from `rule_test_case`.** | Use S2's evaluator as the oracle: the redlined text should score "no finding", or the expected rung. |
| — | **DOCX export correction to P3.** | The original file is at `contract_version.object_key`. Canonical text differs from the DOCX (tables as markdown, hyphens joined, headers removed, Word numbering written as text). So anchor on P2-A's `find` strings with whitespace, quote and hyphen normalisation. This works only when `source_format=docx`; PDF uploads need an appendix or a generated DOCX. |
| — | **Page numbers on the redline.** | Add the target clause's `page_start`/`page_end` to `RedlineDTO`. Bounding boxes can come later from the stored `parse.json`, with no schema change. |

---

## B4. Data-model changes for S3 (Part B)

**`redline`** (one migration, numbered from the real head):

- **New nullable columns:**
  - `contract_version_id`, backfilled via `analysis_run.contract_version_id`.
  - `clause_key`, from the flag.
  - `target_clause_id` (N10).
  - `playbook_version_id` (C6).
- **Must land before X1.** Once new versions get clauses, `POST /redlines` would otherwise redline the stale version: `get_current_run` and `get_clause(id)` both ignore the version. `generate_for_flags` must return 409 or skip any flag whose `contract_version_id` isn't current.
- **Unique indexes,** replacing P1-C's original proposal:
  - `(analysis_run_id, clause_id) WHERE clause_id IS NOT NULL`
  - `(analysis_run_id, flag_id) WHERE clause_id IS NULL`, for insertion redlines.
- **`rationale` keys** (JSONB, no migration): `skipped_reason`, `withheld_rungs`, `ladder_notices`, `addressed_flag_ids`, `validation_warnings`, `input_hash`, `target_clause_id`, `related_moves`, `full_rewrite`, `residual_zone` (N15).

**`playbook_exception`:**

- **Superseded by §R3:** a `dedup_key` column, unique on `(contract_id, dedup_key)` for open and approved rows. The `(contract_id, rule_key, clause_key)` form proposed here would collide on red-line flags with a null `rule_key`.
- Rows created on accept carry `flag_id`, `parameter_values`, `sla_due_at` and the approver from the shared service.

**`decision_event`:** no schema change. Write one row per addressed `rule_key` (C5).

---

## B5. Upstream asks

| ID | Owner | Ask | Unblocks |
|---|---|---|---|
| U1 | DP | Key raw Extend output by version or ingest run (`ingest.py:250-251`). | X1 |
| U2 | DP | Store the child label as a full path in `section_number` (`11.1`, `2(a)`) and set `title` for numeric children (`sections.py:375-386`). | N5, X2 child matching |
| U3 | DP (optional) | Extract defined terms at ingest. | N2 (it can compute them on the fly until then) |
| U4 | DP | Derive `deal_value_band` from the extracted `total_value_amount` when the user gave none, and `data_sensitivity` from `regimes`. Decide a source for `counterparty_tier`. | C1 (withheld rungs) |
| U5 | Playbook | `routing.resolve_pinned(version_ids, context)`. Make `effective_limits` and the red-line matcher public. Add an `offerable_positions(context)` helper that reports missing keys. | C6, N4, N9 |
| U6 | DP | `reprocess?force=true`: refuse while decided redlines exist, or delete only `proposed` ones. | C8 |
| U7 | Playbook | CHECK constraints on `rule_position.zone`/`kind`. Partial unique indexes on one preferred per rule and on `(rule_id, rung)`. On write, enforce that a yellow rung has an approver and a non-negotiable rule has 0 fallbacks. `merge_rule_strictness` must strip fallbacks when it sets `negotiable=False`. | C1, N8 |
| U8 | Ops / DP / S2 | **Superseded by §R4.** Setting the env var alone still leaves the derived party role `mutual` on 12 of 12 seed contracts. Set `OWN_ORG_NAMES` in `.env` and in the deploy environment. Fix the replay fixture's name mismatch ("Halcyon Care" vs "Halcyon Systems, Inc."). | P1-F, N3, NMS on real uploads |
| U9 | Playbook | Add `rule_position.parameter_values` (e.g. `{cap_months: 18}`). This is the S2 plan's §B5.1, which never landed. | Fully deterministic rung choice (C3), number substitution, exact exception reuse |
| U10 | S2 | Extend `FlagDTO` with `needs_review`, `needs_judgment`, `clause_key`, `clause_type`, `analysis_run_id`, `playbook_version_id`. Write `flag.playbook_version_id` and `flag.review_run_id`. Keep all extracted parameter values, not just the deciding one. | C2, C6, N4 |
| U11 | S2 | Add `contract.context`, `party_role`, `counterparty_id` and the reuse setting to `input_hash`. Match CA-N16 reuse on `(rule_key, rung)` plus the deciding parameter, not on `position_id`. Scope the risk-score read to the current run. | C6, C7 |
| U12 | S2 | Fix X0 (flag dedupe and the unique index). Correct the false `clause_key` carry-forward comment at `service.py:539-546`. | Everything |

**Owner for X3 (the exception approval endpoint):** the Playbook pillar. Design in §R3.

---

# Part C — Root causes and fixes for the cross-stream blockers and owner-decision items

**Basis:** five more read-only research passes, each with git-history tracing and offline prototypes against the seed contracts and the replay fixtures. Prototype scripts are in the session scratchpad and are not part of the repo. Live-DB numbers stay illustrative (X6).

## Decisions log (resolved 2026-12-05)

The owner accepted every recommendation below. Each section's decision marker now reads **Decided**. These items are no longer pending.

| # | Item | Decision |
|---|---|---|
| D1 | R6 / N11 | Firm offers **green rungs only**. Balanced and Light offer green and yellow. |
| D2 | R6 / N11 | Toggle **can** reach rungs hidden by the stance, **with an explicit confirmation**. Accepting one still opens an exception. |
| D3 | R6 / N11 | Under Firm, a green flag with nothing better than rung 0 is **skipped**, unless negotiation memory shows this counterparty accepted rung 0 before. |
| D4 | R6 / N11 | Light opens at the **most-conceding offerable green rung**, otherwise rung 0. |
| D5 | R1 | An amended contract that is already `executed` **stays `executed`** when a new version is promoted. This follows the S2 plan's rule (C2): never regress a later status. The new version is still promoted and analysable. Note: nothing in the code writes `executed` today, so this is latent. |
| D6 | R3 | **Cross-function approval is denied**, even at a higher level: `cfo` cannot clear a privacy rung. `general_counsel` remains the universal override. |
| D7 | R4 | Own-org: **no silent inference**. A one-click "this party is us" **suggestion that needs explicit confirmation** is allowed, and confirming it writes the alias to `org_profile`. |
| D8 | R7 / N15 | A green residual **suspends** the open approval request rather than withdrawing it. The request closes when N14 confirms the counterparty took the text. A `partial` residual is shown as **"green\*"**. |
| D9 | R9 / N17 | The offline redline eval is **report-only**; it does not gate playbook publishing. The full judge uses **the same model tier as S2 extraction** until an evaluation shows parity for a cheaper one. |
| D10 | R2 / N14 | **Adopt** counterparty-response detection, once X1 and X2 land. |
| D11 | R8 / N16 | Size template-diff alternatives as a **10–20% output-token optimisation**. Rank it below N10 and N2, but build the eligibility table, because N15 reuses it until U9 lands. |

**Consequence for scheduling:** N11, N14, N15 and N17 move from "only on the owner's decision" to scheduled work, in the order given in §R10. The other §4 P3 items have not been decided and stay owner-decision items: DOCX export, jump-to-rung and the "modified" outcome.

**Still the owner's action, not a decision:** set `OWN_ORG_NAMES` in `.env` and in the deploy environment. This plan does not edit `.env`.

**Items covered here:**
- X1, X2 (including P2-H and N14), X3
- U8 (own org)
- N6 (false `missing`)
- N11, N15, N16, N17

Section IDs here are **R1…R10**, so they don't clash with Part B's collision IDs C1…C10. Plain `C<n>` references inside Part C mean Part B collisions.

**Status:** each item below states its root cause, then the fix. Owner decisions were resolved on 2026-12-05; see the Decisions log above. They are marked **Decided** in each section.

**Corrections to earlier parts:**
- The playbook counts in §B1 (184 rules, 358 fallbacks) were taken from the DB/version change sets. The seed YAML loaded with `seed.playbooks.validate.load_directory` has **130 rules, 247 fallbacks (86 green, 161 yellow), 7 non-negotiable rules and 790 rule test cases**. Use the YAML counts.
- The "rungs are templates" claim in N16/§B1 holds for only about 20% of rungs (§R8).

---

## R1. X1 — Uploading a new version never processes it

### Root cause

1. **`913ed90` / `ff86011` (2026-08-25):** `store_version` (T-032) was written as "store the file and its text, then flip `current_version_id`".
   - At that time clauses were keyed by `contract_id` only.
   - So a v2 silently showed **v1's stale clauses**, which hid the gap.
2. **`a6ba0c4` (2026-11-18, DP revamp):** this made the gap visible.
   - Migrations 016/019 made `clause.contract_version_id` NOT NULL, and readers switched to the current version only.
   - DP plan §5.7/§10 #7 deferred versioning to S7 on purpose. Task 3.5 swapped the parser for `extract_canonical_text` and "changed nothing else".
   - Stale clauses became **zero clauses**.
   - `run_ingest` was written for v1 only: hardcoded `v1/` raw keys, unconditional contract-level writes.
3. **S7 (Repository/Versioning) has never had an overhaul pass,** so nobody owned this.

### Defects at HEAD, beyond the plan's earlier trap list

- **A failed ingest of any version marks the whole contract `failed`** (`ingest.py:428-435`), which blocks analysis of a healthy v1.
- **`run_ingest` overwrites contract-level state unconditionally.** On every ingest it replaces:
  - parties (`replace_contract_parties`, deleted by contract)
  - `contract_metadata`
  - `title`
  - `canonical_text`, and so the full-text index
  - counterparty, type and context
- **There is no version status.** `ingest_run` is created *inside* the background task (`ingest.py:214`), so a process that dies before that line leaves nothing to sweep.
- **`sweep_stale` runs only at startup** (`main.py:29`). A host that sleeps and wakes within 15 minutes never sweeps.
- **Extend billing:** `store_version` makes its own upload plus a `parse_runs` call, separate from ingest's upload plus `extract_runs`. Adding ingest naively bills twice.
- **Readers that ignore the version:**
  - `get_current_run`: the v1 run stays `is_current` after v2.
  - `version_comparison`
  - `precedent_search` (duplicates across versions)
  - `qa_cache`
- **Nothing in the code ever writes contract status `redlined` or `executed`.**

### Fix (no migration needed; version status is derived from `ingest_run`)

1. **`run_ingest(..., *, run_id=None)`:** reuse a pre-created `running` row when one is passed. The v1 and reprocess callers don't change.
2. **Promote in the same transaction as the clause write.**
   - Lock the contract row (`FOR UPDATE`).
   - `promote = version_id == current_version_id or version_number > current.version_number`. The second condition means a late v2 can never roll back over v3.
   - **Always write:** clauses, signatories, fields, and the version's text and page count.
   - **Only when promoting:**
     - parties, metadata, type, `canonical_text`, counterparty, context, `current_version_id`
     - status `ready`, except a contract already `executed` stays `executed` (**Decided**, D5)
     - title, for v1 only
     - demote `analysis_run.is_current` for runs on other versions
     - clear `qa_cache`
   - With the old run demoted, `get_current_run` returns None. So `POST /redlines` refuses a stale version, which covers most of §B4's "must land before X1" requirement.
   - Analysis is **not** re-run automatically (LLM cost, and X4).
3. **Failure path:** set the contract to `failed` only if this version is current. Otherwise only `fail_run`, and the previous version stays current.
4. **X2 hook:** call `match_clauses` between `build_result` (`ingest.py:268`) and `replace_clauses` (`:285`), using the existing `parent_version_id` (C2).
5. **Raw keys (U1):** `contracts/{cid}/v{n}/runs/{run_id}/{extract,parse}.json`.
6. **Rewrite `store_version`** (`repository/service.py:22-106`), in order:
   1. `validate_upload`, then lock the contract row.
   2. Return 409 if the contract is `processing`.
   3. Fail any `ingest_run` that has been `running` for more than 15 minutes. If a live one remains, return 409 `version_in_progress`. Exception: the same sha256 as the pending upload returns the existing row, so a double-click is idempotent.
   4. Return 409 `duplicate_version` if the sha256 equals the current version's.
   5. `n = MAX + 1`. Set `parent = current_version_id` (not MAX, so a failed v2 is never v3's parent).
   6. Insert the version with `object_key = contracts/{cid}/v{n}/{safe_filename}`, plus a `running` `ingest_run`, then commit.
   7. Store the file with `await asyncio.to_thread(storage.put)`.
   8. **Delete `extract_canonical_text`** and its tests. That leaves one upload and one Extract per version.
7. **Route:** return **202**, then `background_tasks.add_task(run_ingest, factory, cid, vid, run_id=...)`. `ContractVersionResponse` gains `status`, `status_reason` and `is_current`, taken from the latest `ingest_run`. Clients poll the existing versions GET.
8. **Extend `sweep_stale` to `ingest_run` rows `running` for more than 15 minutes.** Run it at startup **and lazily** when versions or document details are read. Extend's timeout is 300 s per phase, so 15 minutes is safe.
9. **Reprocess:**
   - Return 409 while a version is pending.
   - `force` deletes only the current version's runs, and is subject to U6.
   - S2: a run that finishes after a promotion must not be marked current, and `_find_reusable_run` is scoped by version.
10. **Follow-ons:**
    - `precedent_search` filters to the current version.
    - `version_comparison` reads each version's own clauses (C2).

### Risks and Decisions

- **Decided (D5):** an amended `executed` contract stays `executed`.
- **Known gaps:**
  - User field corrections on v1 are not carried to v2.
  - Obligations stay v1's until they are re-extracted.
  - v1 signatories lose their party link on promotion (SET NULL).

### Tests (`test_versioning.py`, `test_dp_ingest.py`, `test_repository_api.py`, using `FakeExtendClient`)

- Upload does not flip current and makes no Extend call.
- The route returns 202 and schedules ingest with `run_id`.
- Success promotes: all contract-level fields updated, old run demoted, `qa_cache` cleared.
- Failure leaves the contract and v1 intact.
- Out-of-order v3 then v2.
- Raw keys are per run.
- 409 while pending; idempotent on the same sha256; 409 on a duplicate of current.
- Stale sweep, at startup and lazily.
- `parent` = current.
- The v1 path is unchanged.
- The S2 race (finish after promotion).

**Owner:** S7 Repository/Versioning. U1 is DP's.

---

## R2. X2 — Stable clause identity (`clause_key` carry-forward), plus P2-H and N14

### Root cause

The rule was handed between pillars three times and never built.

1. **`a6ba0c4`** added `clause.clause_key`: migration 016 backfills `gen_random_uuid()` with a non-unique index, and `replace_clauses` sets `clause_key=uuid4()` (`clause_repo.py:118`).
   - The DP plan (§5.7, §10 #7) and `Data_Model.md:107` reserve carry-forward "for the versioning pillar" (S7).
2. **The S2 plan's DP ask #5** put it back on Document Processing.
3. **`6c9d065`** then wrote the false comment at `contract_analysis/service.py:539-546`.
4. **`aligner.py` (`8d73cce`) and `version_comparison.py` (`a1703e3`) have one commit each,** both from August, and were never revisited.
5. **Who relies on `clause_key` today:**
   - `flag.clause_key`, per run.
   - S2's flag unique index, which works within a run only.
   - `GET /documents/{id}/clauses`.
   - Every Part B consumer: `redline.clause_key`, the exception index, N13, N14, P2-H.

### Matcher (measured)

**Where it lives:** a pure function, `services/document_processing/clause_matching.py::match_clauses(prev, new) -> {ordinal: Match(clause_key, method, score, split_from_key)}`, with no DB access.

**Normalisation** (used for the norm-hash and fuzzy passes only):
- NFKC quotes and dashes.
- Strip leading labels: `11.1`, `(a)`, `(iv)`.
- Replace cross-references with `section #`.
- Collapse whitespace and lowercase.

**Passes.** All matching is one-to-one. Ties go to the higher `fuzz.ratio`, then the smaller ordinal distance.

1. **Level 1:**
   1. `text_sha256` exact.
   2. **Normalised-text hash.**
   3. Normalised title, unique on both sides.
   4. Same type (not `other`) with `token_set_ratio ≥ 85`.
   5. Any type with `token_set_ratio ≥ 92`.
2. **Children, only within a matched parent, breadth-first:**
   1. Hash, then norm-hash, then fuzzy ≥ 85.
   2. Then a **local pass:** the best match in both directions, score ≥ 60, at least 10 points above the runner-up.
3. **Orphan children** (moved to another parent): any type, ≥ 92, global.
4. **Length guard:** min/max length ratio ≥ 0.25.
5. **Split annotation:** an unmatched new clause with `partial_ratio ≥ 90` against a longer previous clause gets `split_from_key`.

**Results.** Measured with production segmentation (`build_canonical` → `segment` → `type_clause`) on seed 01: 121 clauses, 14 synthetic mutations, 1,659 pairs.
- **Precision 0.9988, recall 0.9988.** The only errors are the split case, where the key goes to the longer fragment, which is by design.
- **Same-version reprocess reuses 121 of 121 keys.**

**Findings that change the earlier pass list:**
- **The norm-hash pass is required.** After a section is inserted at the top, raw `text_sha256` recovers only 1 of 121 clauses because of renumbering. The norm-hash recovers 120 of 121.
- **The length guard must be 0.25, not 0.5.** At 0.5 it dropped true pairs where the counterparty appended text.
- **85/92 alone misses real counter-edits inside a section.** "Net 30→45" scores 84, "99.5%→99.9%" scores 84, a cap rewrite scores 78. The local 60/margin-10 pass catches these.
  - 55–70 is a plateau.
  - 50/5 produced a false positive (9.3 data retrieval ↔ 9.4 sub-processors).
  - So **use 60/10**.
- **Impostor scores** (the best cross-section score in same-template pairs) have p99 75–83 and a max of 90. That supports 85 for same-type and 92 for any-type.
- **Template-sibling proxy pairs** matched 119/126, 81/86 and 79/90, with no clear false match.

### Hook and schema

- **In `run_ingest`,** before `replace_clauses` deletes:
  - `prev` = this version's own rows, for a same-version reprocess, so it reuses its own keys.
  - Otherwise `prev` = the `parent_version_id` rows, so keys carry forward transitively.
- `replace_clauses(..., matches=None)` takes `clause_key` from the match, or `uuid4()` when there is none.
- **Migration:**
  - `clause.match_method text NOT NULL DEFAULT 'new'`, with a CHECK over `new`, `hash`, `norm_hash`, `title`, `fuzzy_type`, `fuzzy_any`, `fuzzy_local`, `orphan`.
  - `match_score real NULL` and `split_from_key uuid NULL`.
  - A **unique index on `(contract_version_id, clause_key)`**. Today's index is non-unique.
- **Fix the false comment** at `service.py:539-546`.
- **After U2 lands** (child `section_number`), add a relative-label pass for children.
- **Recovery for Part B's C9:** with stable keys, a reprocess can re-link `redline.clause_id` by `(contract_version_id, clause_key)`, so toggle and refine recover instead of returning 409.

### P2-H redesign of Version Comparison (replaces P2-H's earlier fix list)

- **Load clauses per version.** Use `get_clauses_for_contract(version_id=v_a / v_b, level="all")`. Return 409 `version_not_processed` when a version has no clauses (until X1 lands).
- **Changes to `aligner.align`:**
  - Key on `clause_key`.
  - Compute "unchanged" on normalised text, and expose `renumbered: bool`. Raw text would mark almost everything `modified` after an insert at the top.
  - Add `moved`, using a longest increasing subsequence of old ordinals per level and parent. Measured: the LIS flags nothing for insert-at-top or delete, and flags exactly the two moved sections in the move case.
  - Emit deletions at their old position.
- **Diff each modified pair with the word-mode `differ.diff`** (P2-B), `Diff_Timeout=0`. Parents are diffed on their own lead-in text only, so a child edit is never reported twice.
- **New response:**
  - `clauses[]`, each with: `{clause_key, change: unchanged|modified|inserted|deleted|moved, renumbered, old, new, parent_key, level, changes[] (clause-relative offsets)}`
  - plus `match_method` and `summary_counts`.
  - Drop `global_changes`.
- **Consumers:** the only live one is `workflows/version_semantic_summary.py:38-43`; update it. The deprecated frontend's `ChangeSet` type never matched the backend anyway.

### N14 — Detecting the counterparty's response (now designed; still P3 on the owner's decision)

- **Prerequisites:** §B4's `redline.clause_key`/`contract_version_id`, plus X1.
- **Inputs:** only redlines from v_n that our reviewer accepted, using `final_text`. Rejected redlines were never sent.
- **Classify against the clause with the same `clause_key` in v_{n+1}.** First rewrite cross-references through the key map; don't blank them, or a retargeted reference would be missed.

  | Comparison | Result |
  |---|---|
  | Equals our final text | `accepted` |
  | Equals the original | `ignored` |
  | All original→final hunks present (with 3 tokens of context) | `accepted_with_changes` |
  | Some hunks present | `partially_accepted` (record the ratio) |
  | No hunks present | `countered` |
  | `clause_key` unmatched, nothing found among unmatched siblings under the matched parent (floor 50) | `removed` |

  All six classes are verified on prototypes.
- **Storage:** in `decision_event`, which is what the view already reads.
  - New columns:
    - `actor text NOT NULL DEFAULT 'reviewer' CHECK (actor IN ('reviewer','counterparty'))`
    - `redline_id`, `contract_version_id`, `clause_key`
    - `response_detail jsonb`
  - A partial unique index on `(redline_id, contract_version_id) WHERE actor='counterparty'`.
  - Map onto the existing outcome CHECK: accepted→`accepted`; ignored→`rejected`; everything else→`countered`, with the fine-grained kind kept in `response_detail`.
  - Trigger it after a successful ingest of a version that has a parent.
- **Negotiation memory** (the second step of P1-F; do it only once N14 writes events):
  - Filter `counterparty_pattern` to `actor='counterparty'`.
  - Reviewer statistics move to a separate view.
  - `build_nms_context` labels each source correctly.
  - This is what finally makes negotiation memory measure counterparty behaviour.
- **Decided (D10):** adopt N14 once X1/X2 land. It is the only real counterparty signal the system can get.

### Tests

- **Matcher:**
  - identity reuse
  - insert at top keeps all keys
  - move; split and merge; number edits; heading rename; deletion
  - a within-parent counter at about 75
  - the 9.3/9.4 near-miss stays unmatched
  - the length guard
  - keys unique per version
- **Integration:**
  - reprocess keeps keys
  - v2 inherits keys from v1
  - S2's index holds across a reprocess
- **P2-H:**
  - insert at top gives no `moved` and one insert
  - move
  - delete at its old position
  - insert on a boundary
  - determinism
- **N14:**
  - the six classes
  - a retargeted cross-reference reads as countered
  - idempotent re-detection
  - rejected redlines are excluded
  - the view filters on actor

**Owner:** S7 Repository/Versioning, for the matcher hook, P2-H and N14's trigger. N14's classifier and the negotiation-memory side are S3's.

---

## R3. X3 — No way to approve or reject an approval request

### Root cause

1. **`451ef3c` (Playbook):** created `exception_repo.py`, the model and `_create_exception_for_acceptance`. The repo's docstring defers the `requested → approved/rejected/expired` transitions to "task 4.8's playbook API work".
   - Playbook impl §4.8 covers versions, child CRUD and *read-only* role and policy lists. It never mentions exceptions.
   - §4.6 only *creates* `requested` rows.
2. **`c7d272b`** deleted the plan docs, so the dangling reference was never caught.
3. **`6c9d065` (S2):** built the gate producer (CA-N15) and the reuse consumer (CA-N16, which reads `status='approved'`), assuming the middle existed. S2's "task 4.6" numbering also collides with the Playbook's.

### Current state

**`playbook_exception`:**
- No CHECK on `status`, and no unique index.
- No `clause_key`, `rung`, decision note or decided role.
- `required_info` is typed `dict`, but the seed writes a list and the frontend expects `string[]`.

**Approver data:**
- `approver_role.level` is **not a total order**: `cfo` and `general_counsel` are both 4, and four roles from different functions share level 2.
- `_resolve_approver` returns **one** approver for the whole worst-zone set, so a single block flag makes every row GC-only.
- With red as the worst zone, yellow flags get no rows at all.

**DB CHECKs:**
- The `decision_event.outcome` CHECK forbids an `approved` value.
- `review_run.gate_decision` allows `needs_approval`, but the frontend type does not.

**Auth:** there is none — no users, no JWT, no current-user dependency. The PRD's Non-Goals exclude auth and RBAC: "approvers are recorded as text or role keys".

### Fix

**Owner:** the Playbook pillar, which owns the authority and outcomes tables. S3 and S2 consume it through a shared resolver.

**Layout:**
- `services/approvals/resolver.py`: the per-flag approver and floor, moved out of `gate._resolve_approver*`. Both the gate and `operations` call it (C7).
- `services/approvals/workflow.py`
- `api/routes/exceptions.py`
- `schemas/exception.py`

**Migration:**
- Backfill `dedup_key`, then collapse duplicate open rows on `(contract_id, dedup_key)`. Keep the newest and mark the rest `withdrawn`.
- Add `clause_key`, `rung`, `floor_role_key`, `decided_role_key`, `decision_note`, `decided_by`, `decided_at`. Backfill from `approved_by`/`approved_at`.
- `CHECK status IN ('requested','unassigned','approved','rejected','expired','withdrawn')`.
- **A `dedup_key text NOT NULL` column**, computed by the shared resolver as `rule_key or 'rl:'+red_line_id or 'flag:'+flag_id`, joined with `clause_key or 'contract'`.
- A unique index on `(contract_id, dedup_key) WHERE status IN ('requested','unassigned','approved')`.
- **Why not `NULLS NOT DISTINCT` on `(contract_id, rule_key, clause_key)`:** it would repeat X0's bug. Every global or playbook red-line flag has a null `rule_key`, so two different red lines on one clause would collide, and so would missing-clause exceptions with a null `clause_key`.
- The live Neon DB runs Postgres 16.16, so partial and `NULLS NOT DISTINCT` indexes are available if ever needed.
- **This is the one definitive exception index.** It supersedes P1-D's and §B4's forms.
- Convert `required_info` to a list.

**State machine.** Every transition loads the row with `SELECT … FOR UPDATE`. Anything not listed returns 409 `invalid_transition`.

| From | Action | To |
|---|---|---|
| `unassigned` | reassign(role) | `requested` |
| `requested` | reassign(role ≥ floor) | `requested`, with the SLA recomputed |
| `requested` | approve | `approved` |
| `requested` | reject (note required) | `rejected` |
| `requested` / `unassigned` | withdraw | `withdrawn` |
| `approved` | expires_at passed | reads as `expired` |

- Approving an `unassigned` row returns 409 `no_approver`.
- `rejected`, `expired` and `withdrawn` are terminal.

**Role rules.** The floor is computed per row from that row's own flag or position.
- **Block red line or non-negotiable:** `acting_role_key` must be exactly `general_counsel`, otherwise 403 `insufficient_authority`.
- **Escalate red line, or yellow:** the assigned role, or the same `function` at a higher `level`, or `general_counsel` as a universal override.
- **Decided (D6):** deny cross-function approval even at a higher level, so `cfo` cannot clear a privacy rung.

**Identity:**
- Decision bodies carry `decided_by` (free text, required) and `acting_role_key`.
- **This is self-asserted.** It guards against mistakes and leaves an audit trail, but it does not stop someone acting in bad faith. Real enforcement needs auth, which the PRD puts out of scope.
- State this in the OpenAPI description and the docs.

**Required info:** approve takes `provided_info: {item: answer}`. Every item needs a non-empty answer, otherwise 422.

**SLA and expiry** (deterministic at read time, because there is no cron on free hosting):
- `overdue` and `overdue_by` are computed on read. Passing the SLA never kills a request.
- An approved row past `expires_at` (recommended default: 12 months) reads as `expired`. This is materialised under lock on the next transition or list. S2 reuse already excludes it.

**Endpoints (`/api/exceptions`):**
- `GET /exceptions?status=&role_key=&contract_id=&review_run_id=&overdue=&zone=`, sorted by `sla_due_at`.
- `GET /exceptions/{id}`
- `POST /exceptions/{id}/approve`
- `POST /exceptions/{id}/reject`
- `POST /exceptions/{id}/reassign`
- `POST /exceptions/{id}/withdraw`
- `GET /contracts/{id}/exceptions`: the repo already has this; it just needs exposing.

**Effects of a decision:**
- **`review_run.gate_decision` is not modified;** it is the historical record. The run DTO gains a derived `approval_state` (`pending|cleared|rejected`). `cleared` requires every non-green flag to be covered by an approved or pre-approved exception, and at least one row to exist, so a quality-failure run with zero rows is never `cleared`.
- **The gate must create rows for all non-green flags, each with its own approver,** not just the worst-zone set.
- **Redline:** a redline accepted before approval stays `accepted`. Its DTO shows `exception_status`. A rejection surfaces "approval rejected, redline must be revised", with no automatic revert.
- **No `decision_event` row:** the CHECK forbids it. The audit trail lives on the exception row. An optional `exception_event` history table can come later.
- **S2 reuse starts working automatically** once both producers copy `parameter_values`, `clause_key` and `rung`, and matching moves to `(rule_key, rung)` plus the deciding parameter (U11).
- **Frontend:** add `needs_approval` to `GateDecision` (`frontend/lib/api/types.ts:36`). Queue rows reuse the `gate-reason.ts` shape. `frontend_v2` has no UI yet (X7).

### Tests

- Every transition, plus a 409 for each disallowed one: double approve, and approving `unassigned`.
- Block and non-negotiable: `commercial_counsel` and `cfo` get 403; `general_counsel` passes.
- Yellow: same function at a higher level passes; cross-function is denied; the GC override passes.
- The floor is per row: on a contract with one block flag and one yellow flag, the yellow row can be approved by its own role.
- Reassign below the floor returns 409.
- 422 for missing required info, and for a rejection with no note.
- `overdue`, with a frozen clock.
- An approved row past `expires_at` reads as `expired` and is excluded from S2 reuse.
- The migration collapses duplicates and enforces the unique index, including with a NULL `rule_key`.
- Gate and accept dedupe: one row, carrying `parameter_values` and `flag_id`.
- End to end: approve, re-analyse, and the flag reads `pre_approved` even after a republish.
- `approval_state` derivation.
- `gate_decision` unchanged.
- Concurrency: two approvals give one success and one 409.
- List filters.

---

## R4. U8 — Own-organisation identity (setting `OWN_ORG_NAMES` alone is not enough)

### Root cause

1. **`a6ba0c4` (DP §5.6 / F4, "don't guess the counterparty")** made own-org an env setting (`core/config.py:137`). It is read at `ingest.py:267`. `assign_roles` (`parties.py:76`) returns `own_org_not_configured` and leaves every party as `other`.
   - There is no org or settings table.
   - `party.is_own_org` exists (migration 017), but **nothing writes it**.
2. **Downstream effect when no party is `own`:**
   - `contract.counterparty_id` is NULL, so negotiation memory is empty.
   - `derive_party_role` returns `mutual` with `guessed=True`, and the `guessed` flag is thrown away at `review_pipeline.py:84` and `redlines.py:72`.
   - `routing._party_role_matches` treats `mutual` as a wildcard **only on the playbook side**, so a `mutual` input **drops every vendor- or customer-scoped agreement playbook**.
3. **A second defect, independent of the env var:** the own party's `role_label` is often its defined term. That can be "Halcyon", "Processor" or "Business Associate", and none of these are in `_ROLE_LABEL_TO_PARTY_ROLE` (`party_role.py:25`).

**Measured:** 12 seed contracts, run through production `build_result` and routing offline.
- With `["Halcyon Care"]` set, own and counterparty are assigned correctly on 12 of 12, **but the derived role is still `mutual` on 12 of 12.**
- 9 contracts lose their agreement playbook: SaaS MSA 48 → 12 rules, vendor MSA 35 → 12, DPA 30 → 12.
- This silently undermines every S2 and S3 result on real uploads. **This is a bigger finding than the original U8.**
- The replay fixtures name "Halcyon Systems, Inc." but the test passes `["Halcyon Care"]`. All 4 fixtures return `own_org_not_found`, and the test passes because it asserts no roles.

### Fix

1. **Persisted org profile.**
   - Store it in a new single-row **`org_profile`** table (`legal_names text[]`, `aliases text[]`).
   - **Why not reuse `party`:** `party.normalized_name` is globally unique (`db/models/contract.py:28`) and party rows are shared across contracts. An alias row such as "Halcyon" would clash with, or be merged into, an extracted party of the same normalised name. Ingest then sets `party.is_own_org=true` on matched parties as a derived marker, so the existing column finally gets written.
   - Add `GET`/`PUT /api/settings/own-org` (`api/routes/settings.py`).
   - At startup, upsert the env names once, idempotently. The env value becomes the default only.
   - Ingest reads names from the DB and falls back to env.
2. **Matching.**
   - Use `normalize_party_name` plus aliases, with a **word-bounded** `startswith` at `parties.py:111`. Today "acme" matches "acmecorp", and an alias "Halcyon" would match "Halcyon Capital LLC".
   - rapidfuzz `token_sort_ratio ≥ 95` may be used only as a reported assumption, never as a silent assignment.
3. **When nothing matches, leave it unassigned and warn loudly.** Do not guess; this follows the DP plan's own "don't guess the counterparty" rule.
   - Emit an ingest warning `own_org_not_found`, an `assumptions` entry on the analysis, and a banner-level field on the contract DTO.
   - Optionally, offer a **suggestion that needs explicit confirmation** (one click: "this party is us"), which writes the alias to `org_profile`.
   - The suggestion is the party that appears across the most of the user's contracts. Never the "role label = own short name" heuristic: most contracts define *both* parties by short names, so it can pick the counterparty.
   - **Why not infer silently:** a wrong own-org flips every direction-sensitive rule, which is worse than leaving it unassigned.
   - **Decided (D7):** suggestion-with-confirmation is allowed, but never automatic.
4. **`derive_party_role` (`party_role.py:52`):**
   - Map processor and business associate → vendor, and controller and covered entity → customer.
   - If the own label is a name, **invert the counterparty's label** (Customer → vendor, Vendor → customer, Controller or Covered Entity → vendor).
   - Use `paper_origin` + `contract_type` defaults last.
   - Surface `guessed` into `assumptions` instead of discarding it.
5. **Visibility:**
   - A startup warning when no own org is configured.
   - `own_org_configured` on `/health`.
   - An ingest warning count.
6. **Fixtures:**
   - `test_dp_pipeline_replay.py:43` → `["Halcyon Systems"]`, and assert the roles.
   - Make `.env.example:68` match the deployment.
   - **Ops action for the owner:** set the value in `.env` and in the deploy environment. This plan does not edit `.env`.

### Tests

- `assign_roles`:
  - word-boundary negatives ("Halcyon Capital")
  - an alias hit
  - no match → unassigned, with the warning and no silent inference
- A table test for `derive_party_role` over the 12 seed label pairs, expecting 12/12 against `expected.yaml`.
- An inferred vendor role resolves `saas_msa_vendor`.
- The replay test asserts a non-null counterparty.
- The settings round-trip, and idempotent env seeding.

**Owner:** Document Processing for parties and settings; Contract Analysis for `derive_party_role`. **It belongs in Wave 0 next to X0,** because S2 and S3 results on real uploads are wrong without it.

---

## R5. N6 gate — False `missing` flags (insertion redlines stay disabled)

### Measured at HEAD

Method: the real `run_layer1`/`_check_missing` with the migration taxonomy, judged by operative-phrase search with a hand check of the ambiguous cases.

| Set | Flags | False | False rate |
|---|---|---|---|
| Seed, 12 contracts | 99 | 65 | 66% |
| Extend fixtures | 11 each | 6 each | 55% |

- Of the seed's red `missing` flags (the N6 candidates), **59 of 90 are false**.
- The false families are notices, amendment, assignment, entire agreement, breach notification and force majeure, plus a few others.
- The seed run used synthetic parse blocks, so treat 66% as approximate. The fixtures (real Extend output) confirm the mechanism.
- S2 task 2.5 ("grade missing by evidence") landed, but it downgraded only 9 of the 99 flags.

**Verdict: N6 must not be enabled.**

### Root causes still at HEAD

1. **Sub-clauses inherit their parent's type** (`clause_typing.py:200`). Untitled run-in children under "GENERAL PROVISIONS" become `other` with `type_source=dictionary`. The same inheritance hides breach notification and sub-processors under `data_protection`.
2. **The evidence check never reads the body.** `_other_clause_evidences_family` (`layer1_structural.py:559-563`) uses the body only when there is no heading. `other_clauses` (line 616) is level-1 only.
3. **Children have no `section_number`** (U2), which also removes anchors for insertion.
4. **A naive full-text gate fails both ways.** It kept 11 of the 65 false flags but suppressed 17 of the 34 true ones. Causes: headings with empty bodies, and defined terms or cross-references that count as evidence.

### Fix (root cause first, owned by Document Processing / S2)

- **In `type_clause`:** when an untitled level≥2 clause sits under an `other`/`miscellaneous` parent, type it from its first sentence using per-family operative patterns. Store these in a new `clause_family.presence_patterns` JSONB, for example:
  - assignment: `may (not )?assign`
  - amendment: `amended only|no amendment`
  - notices: `notices? (shall|must) be (given|in writing)`
- Set `issue_keys` on parents.
- Exclude definitions, recitals and the preamble.

### N6 gate (deterministic)

**Insert a clause only when all five hold:**
1. The flag is red `missing`, never `unverified_missing`.
2. The family is on a per-family allowlist.
3. An operative-pattern search over the bodies of every level≥2 and `other` clause, excluding definitions, recitals and the preamble, finds nothing.
4. Any heading that matches the family has a body under 40 characters. That case is treated as missing but routed to **append**, not insert.
5. No `section_not_anchored` warning names the family.

**Partial absences** (required rules inside a family that is present) take the append path or go to Layer 2.

**Enable threshold.** About 34 true misses are too few to prove a false-positive rate under 5%.
- Require **zero false inserts** across the seed contracts and fixtures.
- Add a hand-labelled `seed/contracts/data/halcyon/missing_expected.yaml`, labelled independently of the patterns.
- Enable families one at a time.

**Insertion design:**
- **Anchor:** after the last level-1 clause whose family is adjacent in taxonomy order; else before `signature_block`; else after the General section.
- **Number:** the next top-level number, or `N.(last+1)` when appending into General. Never renumber, and do not rewrite cross-references.
- **Text:** rung-0 language for each `required_rule_keys` entry, in rule_key order, with party names taken from the `contract_party` role map (needs R4).
- **Storage:** `clause_id=NULL`, a single insert as the tracked change, and the `(analysis_run_id, flag_id)` unique index.

### Tests

- Typing: the 17.x run-in children get assignment, amendment, entire agreement, force majeure and notices.
- Layer 1 regression on the four fixtures: missing = {audit, compliance, insurance, subprocessors, suspension}.
- A seed-harness CI test against `missing_expected.yaml`, asserting zero false inserts from the gate.
- The 08 "SAFEGUARDS" empty-body case gives append, not insert.
- Insertion shape: anchor, number, single insert.

---

## R6. N11 — Stance × zone policy

**Evidence:**
- The PRD and Architecture define stance only as "Light/Balanced/Firm" and never say which rungs each may offer. Today stance is a severity filter plus prompt wording.
- Every seed ladder is ordered green rungs first, then yellow:

  | Ladder shape | Rules |
  |---|---|
  | green → yellow | 84 |
  | yellow → yellow | 37 |
  | green → green | 1 |
  | yellow ×3 | 1 |
  | none (non-negotiable) | 7 |

- On the 38 deviating findings in the seed contracts:

  | Stance | Context as given | Context stripped (today, before U4) |
  |---|---|---|
  | Firm | 21 with alternatives, 9 soft-empty, 8 hard-empty | 21 / 4 / 13 |
  | Balanced | 30 with alternatives, 8 hard-empty | 25 / 13 hard-empty |

  So U4 alone decides whether 5 findings get alternatives.

**Recommended policy** (deterministic, in `select_offered_positions` / U5 `offerable_positions`). A rung is offerable when the rule is negotiable, its conditions are met, it is strictly better than `flag.position_id` (C3), and its zone is allowed by the stance:

| Stance | Zones offered | Opens at |
|---|---|---|
| Firm | green | rung 0 |
| Balanced | green + yellow | rung 0 |
| Light | green + yellow | the most-conceding offerable green rung, else rung 0 (on the seed: rung 1 for 84 rules, rung 0 for 45, rung 2 for 1) |

- **Light only queues red flags,** so this means "fix the red with the cheapest pre-approved move".
- **Hard-empty** (no rung exists at all) → C1: hold rung 0, toggle returns 409.
- **Soft-empty** (rungs exist but the stance hides them) is **not** C1. Record them as `withheld_rungs` with reason `stance`, separate from N9's missing keys. Toggle can step into them after a confirmation, and accepting one still opens an exception.
- Negotiation memory only changes wording; it never widens what is offered.

**Decided** (D1–D4; the accepted answer is in brackets):
1. Firm offers green only? [Yes. About 31% of negotiable rules then hold rung 0 by design.]
2. Can toggle reach rungs hidden by the stance? [Yes, with confirmation.]
3. Under Firm, does rung 0 count as "better" for a green flag? Without it, Firm skips every green flag, because 85 of 86 green rungs have nothing better except rung 0. [Skip, unless negotiation memory shows this counterparty accepted rung 0 before.]
4. Light opens at the most-conceding green rung? [Yes.]

**Depends on:** C1, C3, N9, U4, U5.

**Tests:**
- Firm on a green/yellow ladder offers only rung 1.
- Firm on a yellow/yellow ladder is soft-empty: with confirmation, toggle reaches rung 1; without it, 409 "needs confirm".
- A non-negotiable rule gives 409.
- Light opens at rung 1 on `payment.payment_terms`.
- A flag at rung 2 is offered only rung 1.

---

## R7. N15 — Post-redline residual risk

**S2 functions that are pure** (no DB, no LLM):
- `layer1_structural._find_red_line_matches`: phrase and regex red lines only.
- `parameter_values.parse_parameter_value` and `value_appears_in`.
- `evaluator.zone_for_parameter`. Context overrides must be passed as a list of dicts; `_effective_limits` silently skips model objects.
- `evaluator.evaluate_finding`
- `scoring.max_zone_for_flags`
- **None of these handles semantic red lines, and 92 of the 130 rules have one.**

**Probe:** re-zone each rung's own language against its declared zone.
- No rule's phrase or regex red line fires on its own positions, so the rescan is safe.
- Parameter re-parse is unreliable on whole text:
  - Single-parameter rules: 125 of 136 match leniently; strictly, 109 match, 21 mismatch and 28 can't be parsed.
  - Multi-parameter rules pick up stray numbers ("ISO 27001", "TLS 1.2", CFR citations).
- **Findings for other pillars:**
  - **S2 bug:** `personnel_training_frequency_months` is declared `value_type: duration_days`, `unit: months` (`dpa_processor_1_1.yaml:954-957`). The parser reads 12 months as 360 days and compares that with a limit of 12, so a compliant 12-month clause zones yellow. Fix the seed type, or make the parser honour the declared unit. **This affects live S2 results.**
  - **Possible playbook data errors** for the playbook owner:
    - Vendor insurance fallback 1 states US$3M cyber cover and is declared green, but the green limit is 5M.
    - Mutual NDA survival rung 2 is declared yellow, but its value zones green.
  - Always zone a rung with its own conditions as context. The SaaS cap rung 3 (36 months, yellow) is correct only under its "strategic" condition.

**Design:**
- **Storage:** `rationale.residual = {rule_key: {zone, basis, checks}}`, one entry per addressed rule (C5). `basis` is `partial` whenever the rule has semantic red lines; the zone is then a lower bound.
- **Residual zone** = the worst of:
  - the offered rung's declared zone, zoned under the rung's own conditions;
  - the phrase/regex red-line rescan;
  - presence checks rather than parsing:
    - the rung's value must appear in the text;
    - the breaching value must not (N4).
- **Where the rung value comes from:** U9 (`rule_position.parameter_values`). Until then, use the numbers swapped in the rung-0→rung-n word diff (C8).
- **Projected contract worst zone, at read time:**
  - Take the current run's flags.
  - Substitute the residual zone for flags addressed by accepted redlines.
  - Show proposed redlines as a separate "if accepted" projection.
  - Use `max_zone_for_flags`. Never write S2's `risk_score`.
- **Exceptions:** accepting a redline is an internal decision. A green residual **suspends** the open request rather than withdrawing it. The request closes when N14 confirms the counterparty took the text. Accepting a yellow rung still opens or updates the exception (Part B C7).

**Decided (D8):**
1. Suspend or withdraw on a green residual? [Suspend.]
2. Should a `partial` residual show as green? [Show "green*".]

**Depends on:** N4, U5, U9, C5, C7, N14.

**Tests:**
- Cap rung-1 text gives a yellow residual.
- A retained "36 months" gives red with a warning.
- A semantic-red-line rule gives `partial`.
- An accepted green residual lowers the projection.
- A proposed redline does not change it.

---

## R8. N16 — Template-diff alternatives (re-sized)

**Evidence:** a word diff of rung 0 against all 247 fallbacks, using diff_match_patch in word mode and cross-checked with difflib.

| Fallback rungs | Share |
|---|---|
| ≤3 changed spans and ≤15% of tokens (pure substitution) | about 11% |
| Within 50% of tokens | about 20–30% |
| More than 50% of tokens changed | 51–61% |

- The median rung changes 61% of rung 0's tokens.
- Only 14 of 123 rules have every fallback within ≤3 spans and ≤50%.
- Near-templates cluster in the SaaS MSA (39 of 73) and vendor MSA (23 of 48). They are rare in the DPA (4 of 36) and the mutual NDA (3 of 28).
- **The plan's "rungs are templates" was based on the exceptions (the cap and payment terms rules), not the norm.**

**Design:**
- **Eligibility:** computed once per (rule version, rung) at publish time, at ≤3 spans and ≤15% of tokens. Store the substitutions as `{context before, deleted, inserted, context after}`.
- **Transfer:**
  - Apply the substitutions to the final replacement text through P2-A's normalised finder, using 3 tokens of context per anchor.
  - Every anchor must match exactly once; otherwise call the LLM for that rung only.
  - Record `rationale.alt_source = template|llm|verbatim`.
- **Verbatim path (no LLM):** only when N10 replaces a whole sub-clause and N2 confirms the defined terms. It is marked `full_rewrite=true` and runs the N4/N5 validators.

**Savings:**
- Template transfer removes about 20% of the alternatives' tokens, which is roughly **8–10% of a redline call's output**.
- Whole calls disappear only for the 14 all-template rules and for verbatim-eligible clauses.
- The bigger lever is verbatim use where every term already exists. A rough check found 21 of 38 seed findings eligible. Measure it with N2's real glossary before committing.

**Decided (D11):** size N16 as a 10–20% output-token optimisation. [Rank it below N10 and N2, but build the eligibility table anyway, because N15 reuses it until U9 lands.]

**Depends on:** P2-A, P2-B, N2, N10, U9.

**Tests:**
- Cap rungs 1–3 transfer onto text adapted to "Vendor".
- A missing anchor falls back to the LLM.
- An anchor that matches twice is rejected.
- The eligibility table is deterministic.

---

## R9. N17 — Offline S3 evaluation from `rule_test_case`

**Evidence:**
- Fields: `sample_text`, `context`, `expected_outcome`, `expected_zone`, `expected_position_rung`, `expected_red_line_key`, `is_trap`.
- 415 cases describe a deviating clause: 152 fallback, 135 deviation and 128 red line. 121 have a context, 20 are on non-negotiable rules, and 3 are traps.
- Samples are single sentences (median 26 words).
- **The existing runner decides only 40 of the 790 cases without the LLM.** Its parameter check never fires on the seed rules, because it bails out whenever a rule has positions, and every seed rule does. So S2 has almost no deterministic judge.

**Design (`scripts/eval_redlines.py`, reusing the test route's loaders):**
1. **Input:** build a synthetic flag from each case's expected zone, rung and red line, with no S2 call. Run it through the N11/C1/C3 ladder selection.
2. **S3:** call `llm_call.generate_redline`, which is pure apart from the gateway. Use the fake gateway, the dev bypass, or a real batch.
3. **Cheap judge (no LLM):**
   - Template and verbatim outputs are compared exactly with golden text.
   - Adapted text must pass the N15 presence checks and the red-line rescan.
4. **Full judge (LLM, opt-in):** S2 extraction plus `evaluate_finding`, the same path the rule-test runner uses.

**Metrics:**
- Resolves to target: the replacement comes out none or green, and each alternative is no worse than its rung's zone.
- Rung fidelity.
- C1 compliance: no invented alternatives when the ladder is empty.
- Validator-warning rate.
- Traps: no redline produced.

One-sentence samples cannot measure interference or over-editing. Use the 38 seed-contract findings for those.

**Cost control:**
- Print the call count and require confirmation before spending.
- Stratified sampling.
- Cache on N12's hash.
- Use the batch API.

**CI subset (deterministic, no LLM):**
- Ladder, stance, C1 and C3 selection over all 415 cases.
- Template transfer against golden output.
- The N15 rung self-consistency check, which doubles as a playbook data lint.
- Recorded LLM outputs replayed through the validators.

**Decided (D9):**
1. Should the eval gate playbook publishing? [No; report only.]
2. Which model tier should the full judge use? [The same tier as S2 extraction, until an evaluation shows parity for a cheaper one.]

**Depends on:** N11, C1, C3, N4, N15, N16, N12, U10.

**Tests:**
- The harness runs offline with the fake gateway.
- The call count is printed before any spend.
- The deterministic subset is stable across runs.

---

## R10. Effect on sequencing (§7)

| Wave | Changes |
|---|---|
| Wave 0 | Add **R4 (own-org and party role)** next to X0. It decides which playbooks apply to real uploads. Also add the S2 seed-type fix for `personnel_training_frequency_months` (§R7). |
| S7 stream (parallel to S3 Waves 1–4) | **R1 (X1)**, then **R2's matcher hook (X2)**. The §B4 redline provenance columns must land before C1 is deployed. |
| Playbook stream (parallel) | **R3 (X3)**, after Part B's C7 shared resolver, which C3 reuses. |
| Wave 5 | P2-H as redesigned in §R2, then N14 (§R2). |
| P3 (now decided, D1–D11) | N11 (§R6) first, because it changes `select_offered_positions` alongside C1/C3 and is cheap. Then N15 (§R7), N17 (§R9) and N16 (§R8). |
| N6 (§R5) | Stays off until the DP typing fix lands and the labelled seed set shows zero false inserts per family. |
