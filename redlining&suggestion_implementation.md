# Redline & Suggestion (S3) — Implementation Plan

**Date:** 2026-12-05
**Companion to:** `redlining&suggestion_plan.md` (the why). This document is the how: tasks a sub agent can pick up one at a time.
**Item IDs** refer to `redlining&suggestion_plan.md`:
- **Part A** (audit fixes): P1-A…P1-F, P2-A…P2-K, P3 (§4), X0…X7 (§5 cross-stream items).
- **Part B** (integration with the overhauled Playbook, Document Processing and Contract Analysis pillars): C1…C10 (collisions), N1…N17 (new work), §B4 (data model), U1…U12 (upstream asks).
- **Part C** (root causes and fixes): R1…R10, plus the Decisions log D1…D11 (all resolved 2026-12-05).
- **Naming note:** Part C's sections are **R**1…R10. A plain **C**<n> anywhere (including inside Part C) always means a Part B collision. Where a later part says "superseded by" or "corrected by", the later part wins, and the tasks below implement the latest version.

**Authority:** if any other document disagrees with this one on ordering, ownership or the no-commit rule, this document wins. The related documents are `redlining&suggestion_status.md` (the old state; Part A §0 of the plan corrects it, and task 10.1 adds a corrections banner) and `redlining&suggestion_plan.md` (the why).

**Paths:** every code path below is relative to `backend/` unless it starts with `frontend/`, `frontend_v2/` or a repo-root document name.

---

## 0. Working agreement (applies to every task)

1. **No git writes.** Do not commit, push, stash, checkout, reset, rebase, or create branches or worktrees. The owner commits manually after everything is done. Edits go straight into the working tree on local `main`.
2. **Shared working tree, so file ownership matters.** Each task lists the files it **owns**. Edit only those, plus new files it creates. If a task needs a change in a file it does not own, stop and report it; do not edit it. Two tasks that list the same file are **never** run at the same time (see the conflict table in §2.3).
3. **Never revert changes you did not make.** Other agents work in the same tree. Read a file fully before editing it, and never "clean up" someone else's edits.
4. **Tests.**
   - Add or extend unit tests in `backend/tests/unit/` for every behaviour change. Use the fake LLM gateway (`tests/fake_llm.py`, class `FakeLLMGateway`). No live API calls, no network, no database.
   - Run only the test files named in the task (plus any you add), with a timeout. macOS has no `timeout` binary, so the command is:
     `cd backend && perl -e 'alarm shift; exec @ARGV' 120 uv run pytest tests/unit/test_render.py -q`
     Task 0.1 confirms or replaces this command; use whatever 0.1 records.
   - A full-suite run happens only in task 10.4.
   - Never claim a test passed without running it.
5. **Database.** Writing migrations is allowed; **applying** them to any database is not. Verify migrations with `cd backend && uv run alembic upgrade head --sql` (offline SQL) and by reading them. Never point tests or scripts at the remote database. A script that is meant to read a live database (task 2.2) is written and unit-tested by the agent and run only by the owner, or with the owner's explicit go-ahead, and then only inside a read-only transaction.
6. **Never edit `backend/.env`.** Setting `OWN_ORG_NAMES` (in `.env` and in the deploy environment) is the owner's ops action. `backend/.env.example` may be edited where a task says so.
7. **Principles.**
   - Deterministic code first. Use the LLM only where judgment is needed.
   - No local ML models and no heavy dependencies (free-tier deploy). `rapidfuzz` and `diff-match-patch` are already dependencies; nothing new is needed by any task here.
   - Do not change what the plan's §6 lists as verified working, except where the plan itself allows it: Part B's corrections (C1, C2, C3, C4, C10), P2-B's new diff *mode* (`differ.diff` keeps its offset bookkeeping), §R2/P2-H's changes to `aligner.align` (move detection, in-place deletions, `clause_key`), C7/§R3's changes to exception creation and approver resolution (the approver *chain order* stays as §6 lists it; it is resolved per flag), N11/§R6/D2's changes to `select_offered_positions` and toggle, and §R1/U11's changes to S2's run reuse and `input_hash`.
8. **Style.** Match the surrounding code. Run `uv run ruff check <files>` and `uv run ruff format --check <files>` on every file you touched. Keep comments to the non-obvious "why"; do not narrate task numbers in new comments.
9. **Report back** in this shape: files changed; tests added and their result (pass/fail counts, with the command used); each "Done when" item marked met or not met; anything you could not do and why; any decision you made that the owner should know about; any follow-up you noticed but did not do.
10. **Fail-safe direction.** When an input is unknown or ambiguous, choose the more cautious outcome: hold the preferred position rather than invent a concession, escalate rather than auto-apply, leave a party unassigned rather than guess, keep a decided redline rather than overwrite it, and record a `skipped` / `validation_warnings` / `withheld_rungs` entry rather than silently drop something. A silent omission or a silent guess is a defect.

---

## 1. Task format

Each task has: **Covers** (plan IDs), **Depends on**, **Owns** (files), **Context**, **Steps**, **Tests**, **Done when**, **Do not**, **Size** (S ≈ under 1 hour, M ≈ 1–3 hours, L ≈ more).

Cross-stream tasks also carry an **Owning pillar** line. The owner asked for them to be done in this plan, so they are real tasks, kept in their own stages (1, 7, 8, parts of 9) so the pillar that owns them can review them as a block.

---

## 2. Orchestration

### 2.1 Stages

| Stage | Theme | Can start | Needs from other streams |
|---|---|---|---|
| 0 | Baseline and test hygiene | now | nothing |
| 1 | Upstream blockers (plan Wave 0): X0, R4/U8, the training-frequency seed fix, U10, X4 | after 0.1 | nothing (these *are* the upstream fixes) |
| 2 | Measure and unblock (plan Wave 1): P1-A, gate quality-only branch, P1-E, C9 | after 0.2 | nothing |
| 3 | Consolidate in `generate_for_flags` (plan Wave 2): P1-B with C1/C2/C3/C6/C10/N1, then P1-C + N13 + §B4, P2-E, P2-F + N12; in parallel P1-D + C7 | after Stage 2's tasks on the same files | 3.5 needs 8.1 (U5); 3.14 needs 8.2 and 8.3 (R3 schema and workflow) |
| 4 | Memory and history (plan Wave 3): P1-F step 1, P2-I | after 3.2 (`stance.py`) | nothing |
| 5 | Quality (plan Wave 4): P2-B, P2-D + N2–N5, P2-G + C4, P2-C, N7–N9, N10, P2-A, P2-J, P2-K | after Stage 3 | 5.3 needs R4 (1.3/1.4) and U5 (8.1); 5.4 needs U2 (7.9) |
| 6 | Decided P3 items (D1–D11): N11, N16 table, N15, N16 transfer, N17 | after Stage 5 | 6.3 needs U9 (8.7) or falls back to 6.2's table; its "close" half lands in 9.3 |
| 7 | S7 Repository/Versioning + DP stream: R1 (X1, U1, U6), R2 (X2) matcher and hook, U2, U3 (optional), U4 | 7.7 and 7.9 now; the rest after Stage 1's DP tasks | **R1 is not "done" until §B4 (3.7) and the stale-version guard (3.8) have landed** |
| 8 | Playbook stream (+ one S2 task): U5, R3 (X3) schema, workflow, routes and gate, U7, U9, §R7 data quality, U11 | 8.1 now (after 1.1/1.5 on shared files); 8.2 after 3.13 | 8.2 needs the shared resolver from 3.13 |
| 9 | After X1/X2 (plan Wave 5): P2-H (§R2), N14, P1-F step 2, R5 typing fix, N6 gate and insertion (disabled) | after 7.2–7.8 | X1 and X2 landed; 9.4 is blocked until N14 is producing events in a deployed DB |
| 10 | Docs, stale comments, optional old-frontend types, final verification | after everything else | — |

**Why this split differs from the plan's §7 waves:** the plan folds C1, C2, C3, C6, C10 and N1 into P1-B. That is one file (`services/redline/generate.py`) but far too much for one agent, so Stage 3 splits it into a pure refactor (3.1) followed by one task per collision, all serialised on `generate.py`. P1-C is split into its migration (3.7), its logic (3.8) and N13 (3.9). P1-D/C7 is split into the shared resolver (3.13) and the operations side (3.14), because the operations side needs R3's `dedup_key` column (8.2) and §R3 says R3 lands after the C7 resolver. N16 is split so its eligibility table (6.2) lands before N15 (6.3), which reuses it (D11), and so N17 (6.5) comes last, because §R9 lists N16 as a dependency.

**Where the waves overlap the plan's §7 waves, and why that is safe:** plan waves are about *what must be true before something is verified*, not about which files agents edit. So Stage 2 (plan Wave 1) starts in W2–W4 while the rest of Stage 1 (plan Wave 0: 1.3, 1.4, 1.6, 1.7) is still landing, and Stage 4 (plan Wave 3: 4.1, 4.2) runs alongside 3.9–3.12 (plan Wave 2). Each of these tasks touches files disjoint from the ones it overlaps, and none consumes the other's output. What the plan's ordering protects is kept: X0 lands before anything that persists flags; S3's end-to-end verification (10.4) runs only after all of Stage 1; P1-F step 1 does not depend on Wave 2's generator changes.

### 2.2 Waves (what can run in parallel)

Tasks in the same wave touch disjoint files and can run at the same time. A wave starts when everything its tasks depend on is done. Migration tasks are marked **(M)**; at most one per wave, in the order of §2.4.

| Wave | Tasks (run together) | Why they are safe together |
|---|---|---|
| W0 | 0.1 | alone |
| W1 | 0.2, 1.1 (M), 1.5, 7.7, 7.9 | route/e2e tests; S2 Layer 1 + service + migration; parameter parser + DPA seed YAML; new matcher module; `sections.py` |
| W2 | 1.2 (M), 2.1, 8.1 | org-profile files + `settings.py` + `main.py` + `health.py`; `render.py` + call sites; `routing.py` + public aliases (after 1.1, 1.5) |
| W3 | 1.3, 1.4, 2.2, 2.3, 2.4 | `parties.py` + `ingest.py` + `settings.py` (after 1.2); `party_role.py` + S2 `service.py`; new script; `gate.py`; review runner + `review.py` + `review_pipeline.py` (after 2.1) |
| W4 | 1.6, 2.5, 7.1 | S2 `service.py` + `schemas/analysis.py`; `redlines.py` (after 2.1); `ingest.py` (after 1.3) |
| W5 | 1.7, 3.1, 7.2, 7.11 | S2 `service.py` + playbook bootstrap/`versions.py`; new `generate.py` + both call sites; `ingest.py` + `analysis_repo.py` + `qa_cache_repo.py`; `context_capture.py` |
| W6 | 3.2, 3.13, 7.3 | `generate.py` + `eligibility.py` + `stance.py`; `gate.py` + new resolver; `repository/service.py` + version route + `ingest.py` |
| W7 | 3.3, 7.4, 7.5, 8.2 (M) | ladder/prompt/operations/`redlines.py`; `documents.py` + `ingest.py` + `main.py`; S2 run scoping (`service.py` + `analysis_repo.py`, after 7.2); `playbook_exception` migration |
| W8 | 3.4, 7.6, 8.3 | red-line path + `persist.py`; `vector.py`; approvals workflow + `exception_repo.py` |
| W9 | 3.5, 3.7 (M) | pinned versions in `generate.py` + `review_pipeline.py` + `redlines.py`; redline migration + model |
| W10 | 3.6, 3.14 | `llm_call.py` + prompt + `generate.py`; `operations.py` + `redlines.py` + `schemas/redline.py` + `redline_repo.py` + `exception_repo.py` |
| W11 | 3.8, 7.8 (M), 8.5 | P1-C logic; clause-matching hook + migration; gate request rows |
| W12 | 3.9, 4.1 (M), 8.4 | N13 in `generate.py` + `redline_repo.py`; view migration + `nms_repo.py` + `stance.py`; exceptions routes + `review.py` + `schemas/redline.py` |
| W13 | 3.10, 4.2, 8.6 (M) | concurrency + gateway client; history route + `nms_repo.py`; `rule_position` constraints + `routing.py` |
| W14 | 3.11, 3.12, 8.7 (M) | background review (`review.py`, runner, config); input hash + gateway logging + schema trim; `rule_position.parameter_values` |
| W15 | 5.1, 8.8, 8.9 | word diff; playbook seed data; S2 `input_hash` and reuse matching |
| W16 | 5.2, 5.9 | validators + glossary (+ `generate.py`, `operations.py`); new anchors module |
| W17 | 5.3 | S2 re-check, placeholders, party glossary |
| W18 | 5.4, 5.5 | cross-reference validator; refine/toggle consistency + objection choice |
| W19 | 5.6 | multi-flag prompt + per-rule decision events |
| W20 | 5.7 | deterministic explanation, rung metadata, withheld rungs |
| W21 | 5.8, 9.1 | sub-clause targeting; Version Comparison (needs 5.1, 7.8) |
| W22 | 5.10, 9.2 | anchored-edit wiring; N14 classifier (new module) |
| W23 | 5.11, 9.5 (M), 7.10 (optional) | DTO + acknowledge; DP typing fix + `presence_patterns`; DP pipeline (only if the owner wants U3) |
| W24 | 6.1 | stance × zone policy |
| W25 | 6.2 | template eligibility table |
| W26 | 6.3 | residual risk |
| W27 | 6.4, 9.3 (M) | template transfer; N14 storage + trigger |
| W28 | 6.5, 9.6, 9.4 (M, **blocked** until N14 produces events) | offline eval script; N6 gate harness; view split |
| W29 | 9.7 | insertion builder (disabled) + `generate.py` hook |
| W30 | 10.1, 10.2, 10.3 | docs; stale comments; optional old-frontend types |
| W31 | 10.4 | final verification, alone |

If an agent is free and the next wave is not ready, it must not start a task whose dependencies are unfinished, even if the files look free.

### 2.3 File conflict table (never run two of these at once)

| File | Tasks that edit it, in required order |
|---|---|
| `app/services/redline/generate.py` (new in 3.1) | 3.1 → 3.2 → 3.3 → 3.4 → 3.5 → 3.6 → 3.8 → 3.9 → 3.10 → 3.12 → 5.2 → 5.3 → 5.6 → 5.7 → 5.8 → 5.10 → 6.1 → 6.3 → 6.4 → 9.7 |
| `app/services/redline/render.py` | 2.1 → 5.1 → 5.10 |
| `app/services/redline/operations.py` | 3.3 → 3.14 → 5.1 → 5.2 → 5.5 → 5.6 → 5.10 → 5.11 → 6.1 → 6.3 |
| `app/services/redline/llm_call.py` | 3.3 → 3.6 → 3.12 → 5.3 → 5.6 → 5.7 → 5.8 → 5.10 → 6.4 |
| `app/services/redline/persist.py` | 3.4 → 3.8 → 3.12 → 5.5 → 5.6 → 5.7 → 6.3 |
| `app/services/redline/stance.py` | 3.2 → 4.1 → 6.1 → 9.4 |
| `app/services/redline/ladder.py` | 3.3 → 5.5 → 5.7 → 6.1 → 6.2 |
| `app/services/redline/eligibility.py` (new in 3.2) | 3.2 → 3.3 → 5.6 → 6.1 → 9.4 |
| `app/services/redline/validators.py` (new in 5.2) | 5.2 → 5.3 → 5.4 → 5.10 |
| `app/services/redline/templates.py` (new in 6.2) | 6.2 → 6.4 |
| `app/core/llm/prompts/redline_generate.md` | 3.3 → 3.6 → 3.12 → 5.3 → 5.6 → 5.7 → 5.10 |
| `app/core/llm/prompts/redline_refine.md` | 5.5 → 5.10 |
| `app/core/llm/schemas/redline.py` | 3.12 → 5.7 → 5.10 |
| `app/schemas/redline.py` | 3.1 → 3.14 → 3.8 → 8.4 → 5.7 → 5.11 → 6.1 |
| `app/api/routes/redlines.py` | 2.1 → 2.5 → 3.1 → 3.3 → 3.5 → 3.14 → 3.8 → 5.11 → 6.1 → 10.2 |
| `app/workflows/review_pipeline.py` | 2.1 → 2.4 → 3.1 → 3.5 → 5.10 |
| `app/workflows/review_runner.py` (new in 2.4) | 2.4 → 3.11 |
| `app/api/routes/review.py` | 2.4 → 3.8 → 8.4 → 3.11 |
| `app/schemas/review.py` | 2.4 → 8.4 → 3.11 |
| `app/workflows/gate.py` | 2.3 → 3.13 → 8.5 → 10.2 |
| `app/services/approvals/resolver.py` (new in 3.13) | 3.13 → 8.5 |
| `app/db/repositories/redline_repo.py` | 3.14 → 3.8 → 3.9 |
| `app/db/repositories/nms_repo.py` | 4.1 → 4.2 → 9.4 |
| `app/db/repositories/exception_repo.py` | 8.3 → 3.14 → 10.2 |
| `app/services/approvals/workflow.py` (new in 8.3) | 8.3 → 8.4 (reads only) |
| `app/db/repositories/analysis_repo.py` | 7.2 → 7.5 |
| `app/db/repositories/qa_cache_repo.py` | 7.2 |
| `app/db/repositories/review_run_repo.py` | 2.4 |
| `app/db/repositories/clause_repo.py` | 7.8 |
| `app/db/models/redline.py` | 3.7 → 10.2 |
| `app/db/models/exception.py` | 8.2 |
| `app/db/models/playbook.py` | 8.6 → 8.7 |
| `app/schemas/playbook.py` | 8.7 |
| `app/db/models/nms.py` | 9.3 → 10.2 |
| `app/db/models/clause.py` | 7.8 |
| `app/core/diff/differ.py` | 5.1 |
| `app/core/diff/aligner.py`, `app/workflows/version_comparison.py`, `app/workflows/version_semantic_summary.py`, `app/schemas/versions.py` | 9.1 |
| `app/core/llm/gateway.py` | 3.10 → 3.12 |
| `app/core/config.py` | 2.4 → 3.11 → 9.6 |
| `app/main.py` | 1.2 → 7.4 |
| `app/api/routes/settings.py` (new in 1.2) | 1.2 → 1.3 (optional step 6) |
| `app/api/routes/health.py` | 1.2 |
| `app/services/playbook/versions.py` | 1.7 → 8.6 |
| `app/services/playbook/bootstrap.py` | 1.7 |
| `db/views.sql` | 10.2 |
| `app/services/document_processing/ingest.py` | 1.3 → 7.1 → 7.2 → 7.3 → 7.4 → 7.8 → 9.3 |
| `app/services/document_processing/parties.py` | 1.3 |
| `app/services/document_processing/sections.py` | 7.9 |
| `app/services/document_processing/clause_typing.py` | 9.5 |
| `app/services/document_processing/context_capture.py` | 7.11 |
| `app/services/repository/service.py` | 7.3 |
| `app/api/routes/repository.py` | 7.3 → 4.2 |
| `app/api/routes/documents.py` | 7.4 |
| `app/services/contract_analysis/party_role.py` | 1.4 |
| `app/services/contract_analysis/service.py` | 1.1 → 1.4 → 1.6 → 1.7 → 7.5 → 8.9 → 10.2 |
| `app/services/contract_analysis/layer1_structural.py` | 1.1 → 8.1 |
| `app/services/contract_analysis/evaluator.py` | 1.5 → 8.1 → 1.6 |
| `app/services/contract_analysis/exceptions.py` | 8.9 |
| `app/services/playbook/routing.py` | 8.1 → 8.6 |
| `app/schemas/analysis.py` | 1.6 |
| `migrations/versions/*` (new files) | one at a time, in the §2.4 order |
| `seed/playbooks/data/halcyon/**` | 1.5 → 8.7 → 8.8 → 9.5 |

**Test files follow the order of the source file they test.** For example `test_redlines_route.py` follows the `redlines.py` chain (0.2 first), `test_review_route.py` follows `review.py` (0.2 first), `test_gate.py` follows `gate.py` (2.1 edits its offsets first, then 2.3), `test_render.py` follows `render.py`, and `test_operations.py` follows `operations.py`. A task that adds a *new* test file owns it alone.

### 2.4 Migration ownership and numbering

- **Real head at the time of writing:** `uv run alembic heads` → `a7b8c9d0e1f2 (head)`, file `migrations/versions/026_analysis_run_detail.py`. Before writing any migration, run `alembic heads` again and use the actual head as `down_revision`, and the next free file number. Revision ids in this repo are 12 hex characters; generate a fresh one.
- **The live Neon DB is at 019 (`s9t0u1v2w3x4`) while the code head is 026 (X6).** HEAD code that touches `analysis_run` fails against it. Bringing the live DB to head, or pointing verification at a fresh DB, is the owner's ops action. **Agents never apply migrations.**
- Every migration has a working `downgrade()`, is checked with `alembic upgrade head --sql`, and has a unit test in the style of `tests/unit/test_analysis_run_constraints_migration.py` (module imports; the offline SQL contains each statement; ORM model matches).
- Before adding a unique index over existing data, the migration first collapses or nulls the rows that would violate it (live data already has duplicates, P1-D). Say in the docstring what it does to existing rows.

| Order | Migration | Owning task | Contents |
|---|---|---|---|
| M1 | Flag dedupe key | 1.1 (S2) | Backfill `flag.dedup_key` (including `flag_type`); collapse duplicate rows per `(analysis_run_id, dedup_key)`; drop `uq_flag_run_clause_rule_redline` (`021_analysis_run_constraints.py:163`); unique index on `(analysis_run_id, dedup_key)`; `dedup_key` NOT NULL. |
| M2 | `org_profile` | 1.2 (DP) | Single-row table `org_profile(id, legal_names text[], aliases text[], updated_at)` with a one-row guard (§R4). |
| M3 | `playbook_exception` approvals | 8.2 (Playbook) | §R3: `clause_key` and `rung` (backfilled from the linked flag and position **first**), then `dedup_key text NOT NULL` (backfilled from them, with an `exc:<id>` fallback for rows with no flag link, as in 3.13), `floor_role_key`, `decided_role_key`, `decision_note`, `decided_by`, `decided_at`, plus `suspended_at`, `suspended_reason` (D8); collapse duplicate open rows (keep newest, rest `withdrawn`); status CHECK over `requested, unassigned, approved, rejected, expired, withdrawn`; unique `(contract_id, dedup_key) WHERE status IN ('requested','unassigned','approved')`; `required_info` converted to a JSON list. **This is the one definitive exception index** (supersedes P1-D's and §B4's forms). |
| M4 | Redline provenance and uniqueness | 3.7 (S3) | §B4: nullable `contract_version_id` (backfilled via `analysis_run.contract_version_id`), `clause_key`, `target_clause_id`, `playbook_version_id`; collapse duplicates; unique `(analysis_run_id, clause_id) WHERE clause_id IS NOT NULL` and `(analysis_run_id, flag_id) WHERE clause_id IS NULL`; **optional** FK `redline.review_run_id → review_run.id ON DELETE SET NULL` (null out orphans first). |
| M5 | Clause match columns | 7.8 (S7/DP) | §R2: `clause.match_method text NOT NULL DEFAULT 'new'` with CHECK over `new, hash, norm_hash, title, fuzzy_type, fuzzy_any, fuzzy_local, orphan`; `match_score real NULL`; `split_from_key uuid NULL`; unique `(contract_version_id, clause_key)` (today's `ix_clause_contract_clause_key` on `(contract_id, clause_key)` is non-unique). |
| M6 | `counterparty_pattern` view fix | 4.1 (S3) | P1-F step 1: decided-only denominator, `decided_count`, `last_closed_text` from `accepted`/`countered` ordered `created_at DESC, id DESC`. Optional second view at `(counterparty_id, rule_key)` grain. |
| M7 | `rule_position` constraints | 8.6 (Playbook) | U7: CHECKs on `zone`/`kind`; partial unique one-preferred-per-rule and `(rule_id, rung)`. |
| M8 | `rule_position.parameter_values` | 8.7 (Playbook) | U9: nullable JSONB. |
| M9 | `clause_family.presence_patterns` | 9.5 (DP) | §R5: nullable JSONB plus seed values for the families in §R5. |
| M10 | `decision_event` actor and response | 9.3 (S7 trigger / S3 classifier) | §R2/N14: `actor text NOT NULL DEFAULT 'reviewer'` CHECK (`reviewer`,`counterparty`), `redline_id`, `contract_version_id`, `clause_key`, `response_detail jsonb`; partial unique `(redline_id, contract_version_id) WHERE actor='counterparty'`; recreate `counterparty_pattern` (4.1 form) with `WHERE actor='reviewer'` until M11 splits it. |
| M11 | View split | 9.4 (S3) | P1-F step 2: `counterparty_pattern` filtered to `actor='counterparty'`, new reviewer-stats view. **Blocked** until N14 produces events. |

If a parallel stream lands a migration first, rebase `down_revision` onto it. M3 must land before 3.14; M4 before 3.8; M5 before 9.1; M10 before M11.

### 2.5 Cross-stream ownership

These are cross-stream fixes the owner asked to have done in this plan. Each task carries an **Owning pillar** line; the pillar's owner reviews it.

| Plan ID | What | Owning pillar | Task(s) |
|---|---|---|---|
| X0 / U12 | Flag dedupe and the `dedup_key` index | Contract Analysis (S2) | 1.1; the false `clause_key` comment (U12) in 10.2 |
| R4 / U8 | Own-org profile, party matching, `derive_party_role` | Document Processing (parties, settings) + S2 (`derive_party_role`) | 1.2, 1.3, 1.4 |
| §R7 seed bug | `personnel_training_frequency_months` unit | S2 (parser) + Playbook (seed) | 1.5 |
| U10 | `FlagDTO` fields, write `flag.playbook_version_id`/`review_run_id`, keep all parameter values | S2 | 1.6 |
| X4 | Event-loop blocking inside `analyze()` and batch polling | S2 / gateway | 1.7 |
| R1 / X1 / U1 / U6 | Versions are ingested and promoted; raw keys per run; reprocess guards | S7 Repository/Versioning (U1, U6: DP) | 7.1–7.6 |
| R2 / X2 | Stable `clause_key` matcher and hook | S7 (+ DP for `ingest.py`) | 7.7, 7.8 |
| U2 | Child `section_number`/`title` | DP | 7.9 |
| U3 | Defined terms at ingest (optional) | DP | 7.10 (optional) |
| U4 | `deal_value_band`, `data_sensitivity` derivation | DP | 7.11 |
| U5 | `resolve_pinned`, public helpers, `offerable_positions` | Playbook | 8.1 |
| R3 / X3 | Exception approval schema, workflow, endpoints, gate rows | Playbook | 8.2–8.5 |
| U7 | `rule_position` constraints and write checks | Playbook | 8.6 |
| U9 | `rule_position.parameter_values` | Playbook | 8.7 |
| §R7 data findings | Insurance fallback 1 zone; NDA survival rung 2 | Playbook (data) | 8.8 |
| U11 | `input_hash` inputs; reuse matching; risk-score scope | S2 | 8.9 |
| R5 | Sub-clause typing for false `missing` | DP (+ S2 reads) | 9.5 |
| R2 trigger for N14 | Run detection after ingest | S7 | 9.3 |

**NOT implemented in this plan** (the plan leaves these as undecided owner decisions):

| Item | Why not |
|---|---|
| DOCX export with real tracked changes (P3 §4, §B3 correction) | Owner decision pending. P2-A's anchors (5.9/5.10) are the prerequisite and land anyway. |
| Jump-to-rung endpoint (P3 §4) | Owner decision pending. N11's confirm-to-reach-hidden-rung (6.1) is not jump-to-rung. |
| "Modified" outcome (P3 §4) | Owner decision pending. |
| `frontend_v2` redlining and approvals UI (X7, P3 approval UI) | Frontend pillar; this plan only builds the endpoints (8.4). |
| Choosing a source for `counterparty_tier` (U4 last clause) | Owner decision; 7.11 leaves it unset so rungs that need it are reported as withheld (N9). |
| Replacing `sentence-transformers` (X5) | Needs an owner decision on a hosted embedding provider and on which pillar owns embeddings. |
| Bringing the live DB to head (X6) | Owner ops action. |

Optional, small: old `frontend/` type updates (task 10.3).

---

# Stage 0 — Baseline

## 0.1 Baseline: test command, per-suite status, safety snapshot, alembic head
- **Covers:** working agreement items 4–5; X6 (record only).
- **Depends on:** nothing. **Owns:** no repo files (writes only to a scratch folder outside the repo, the orchestrator's session scratchpad).
- **Context:** No commits are allowed during this project, so we need a record of how things were before we started and a known-good way to run tests. macOS has no `timeout`; the plan's test baseline is "176 S3-scope unit tests pass when run in alphabetical order".
- **Steps:**
  1. Confirm the test command from §0 item 4 works (`perl -e 'alarm shift; exec @ARGV' 120 uv run pytest …`). If `uv run` needs a different invocation, record what works.
  2. Run each suite separately with the 120 s alarm and record pass/fail counts, duration, and whether it hangs or needs a DB: `test_render.py`, `test_gate.py`, `test_review_pipeline.py`, `test_review_route.py`, `test_redlines_route.py`, `test_operations.py`, `test_persist.py`, `test_ladder.py`, `test_stance.py`, `test_redline_llm_call.py`, `test_nms_repo.py`, `test_version_comparison.py`, `test_version_semantic_summary.py`, `test_versioning.py`, `test_repository_api.py`, `test_dp_ingest.py`, `test_dp_pipeline_replay.py`, `test_party_role.py`, `test_layer1_structural.py`, `test_playbook_routing.py`, `test_exceptions.py`, `test_llm_gateway.py`, `test_analysis_run_constraints_migration.py`, `test_ci_guards.py`, and `tests/integration/test_review_e2e.py`.
  3. Run the S3 scope once in alphabetical order and once in reverse order (`-p no:randomly` is not installed; pass the files explicitly in reverse) to confirm the order-dependent pollution from plan §8 (`test_review_route.py:135` clears the module-level override set at `test_redlines_route.py:61`).
  4. Copy `backend/app`, `backend/migrations`, `backend/db`, `backend/tests`, `backend/seed` to a timestamped folder in the scratchpad as a read-only snapshot. Record `git status --short | wc -l` and `git diff --stat | tail -1`.
  5. Run `uv run alembic heads` offline and record it (expected `a7b8c9d0e1f2`).
- **Done when:** a baseline file in the scratchpad lists the test command, the per-suite table, the order-dependence result, the snapshot path and the alembic head. Pre-existing failures are listed so later tasks are not blamed for them.
- **Do not:** modify any repo file; connect to any database.
- **Size:** S.

## 0.2 Test hygiene: order pollution and stale e2e tests
- **Covers:** plan §8 "Test hygiene" (the first two bullets; the third, rewriting `test_render.py`, is in 2.1).
- **Depends on:** 0.1. **Owns:** `tests/unit/test_redlines_route.py`, `tests/unit/test_review_route.py`, `tests/integration/test_review_e2e.py`, plus any other unit test file that sets `app.dependency_overrides` at module level or calls `app.dependency_overrides.clear()` (grep first and list them in the report).
- **Context:** `test_redlines_route.py:61` installs `app.dependency_overrides[_get_session]` at import time; `test_review_route.py:135` calls `app.dependency_overrides.clear()`, wiping it, so 14 tests fail in a different order. All 3 tests in `tests/integration/test_review_e2e.py` build `PipelineResult(...)` (line 78) without the now-required `review_run_id`.
- **Steps:**
  1. Replace module-level overrides with a pytest fixture that sets the override and removes only its own key in teardown (`app.dependency_overrides.pop(key, None)`), never `clear()`.
  2. Apply the same pattern in every file found by the grep.
  3. Update the e2e tests to pass a `review_run_id` and whatever else `PipelineResult` now requires; keep their assertions' intent.
- **Tests:** run the S3 route suites in alphabetical and reverse order; both orders pass. Run the e2e file.
- **Done when:** both orders give the same result; the 3 e2e tests pass (or fail only for a reason listed in the 0.1 baseline that is not about `review_run_id`).
- **Do not:** change application code; delete tests.
- **Size:** S.

---

# Stage 1 — Upstream blockers (plan Wave 0)

## 1.1 X0: flag dedupe and the `dedup_key` unique index
- **Covers:** X0, U12 (first half).
- **Owning pillar:** Contract Analysis (S2).
- **Depends on:** 0.1. **Owns:** `app/services/contract_analysis/layer1_structural.py`, `app/services/contract_analysis/service.py`, new `app/services/contract_analysis/flag_dedup.py`, `app/db/models/analysis.py`, new migration M1, `tests/unit/test_layer1_structural.py`, new `tests/unit/test_flag_dedup.py`, new `tests/unit/test_flag_dedup_migration.py`.
- **Context:** `uq_flag_run_clause_rule_redline` (`migrations/versions/021_analysis_run_constraints.py:163-172`) is a unique index over `COALESCE(clause_key, sentinel), COALESCE(rule_key, sentinel), COALESCE(red_line_id, sentinel)`, so NULLs collide. It is violated by: (1) Layer 1 emitting one flag per regex/phrase match (`layer1_structural.py:751`, `:758`, via `_red_line_flag` at `:660`); (2) two ungoverned flags (`vague` + `high_risk`) on one clause; (3) a dependency flag that reuses its rule's clause and `rule_key`. `flag.dedup_key` exists (`db/models/analysis.py:161`) but nothing writes it. The live DB is at 019, so this has never run for real.
- **Steps:**
  1. In `flag_dedup.py`, add `dedup_key(flag) -> str` = `"|".join([flag_type, str(clause_key or "contract"), rule_key or "-", str(red_line_id or "-")])`, and `merge_duplicates(flags) -> list[flag]`: group by `dedup_key`, keep the highest-severity / worst-zone member, and merge repeated matches into one flag whose `detail["spans"]` lists every `{char_start, char_end, matched_text}`; the merged flag's own `char_start`/`char_end` is the first span.
  2. In `layer1_structural.py`, stop emitting one flag per match for the same red line on the same clause: collect matches into one flag with `detail["spans"]`.
  3. In `service.py`, compute `dedup_key` for every flag and call `merge_duplicates` immediately before persisting.
  4. Migration M1 (§2.4), in this order: (a) backfill `dedup_key` for existing rows with the same formula in SQL; (b) choose one kept row per `(analysis_run_id, dedup_key)` (worst zone, then lowest id); (c) **repoint first:** update `redline.flag_id` and `playbook_exception.flag_id` that reference a losing row to the kept row; (d) only then delete the losing rows. The order matters: `playbook_exception.flag_id` is FK `ON DELETE SET NULL`, so deleting first would null those links before they could be moved, and `redline.flag_id` has no FK (`db/models/redline.py:52`), so it would be left dangling. Say this in the docstring. Then drop `uq_flag_run_clause_rule_redline`; set `dedup_key` NOT NULL; create unique `uq_flag_run_dedup_key (analysis_run_id, dedup_key)`. Update the model.
- **Tests:** a collapsed duplicate's `redline.flag_id` **and** `playbook_exception.flag_id` are repointed to the kept flag (the exception link is not nulled); two regex matches on one clause → one flag with two spans; `vague` + `high_risk` on one clause → two flags (different `flag_type`); a dependency flag and its rule's own flag on one clause → both kept; existing Layer 1 tests pass; migration offline SQL contains each statement and the downgrade restores the old index.
- **Done when:** no input shape from X0 can produce two rows with the same `(analysis_run_id, dedup_key)`; tests pass; `alembic upgrade head --sql` generates.
- **Do not:** change zone logic; edit the `clause_key` comment at `service.py:539-546` (10.2 does it once R2's outcome is known).
- **Size:** M.

## 1.2 R4 (DP part 1): `org_profile` table, settings API, startup seeding, visibility
- **Covers:** R4 fix items 1 and 5; U8.
- **Owning pillar:** Document Processing.
- **Depends on:** 1.1 (migration order). **Owns:** new migration M2, new `app/db/models/org_profile.py` (and its export in `app/db/models/__init__.py`), new `app/db/repositories/org_profile_repo.py`, new `app/api/routes/settings.py`, `app/main.py`, `app/api/routes/health.py`, new `tests/unit/test_org_profile.py`, new `tests/unit/test_settings_route.py`.
- **Context:** Own-org is only an env setting (`core/config.py:137`, read at `ingest.py:267`). `party.normalized_name` is globally unique (`db/models/contract.py:28`), so aliases cannot be stored as party rows. Route modules are auto-discovered (`main.py:56-61` imports every module under `app/api/routes` and includes its `router` under `/api`), so a new route file needs no registration.
- **Steps:**
  1. Migration M2 and model: single-row `org_profile(id smallint PK CHECK (id = 1), legal_names text[] NOT NULL DEFAULT '{}', aliases text[] NOT NULL DEFAULT '{}', updated_at)`.
  2. Repo: `get_profile(session)`, `upsert_profile(session, legal_names, aliases)`, `effective_own_names(session, settings) -> list[str]` (DB names + aliases; falls back to `settings.own_org_names` only when the row is absent or empty).
  3. `GET`/`PUT /api/settings/own-org` with a pydantic body (`legal_names: list[str]`, `aliases: list[str]`, trimmed, non-empty strings, deduped).
  4. Startup (`main.py` lifespan): once, idempotently, if the row is absent and `settings.own_org_names` is non-empty, insert it. Log a warning when no own org is configured from either source.
  5. `/health` gains `own_org_configured: bool` and `own_org_not_found_ingests: int` (the count of `ingest_run` rows whose warnings contain `own_org_not_found`, R4 item 5's "ingest warning count").
- **Tests:** settings round-trip; idempotent seeding (twice → one row, no overwrite of a DB value by env); env fallback; both `/health` fields.
- **Done when:** tests pass; offline SQL generates.
- **Do not:** touch `parties.py` or `ingest.py` (1.3); edit `.env`.
- **Size:** M.

## 1.3 R4 (DP part 2): word-bounded own-org matching, warnings, fixtures
- **Covers:** R4 fix items 2, 3 (warning and DTO field), 6 (fixtures, `.env.example`); U8; D7 (optional step 6).
- **Owning pillar:** Document Processing.
- **Depends on:** 1.2. **Owns:** `app/services/document_processing/parties.py`, `app/services/document_processing/ingest.py` (own-org name source and `is_own_org` write only), `app/schemas/documents.py` (contract DTO field only), `backend/.env.example`, `tests/unit/test_dp_pipeline_replay.py`, `tests/unit/test_dp_ingest.py`, new `tests/unit/test_parties_own_org.py`.
- **Context:** `assign_roles` (`parties.py:76`) uses `norm == own or norm.startswith(own)` (`parties.py:111`), so "acme" matches "acmecorp" and an alias "Halcyon" would match "Halcyon Capital LLC". `party.is_own_org` (migration 017) is never written. The replay fixtures name "Halcyon Systems, Inc." but `test_dp_pipeline_replay.py:43` passes `["Halcyon Care"]`, so all 4 fixtures return `own_org_not_found` and the test passes only because it asserts no roles.
- **Steps:**
  1. Replace the `startswith` test with a word-bounded prefix: `norm == own or norm.startswith(own + " ")`, after `normalize_party_name` on both sides; accept aliases the same way.
  2. Optionally compute rapidfuzz `token_sort_ratio ≥ 95` as a *reported* candidate in the warnings, never as an assignment.
  3. No match → every party stays `other`, warning `own_org_not_found` (already emitted; keep it), and the contract DTO gains `own_org_unresolved: bool` for a banner.
  4. In `ingest.py`, read names via `org_profile_repo.effective_own_names` instead of `settings.own_org_names`; set `party.is_own_org=True` on matched parties.
  5. Fixtures: set `OWN_ORG_NAMES = ["Halcyon Systems"]` in `test_dp_pipeline_replay.py` and assert own/counterparty roles and a non-null counterparty. Make `.env.example:68-69` show the deployment's own-org format.
  6. *(Optional, D7)* `POST /api/settings/own-org/confirm-party {party_id}` appends the party's display name to `aliases` — only on explicit call. A `GET …/suggestion` returns the party appearing across the most of the user's contracts. Never the "role label = own short name" heuristic. If done, it goes in `settings.py`, which this task then also owns (1.2 must be finished).
- **Tests:** "Halcyon Capital" does not match "Halcyon"; an alias hit; no match → unassigned + warning, no inference; replay test asserts roles; (optional) confirm-party writes the alias only on the explicit call.
- **Done when:** tests pass; no silent assignment path exists.
- **Do not:** touch `party_role.py` (1.4); assign own-org from a suggestion without the explicit confirm call.
- **Size:** M.

## 1.4 R4 (S2 part): `derive_party_role` and surfacing `guessed`
- **Covers:** R4 fix item 4; U8.
- **Owning pillar:** Contract Analysis (S2).
- **Depends on:** 1.1 (`service.py`). **Owns:** `app/services/contract_analysis/party_role.py`, `app/services/contract_analysis/service.py` (assumptions only), `tests/unit/test_party_role.py`.
- **Context:** `_ROLE_LABEL_TO_PARTY_ROLE` (`party_role.py:25`) lacks processor, business associate, controller and covered entity; a name-style own label ("Halcyon") maps to nothing, so `derive_party_role` (`:51`) returns `mutual` on 12/12 seed contracts, and `mutual` drops vendor/customer agreement playbooks. `guessed` is discarded at `review_pipeline.py:84` and `redlines.py:72` (S3 picks it up in 3.1) and used at `service.py:347`.
- **Steps:**
  1. Map processor and business associate → vendor; controller and covered entity → customer.
  2. If the own label is not a role word, invert the counterparty's label (Customer → vendor, Vendor → customer, Controller / Covered Entity → vendor).
  3. Then `paper_origin` + `contract_type` defaults; only then `mutual`.
  4. In `service.py`, **extend the existing entries rather than adding new ones**: `guessed` already reaches `assumptions` (`service.py:355-359`); update that entry's text to name the new basis (role mapping, inverted counterparty label, or `paper_origin`/`contract_type` default). `own_org_not_found` already reaches `needs_review_reasons` (`service.py:222-226`); additionally add it to `assumptions` (R4 fix item 3 asks for "an `assumptions` entry on the analysis"; report this as a deliberate addition). Read both places before editing.
- **Tests:** `own_org_not_found` reaches `assumptions`; a table test over the 12 seed label pairs read from `seed/contracts/data/halcyon/expected.yaml`, expecting 12/12; an inferred vendor role resolves `saas_msa_vendor` (mock routing); `guessed` reaches `assumptions`.
- **Done when:** tests pass.
- **Do not:** change `routing._party_role_matches`.
- **Size:** S.

## 1.5 §R7 seed bug: `personnel_training_frequency_months` unit
- **Covers:** §R7 "S2 bug" finding; plan §7 Wave 0 item 3.
- **Owning pillar:** S2 (parser) + Playbook (seed data).
- **Depends on:** 0.1. **Owns:** `app/services/contract_analysis/parameter_values.py`, `app/services/contract_analysis/evaluator.py` (`zone_for_parameter` / `_effective_limits` unit handling only), `seed/playbooks/data/halcyon/versions/dpa_processor_1_1.yaml`, `seed/playbooks/data/halcyon/playbooks/dpa_processor/rules.yaml`, `tests/unit/test_parameter_values.py` (or the evaluator test file).
- **Context:** The parameter is declared `value_type: duration_days`, `unit: months`, `green_limit: 12` (`dpa_processor_1_1.yaml:954-960`; it also appears in `playbooks/dpa_processor/rules.yaml:812`). The parser converts "12 months" to 360 days and compares with 12, so a compliant clause zones yellow. This affects live S2 results.
- **Steps:**
  1. Grep both seed trees for every `value_type: duration_days` parameter whose `unit` is not days; list them in the report.
  2. Fix in code, not by rewriting limits: when a `duration_days` parameter declares `unit: months|years|weeks`, express the parsed value in that unit (days ÷ factor from `parameter_values`) before comparing with the limits. This fixes every such parameter at once and keeps the YAML readable.
  3. If step 1 finds parameters where the limits are already in days despite a non-day `unit`, stop and report; do not guess which one the author meant.
- **Tests:** "12 months" → green against `green_limit: 12, unit: months`; "18 months" → yellow; a days-declared parameter is unchanged.
- **Done when:** tests pass; the report lists every affected parameter.
- **Do not:** change the stored seed limits unless step 3 shows a real authoring error and the owner confirms.
- **Size:** S.

## 1.6 U10: `FlagDTO` fields, provenance writes, all parameter values
- **Covers:** U10.
- **Owning pillar:** Contract Analysis (S2).
- **Depends on:** 1.4, 8.1 (`evaluator.py`). **Owns:** `app/schemas/analysis.py`, `app/services/contract_analysis/service.py` (flag row construction only), `app/services/contract_analysis/evaluator.py` (returning all extracted values only), tests in `tests/unit/test_analysis_service.py`.
- **Context:** `FlagDTO` lacks `needs_review`, `needs_judgment`, `clause_key`, `clause_type`, `analysis_run_id`, `playbook_version_id`; `flag.playbook_version_id` and `flag.review_run_id` are never written; `parameter_values` keeps only the deciding parameter.
- **Steps:** add the six fields to `FlagDTO` (optional, default None/False); write `playbook_version_id` from the matched rule and `review_run_id` when `analyze()` is given one (add an optional `review_run_id` parameter); keep every extracted parameter in `flag.detail["all_parameter_values"]` while `parameter_values` stays the deciding one (do not change its meaning, S2 reuse depends on it).
- **Tests:** DTO round-trip; provenance written; all values kept.
- **Done when:** tests pass; existing analysis tests pass.
- **Do not:** change zone logic or exception reuse (8.9).
- **Size:** M.

## 1.7 X4: stop blocking the event loop inside `analyze()` and batch polling
- **Covers:** X4 (restated; see note).
- **Owning pillar:** S2 / gateway.
- **Depends on:** 1.6 (`service.py`). **Owns:** `app/services/contract_analysis/service.py` (the `run_layer2` call site only), `app/services/playbook/bootstrap.py` (the `call_batch` call site only), `app/services/playbook/versions.py` (the `run_rule_tests` call sites only), tests for each.
- **Context:** **The plan's X4 is partly stale.** `analyze()` no longer calls `gateway.call_batch`. Layer 2 uses `call_structured` inside a `ThreadPoolExecutor` (`layer2_content.py:725`), but `run_layer2` is called synchronously from async `analyze()` (`service.py:485`), so the loop is still blocked while it waits. The `time.sleep` polling (`gateway.py:401`) is now reached only from `playbook/bootstrap.py:324` (inside async `run_bootstrap`) and `playbook/testing.py:442`. The latter is inside the **sync** `_call_model_for_pending`, reached through the sync `run_rule_tests`, whose async callers are `playbook/versions.py:214` (`run_tests_for_version`) and `:305` (`publish_draft`, `deterministic=True`, so it makes no model call but still runs the sync loop).
- **Steps:** wrap the call sites at `service.py:485`, `bootstrap.py:324`, `versions.py:214` and `versions.py:305` in `await asyncio.to_thread(...)`. Do not change `run_layer2`, `run_rule_tests`, `call_batch` or the gateway.
- **Tests:** each call site awaits `asyncio.to_thread` (patch it and assert it was called with the original function).
- **Done when:** no async function in `contract_analysis/service.py`, `playbook/bootstrap.py` or `playbook/versions.py` calls `run_layer2`, `call_batch` or `run_rule_tests` directly.
- **Do not:** add an async gateway; change retries.
- **Size:** S.

---

# Stage 2 — Measure and unblock (plan Wave 1)

## 2.1 P1-A: rebase flag offsets in `render`
- **Covers:** P1-A (fix), P2-J (Part B: `unanchored` instead of failing open), plan §8 "Offsets", "`test_render.py` encodes the clause-relative convention".
- **Depends on:** 0.2. **Owns:** `app/services/redline/render.py`, `app/api/routes/redlines.py` (the `render.render` call only), `app/workflows/review_pipeline.py` (the `render.render` call only), `tests/unit/test_render.py`, `tests/unit/test_gate.py` (fixture offsets only), `tests/unit/test_review_pipeline.py`.
- **Context:** `render()` (`render.py:23-62`) diffs `clause.text`, whose offsets start at 0, but compares against `flag.char_start/char_end`, which are whole-contract offsets (`layer1_structural.py:676-677`; `layer2_content.py:1368`). The gate escalates on any `interference_detected`. Tests pass only because they put clauses at offset 0.
- **Steps:**
  1. Add a required keyword `clause_char_start: int` to `render()`; compute `char_start = flag.char_start - clause_char_start` and likewise `char_end`. Treat the flag as **unanchored** (`interference_detected=False` plus a new `RenderResult.unanchored=True`) when either `flag.char_start` or `flag.char_end` is None — replacing today's silent early return at `render.py:31` — or when the rebased span falls outside `[0, len(original_text)]`. The redline path records `rationale.unanchored=true`; P2-J (5.11) makes it require acknowledgement.
  2. Pass `clause_char_start=clause.char_start` at `redlines.py:116` and `review_pipeline.py:158`.
  3. Rewrite `test_render.py` with the clause at a non-zero offset (e.g. 5000): a one-word edit inside the quote → no interference; an edit outside → interference. Move clause fixtures in `test_gate.py` and `test_review_pipeline.py` to non-zero offsets.
- **Tests:** as above, plus the plan's repro (clause at 5000); a flag with a None span → `unanchored=True`, `interference_detected=False`.
- **Done when:** the repro gives `False`; all three files pass.
- **Do not:** change S2's contract-level offset convention; change `strict` at call sites (5.10).
- **Size:** S.

## 2.2 P1-A measurement: LLM-free interference recompute
- **Covers:** P1-A ("Then measure, without the LLM"); sizes P2-A.
- **Depends on:** 2.1. **Owns:** new `backend/scripts/recompute_interference.py`, new `tests/unit/test_recompute_interference.py`.
- **Context:** The Nov 18 verification run recorded 77 of 111 redlines with `interference_detected` (indicative only; it predates the S2 overhaul). The live DB is at 019, so the script may use only columns that exist there: `redline.clause_id`, `redline.flag_id`, `redline.replacement_text`, `redline.rationale`, `flag.char_start/char_end`, `clause.char_start`, `clause.text`.
- **Steps:**
  1. Pure function `recompute(rows) -> Report(total, old_true, new_true, unanchored, by_contract)` using the fixed `render.render`.
  2. A CLI that reads rows with `SET TRANSACTION READ ONLY` from a DSN passed on the command line (never from `.env` implicitly), prints the report and the comparison against 77/111, and writes nothing.
  3. Do **not** run it against any database; hand the command to the owner.
- **Tests:** the pure function on synthetic rows (inside, outside, unanchored).
- **Done when:** tests pass; the report states the exact command for the owner to run. The owner's number decides 5.9/5.10 urgency (§P2-A "Decision rule").
- **Do not:** call the LLM; write to any table.
- **Size:** S.

## 2.3 Gate: fix the quality-failure-only branch
- **Covers:** P1-A ("Same wave … gate quality-only branch"); plan §8 "Gate quality-only branch".
- **Depends on:** 2.1 (`test_gate.py`). **Owns:** `app/workflows/gate.py`, `tests/unit/test_gate.py`.
- **Context:** When no flag is yellow/red but a redline interferes (`gate.py:400-413`), `reason["worst_zone"]` is the worst zone (possibly `green`) and `_create_approval_requests` (`:281`) then makes rows for *every flag in that zone* (green ones too), with `approver_source="none_configured"` hard-coded.
- **Steps:**
  1. In the quality-only branch, collect the `flag_id`s of redlines whose rationale has `interference_detected`, take those flags, and resolve the approver with `_resolve_approver(session, those_flags, zone, context)` using each flag's own zone (fall back to `yellow` routing if a flag's zone is green, since a quality failure must reach a human). This fallback is not in the plan; report it as a decision for the owner.
  2. Pass an explicit flag list to `_create_approval_requests` instead of re-filtering by `worst_zone`.
- **Tests:** three green/unassigned rows → no exception rows for unrelated green flags; the approver is resolved (not `none_configured`) when the matrix has one; zone-driven branches unchanged.
- **Done when:** tests pass.
- **Do not:** change the zone-driven branches (8.5 does).
- **Size:** S.

## 2.4 P1-E: review-run failure handling and the stale-run rule
- **Covers:** P1-E; plan §8 "Failed runs".
- **Depends on:** 2.1 (`review_pipeline.py`). **Owns:** new `app/workflows/review_runner.py`, `app/workflows/review_pipeline.py` (commit-after-create only), `app/api/routes/review.py`, `app/schemas/review.py`, `app/db/repositories/review_run_repo.py`, `app/core/config.py` (one setting), new `tests/unit/test_review_runner.py`, `tests/unit/test_review_route.py`.
- **Context:** `review_pipeline.py:73` creates the run; S2's `analyze()` commits internally, committing the `running` row; nothing after has try/except; `fail_review_run` (`review_run_repo.py:44`) has zero callers. A killed worker or a sleeping free host never reaches an `except`.
- **Steps:**
  1. `review_pipeline.run_pipeline`: `await session.commit()` immediately after `create_review_run`.
  2. `review_runner.run_review(session, contract_id, stance_mode, trigger) -> GateResult`: calls `run_pipeline` then `evaluate_gate`; on any exception: `rollback`, re-read the run, `fail_review_run(session, run, error=exc)`, commit, re-raise. `fail_review_run` gains an `error` argument and writes `gate_reason={"error_class": …, "error": str(exc)[:500]}`.
  3. `review_run_repo.effective_status(run, now, stale_after_minutes) -> str`: `running` older than the setting → `failed` (reason `stale`). Setting `review_run_stale_minutes: int = 30` in `config.py`.
  4. `review.py`: both POST routes call `run_review`; GET routes report `effective_status` (and `ReviewRunDTO.status` shows it).
- **Tests:** `LLMError` mid-S3 → `status='failed'` with a reason; a 31-minute-old `running` run reads `failed`; happy path unchanged.
- **Done when:** tests pass; `fail_review_run` has a caller.
- **Do not:** make the route asynchronous (3.11).
- **Size:** M.

## 2.5 C9: toggle and refine on a NULL clause return 409
- **Covers:** C9; plan §8 "C9".
- **Depends on:** 2.1 (`redlines.py`). **Owns:** `app/api/routes/redlines.py` (toggle and refine handlers), `tests/unit/test_redlines_route.py`.
- **Context:** `get_clause(None)` returns None, then `clause.text` raises → 500 (`redlines.py:168-169`, `:185-186`). See the contradictions note in 10.1: a plain reprocess already 409s when redlines exist (`documents.py:377-382`), so this is reachable mainly for redlines with `analysis_run_id` NULL that survive a forced reprocess.
- **Steps:** if `redline.clause_id is None` or the clause is gone, raise `AppError(409, "clause_gone", …)`.
- **Tests:** toggle and refine with NULL `clause_id` → 409.
- **Done when:** tests pass.
- **Do not:** add `clause_key` recovery (7.8 adds re-linking).
- **Size:** S.

---

# Stage 3 — Consolidate in `generate_for_flags` (plan Wave 2)

## 3.1 P1-B: create `services/redline/generate.py` (pure refactor)
- **Covers:** P1-B; R4 (S3 side: surface `guessed`); U10 (the `analyze(review_run_id=…)` caller).
- **Depends on:** 2.1, 2.4, 2.5, 1.6 (`analyze(review_run_id=…)`). **Owns:** new `app/services/redline/generate.py`, `app/api/routes/redlines.py` (generate handler), `app/workflows/review_pipeline.py`, `app/schemas/redline.py` (response additions only), new `tests/unit/test_generate.py`, `tests/unit/test_review_pipeline.py`, `tests/unit/test_redlines_route.py`.
- **Context:** `redlines.py:88-140` and `review_pipeline.py:128-179` duplicate the per-flag body (rule lookup, ladder, objection, NMS, generate, render, delete, persist).
- **Steps:**
  1. `generate_for_flags(session, contract, flags, stance, analysis_run_id, review_run_id, force=False) -> GenerateResult(redlines, skipped, failed, assumptions)`. Move the body verbatim (including the 2.1 rebase). Move the NMS read and `derive_party_role` + `routing.resolve` inside; record `guessed` as an `assumptions` entry.
  2. Both call sites delegate. `GenerateRedlinesResponse` gains `skipped: list[dict] = []`, `failed: list[dict] = []`, `assumptions: list[str] = []`; `PipelineResult` gains the same.
  3. Keep `asyncio.gather` behaviour for now (3.5 removes it).
  4. In `review_pipeline.run_pipeline`, pass `review_run_id=review_run.id` to `contract_analysis_service.analyze` (the parameter 1.6 added), so `flag.review_run_id` is written (U10).
- **Tests:** existing route and pipeline tests pass unchanged; new `test_generate.py` covers one-flag, no-clause (skipped with reason `clause_missing`) and `guessed` surfacing; the pipeline passes `review_run_id` to `analyze`.
- **Done when:** the per-flag body exists once; behaviour is unchanged apart from the new response fields.
- **Do not:** change eligibility, ladder or deletion semantics (later tasks).
- **Size:** M.

## 3.2 C2: eligibility filter and primary-flag choice
- **Covers:** C2, N6 (skips `missing` flags while insertion is off); plan §8 "C2".
- **Depends on:** 3.1, 1.6 (DTO fields are nice-to-have; this task reads ORM `Flag` rows). **Owns:** `app/services/redline/generate.py`, new `app/services/redline/eligibility.py`, `app/services/redline/stance.py` (`queue_clauses` ranking hook only), new `tests/unit/test_eligibility.py`, `tests/unit/test_stance.py`.
- **Context:** `queue_clauses` (`stance.py:58-92`) admits `not_assessed`, `needs_judgment`, `pre_approved`, `unverified_missing` and dependency flags, and picks the primary by severity only. §6 keeps its severity filter and one-flag-per-clause collapse.
- **Steps:**
  1. `eligibility.classify(flags) -> (eligible, secondary, skipped)` reading ORM rows: skip `flag_type in {not_assessed, unverified_missing}`, `needs_judgment`, `detail.pre_approved`; `dependency` → `secondary` (consumed by 5.6); `missing` → skipped with reason `insertion_disabled` (N6 is off); red-line flags stay eligible and are routed by 3.4. Each skipped entry is `{flag_id, reason}`.
  2. `eligibility.primary_rank(flag)`: block red line > non-negotiable > red line > red > yellow > ungoverned; ties by flag id.
  3. `stance.queue_clauses(flags, stance_mode, rank=None)`: optional `rank` callable; default keeps today's severity rank so existing tests stay green.
  4. `generate_for_flags` uses `classify` then `queue_clauses(..., rank=primary_rank)` and returns `skipped`.
- **Tests:** each skipped type appears in `skipped`; a `not_assessed` flag never becomes primary on a tie; block red line beats a red flag on the same clause.
- **Done when:** tests pass.
- **Do not:** change the stance severity sets.
- **Size:** M.

## 3.3 C1 + C3: hold the preferred position on an empty ladder; offer only better rungs
- **Covers:** C1, C3; plan §8 "C1", "C3".
- **Depends on:** 3.2. **Owns:** `app/services/redline/ladder.py`, `app/services/redline/generate.py`, `app/services/redline/eligibility.py` (firm-stance green skip), `app/services/redline/llm_call.py` (hold instruction only), `app/core/llm/prompts/redline_generate.md`, `app/services/redline/operations.py` (toggle and decision guards only), `app/api/routes/redlines.py` (409 mapping only), `tests/unit/test_ladder.py`, `tests/unit/test_redline_llm_call.py`, `tests/unit/test_operations.py`.
- **Context:** With a matched rule but no offerable rung, `redline_generate.md:18` asks for "2 or 3 alternative formulations of your own", and `reconcile_alternatives` (`ladder.py:156-160`) turns them into toggle rungs. `select_offered_positions` (`ladder.py:50-75`) ignores `flag.position_id`, so a clause at rung 2 is offered rungs 1–3.
- **Steps:**
  1. `select_offered_positions(rule, context, *, matched_position_id=None, non_negotiable=False) -> LadderSelection(preferred, offered, hold_reason)`: if `rule.negotiable is False` or `non_negotiable` → `offered=[]`, `hold_reason="non_negotiable"`; drop rungs whose `rung >= matched rung`; if a rule matched and nothing is offerable → `hold_reason="no_offerable_rung"`.
  2. When `hold_reason` is set: pass no fallbacks and a "hold the preferred position; produce no alternatives" instruction; reconcile returns `[]` (never the free-form branch). Free-form alternatives remain only when `rule is None`.
  3. Edit the prompt so the "of your own" instruction is conditioned on "no playbook rule", and add the hold instruction.
  4. `operations.toggle_fallback`: raise a typed `LadderHoldError` when there are no alternatives; `record_decision`: refuse accept at a rung other than 0 when the rationale's `hold_reason` is set. `redlines.py` maps both to 409 (`ladder_hold`).
  5. C3: under firm stance, a green flag whose matched rung has nothing better than rung 0 goes to `skipped` with reason `no_better_rung` (D3's NMS exception is added in 6.1).
  6. Record `hold_reason` in `rationale.ladder_notices`.
- **Tests:** non-negotiable → no alternatives and toggle 409; all rungs filtered by conditions → rung 0 held and the prompt has no "of your own"; clause at rung 2 → offered only rungs 0 and 1 (preferred plus rung 1); no-rule flag still gets free-form alternatives.
- **Done when:** tests pass.
- **Do not:** add stance-zone filtering (6.1); change `reconcile_alternatives`' non-empty branch.
- **Size:** M.

## 3.4 C10: no clause-type fallback for null `rule_key`; deterministic red-line path
- **Covers:** C10.
- **Depends on:** 3.3. **Owns:** `app/services/redline/generate.py`, new `app/services/redline/red_line_path.py`, `app/services/redline/persist.py`, new `tests/unit/test_red_line_path.py`.
- **Context:** `routing.rule_for_flag` falls back to the first rule for the clause type (`routing.py:449`), so global/playbook red-line flags and `vague`/`high_risk` flags borrow unrelated rules, and their `decision_event` records the wrong rule.
- **Steps:**
  1. In `generate_for_flags`, call `rule_for_flag` only when `flag.rule_key` is set; otherwise `rule=None` (free-form path, null provenance). Do not edit `routing.py`.
  2. `red_line_path.build(clause_text, flag, rule) -> RedlineOut | Skip`: locate `detail.matched_text` with S2's `match_text.find_quote` (`match_text.py:148`); strike the sentence containing it, or replace it with rung-0 language only if the flag's own rule is known. `block` red lines → no alternatives and no NMS context. A semantic red-line flag with no clause → `Skip("semantic_red_line_no_clause")`. No LLM call.
  3. `persist.py`: record `rationale.red_line = {key, action}` when present.
- **Tests:** a global red-line flag gets no unrelated rule; a block red line strikes the sentence with no alternatives; a semantic red line with no clause is skipped; `decision_event.rule_key` is null for an ungoverned flag.
- **Done when:** tests pass.
- **Do not:** change S2's red-line matcher.
- **Size:** M.

## 3.5 C6: load rules from the run's pinned playbook versions
- **Covers:** C6; P2-E ("Verify", superseded by C6); plan §8 "C6".
- **Depends on:** 3.4, 8.1 (U5 `resolve_pinned`). **Owns:** `app/services/redline/generate.py`, `app/workflows/review_pipeline.py`, `app/api/routes/redlines.py` (the 409 mapping only), `tests/unit/test_generate.py`, `tests/unit/test_review_pipeline.py`, `tests/unit/test_redlines_route.py`.
- **Context:** Both call sites re-run `routing.resolve()`; after a publish, flag and ladder come from different versions. `review_pipeline.py:85-94` also runs `asyncio.gather` on one `AsyncSession`, which SQLAlchemy does not allow.
- **Steps:**
  1. Load rules with `routing.resolve_pinned(session, analysis_run.playbook_version_ids, context)`; if a flag's `matched_rule_id` is not among them, skip it with reason `rule_not_in_pinned_versions` (manual route: 409 when *every* flag fails this).
  2. Remove the `gather`: load clauses sequentially.
  3. Write `redline.playbook_version_id` from the rule once 3.7's column exists (until then put it in `rationale.playbook_version_id`; 3.8 moves it).
- **Tests:** a republish between analysis and redline does not change the ladder; a flag whose rule is absent is skipped/409; the pipeline makes no concurrent calls on one session.
- **Done when:** tests pass. Report as a decision: plan C6 says "return 409 if the flag's rule isn't in them"; this task skips per flag and returns 409 only when every flag fails, so one stale flag does not block the rest (§0 item 10: the skip is recorded, not silent).
- **Do not:** call `routing.resolve` from S3 any more.
- **Size:** M.

## 3.6 N1: send the model what S2 actually produced
- **Covers:** N1; plan §8 "N1".
- **Depends on:** 3.5, 8.1 (public `effective_limits`). **Owns:** `app/services/redline/llm_call.py`, `app/core/llm/prompts/redline_generate.md`, `app/services/redline/generate.py` (passing inputs), `tests/unit/test_redline_llm_call.py`.
- **Context:** `_build_user_message` (`llm_call.py:94`) reads `detail["explanation"]`/`["detail"]`, keys S2 never writes, and falls back to `str(flag.detail)` — a dict dump with UUIDs.
- **Steps:** send `detail.reason`, `rule.position_summary`, the verified quote (`clause.text[span]` after the 2.1 rebase), the effective limits against the extracted value (e.g. "counterparty: 36 months; preferred 12; green ≤ 12; yellow ≤ 24") from U5's public `effective_limits`, and `judgment_note` when present. Never `str(flag.detail)`; when nothing is available, say "no detail recorded".
- **Tests:** the user message contains `reason` and the limits line and never `{` + `'`-style dict text or a UUID.
- **Done when:** tests pass.
- **Do not:** change the output schema (3.12, 5.10).
- **Size:** S.

## 3.7 §B4 + P1-C (schema): redline provenance columns and unique indexes
- **Covers:** §B4 (redline), P1-C (unique indexes, corrected), optional `redline.review_run_id` FK, C5 (index grain).
- **Depends on:** 8.2 (migration order). **Owns:** new migration M4, `app/db/models/redline.py`, new `tests/unit/test_redline_provenance_migration.py`.
- **Steps:**
  1. Add nullable `contract_version_id` (FK `contract_version.id` SET NULL), `clause_key uuid`, `target_clause_id` (FK `clause.id` SET NULL), `playbook_version_id` (FK `playbook_version.id`).
  2. Backfill `contract_version_id` from `analysis_run.contract_version_id`; `clause_key` from `flag.clause_key` via `flag_id`.
  3. Collapse duplicates: per `(analysis_run_id, clause_id)` keep a decided row over `proposed`, then the newest; same for `(analysis_run_id, flag_id) WHERE clause_id IS NULL`. Delete only `proposed` losers; if two **decided** rows collide, stop the migration with a clear error instead of deleting a decision.
  4. Unique `uq_redline_run_clause (analysis_run_id, clause_id) WHERE clause_id IS NOT NULL`; unique `uq_redline_run_flag_insertion (analysis_run_id, flag_id) WHERE clause_id IS NULL`.
  5. *(Optional)* null out `review_run_id` values with no matching `review_run`, then add `fk_redline_review_run` ON DELETE SET NULL.
- **Tests:** offline SQL contains every statement; downgrade drops them; model matches.
- **Done when:** `alembic upgrade head --sql` generates.
- **Do not:** touch application code (3.8).
- **Size:** M.

## 3.8 P1-C (logic): never destroy decisions; one row per clause; stale-version guard; run-scoped reads
- **Covers:** P1-C, §B4 ("must land before X1"), plan §8 "Regeneration".
- **Depends on:** 3.7, 3.14 (`redline_repo.py`, `redlines.py`, `schemas/redline.py`). **Owns:** `app/services/redline/generate.py`, `app/services/redline/persist.py`, `app/db/repositories/redline_repo.py`, `app/api/routes/redlines.py` (generate and GET handlers), `app/schemas/redline.py` (`force` on the request), `app/api/routes/review.py` (GET run filter only), `tests/unit/test_generate.py`, `tests/unit/test_redlines_route.py`, `tests/unit/test_review_route.py`.
- **Context:** `delete_redline_for_flag_in_run` (`redline_repo.py:46-59`) deletes with no status filter, so an S2 cache hit (same run, same flag ids) wipes accepted/rejected work on every unchanged re-review; with `analysis_run_id=None` nothing is deleted and rows pile up. `GET /review/runs/{id}` returns every run's redlines (`review.py:62-63`).
- **Steps:**
  1. `redline_repo.delete_proposed_for_clause_in_run(session, run_id, clause_id)`: deletes only `status='proposed'`. Remove the old unfiltered delete.
  2. In `generate_for_flags`: skip any clause that already has a non-`proposed` redline in the run (reason `decided`); without `force`, a `proposed` row is regenerated only if its inputs differ (until 3.12, treat as differing); with `analysis_run_id=None`, scope the same checks by `(contract_id, analysis_run_id IS NULL, clause_id)`.
  3. Catch `IntegrityError` on the unique indexes from a concurrent run: roll back that flag's insert (savepoint) and report it in `skipped` as `concurrent_insert`.
  4. Stale-version guard: skip (manual route: 409 `stale_version`) any flag whose analysis run's `contract_version_id` is not `contract.current_version_id`.
  5. `persist.py` writes `contract_version_id`, `clause_key`, `playbook_version_id` (from 3.5's rationale value).
  6. `GenerateRedlinesRequest.force: bool = False`. `GET /redlines/{contract_id}` returns the current run's redlines by default, with `?run_id=` to pick another; `GET /review/runs/{id}` filters by `review_run_id` (fallback `analysis_run_id`).
- **Tests:** accepted and rejected redlines survive regeneration; repeated calls → one row per clause (and one per flag for an insertion redline with `clause_id=NULL`, using a synthetic row since N6 is off), including with `analysis_run_id=None`; a simulated `IntegrityError` leaves no duplicate; stale version → 409; GET filters.
- **Done when:** tests pass; no code path deletes a non-`proposed` redline.
- **Do not:** add carry-forward (3.9) or hashing (3.12).
- **Size:** L.

## 3.9 N13: carry decisions across S2 reruns
- **Covers:** N13.
- **Depends on:** 3.8. **Owns:** `app/services/redline/generate.py`, `app/db/repositories/redline_repo.py` (lookup helper), `tests/unit/test_generate.py`.
- **Context:** On a real S2 rerun, flag ids are new, so decided work stays on the old run and everything is regenerated.
- **Steps:** before generating for a clause, look up a decided redline from the previous run of the same contract version with the same `(clause_key, rule_key, red_line_id)` and the same clause `text_sha256`; if found, insert a copy into the new run (same status, texts and position, `rationale.carried_from=<old id>`, new `flag_id`) and write no new `decision_event`. Exact match only until X2 (7.8) makes `clause_key` stable.
- **Tests:** a decided redline is carried forward on an identical clause; a changed clause text is regenerated; no duplicate decision events.
- **Done when:** tests pass.
- **Size:** M.

## 3.10 P2-E (part 1): concurrent generation with partial success; cached client
- **Covers:** P2-E (three phases, client cache); plan §8 "Concurrency".
- **Depends on:** 3.9. **Owns:** `app/services/redline/generate.py`, `app/core/llm/gateway.py` (`_build_client` caching only), `tests/unit/test_generate.py`, `tests/unit/test_llm_gateway.py`.
- **Context:** `gateway._build_client` (`gateway.py:52-54`) builds a new sync client per call; each redline is a sequential `smart` call; one `LLMError` throws away every earlier paid call.
- **Steps:**
  1. Phase 1 (prepare, sequential, on the session): rule, ladder, NMS, inputs per clause.
  2. Phase 2: `asyncio.to_thread(llm_call.generate_redline, …)` under `asyncio.Semaphore(3)` with `gather(return_exceptions=True)`; no session access in this phase.
  3. Phase 3: persist successes sequentially; return `failed=[{flag_id, error_class, error}]`.
  4. Cache the client in the gateway (module-level, keyed by API key; reset hook for tests).
- **Tests:** one failing clause leaves the others persisted and its flag in `failed`; concurrency is bounded at 3; the client is built once.
- **Done when:** tests pass.
- **Do not:** use the Batches API for S3.
- **Size:** M.

## 3.11 P2-E (part 2): `POST /review/run` returns 202 and runs in the background
- **Covers:** P2-E (background job).
- **Depends on:** 3.10, 8.4 (`review.py`). **Owns:** `app/api/routes/review.py`, `app/schemas/review.py`, `app/workflows/review_runner.py`, `app/core/config.py` (only if a setting is needed), `tests/unit/test_review_route.py`, `tests/unit/test_review_runner.py`.
- **Context:** Same pattern as `run_ingest` (`documents.py:158`: `background_tasks.add_task(run_ingest, get_session_factory(), …)`).
- **Steps:** create the `review_run` in the request (committed), return 202 with `run_id`; `background_tasks.add_task(review_runner.run_review_background, get_session_factory(), run_id, …)`, which opens its own session and uses 2.4's failure wrapper. Clients poll `GET /review/runs/{id}` (2.4's stale rule covers a dead worker). The webhook route gets the same treatment. Manual `POST /redlines` stays synchronous.
- **Tests:** 202 + `run_id`; the background function is scheduled with a factory; a failure in the background marks the run failed.
- **Done when:** tests pass.
- **Size:** M.

## 3.12 P2-F + N12: per-clause input hash, cache-token logging, model schema trim
- **Covers:** P2-F, N12.
- **Depends on:** 3.10. **Owns:** `app/services/redline/generate.py`, `app/services/redline/llm_call.py` (prompt version constant, schema use), `app/services/redline/persist.py`, `app/core/llm/gateway.py` (usage logging only), `app/core/llm/schemas/redline.py`, `app/core/llm/prompts/redline_generate.md` (remove `position_id`/`rung` from the requested output only), `tests/unit/test_generate.py`, `tests/unit/test_llm_gateway.py`, `tests/unit/test_redline_llm_call.py`.
- **Steps:**
  1. `REDLINE_PROMPT_VERSION` in `llm_call.py` = sha256 of `redline_generate.md` (first 12 hex).
  2. `input_hash` (N12) = sha256 over: target clause `text_sha256` (or text), the addressed flags' rule keys / matched position ids / `parameter_values`, offered position ids, pinned version ids, stance, the NMS context string, `REDLINE_PROMPT_VERSION`. Store in `rationale.input_hash`. A `proposed` row with the same hash → skip the LLM call (reason `unchanged`), unless `force`. Use `run.input_hash` only as a coarse "nothing changed" shortcut.
  3. Gateway: log `cache_creation_input_tokens` and `cache_read_input_tokens` (use `getattr(..., 0)`). Do not pad the prompt.
  4. Split the model-facing schema: `AlternativeOut(label, text)` for the LLM; keep `AlternativeProposal` (with `position_id`, `rung`) as the internal type `reconcile_alternatives` returns.
- **Tests:** identical inputs → zero LLM calls; changed stance → a call; `force` → a call; usage logging includes the cache fields; the model schema has no `position_id`.
- **Done when:** tests pass.
- **Do not:** pad the prompt to reach the cache minimum; pin temperature for `redline_generate` (§6: it stays unpinned; P1-C, not determinism, protects decided text).
- **Size:** M.

## 3.13 C7 (part 1): extract the shared approver resolver
- **Covers:** C7 (shared resolver), R3 layout ("`services/approvals/resolver.py`").
- **Owning pillar:** S3 for C7 (the move and the per-flag API); the module sits in the Playbook pillar's §R3 `services/approvals/` layout, so the Playbook owner reviews it too.
- **Depends on:** 2.3. **Owns:** `app/workflows/gate.py`, new `app/services/approvals/__init__.py`, new `app/services/approvals/resolver.py`, `tests/unit/test_gate.py`, new `tests/unit/test_approval_resolver.py`.
- **Context:** `_resolve_approver` and its helpers (`gate.py:82-278`) resolve one approver for the worst-zone set. §R3 needs a per-flag resolver and a floor; C7 needs `operations` to call it.
- **Steps:**
  1. Move `_block_red_line_override`, `_non_negotiable_override`, `_position_approver`, `_red_line_approver`, `_escalation_matrix_approver` and `_resolve_approver` into `resolver.py` unchanged (public names without the underscore); `gate.py` imports them. Behaviour identical.
  2. Add `resolve_for_flag(session, flag, context) -> Approver(role_key, role_id, sla_hours, required_info, source, floor_role_key)` that runs the same chain on a single flag (or a single accepted position).
  3. Add `dedup_key(*, rule_key, red_line_id, flag_id, clause_key) -> str`, written with explicit `None` checks (an f-string of `None` is the truthy `"rl:None"`, so `or`-chaining is wrong):
     ```python
     def dedup_key(*, exception_id, rule_key, red_line_id, flag_id, clause_key) -> str:
         if rule_key is not None: head = rule_key
         elif red_line_id is not None: head = f"rl:{red_line_id}"
         elif flag_id is not None: head = f"flag:{flag_id}"
         else: head = f"exc:{exception_id}"
         if clause_key is not None: tail = str(clause_key)
         elif flag_id is None: tail = f"exc:{exception_id}"
         else: tail = "contract"
         return f"{head}|{tail}"
     ```
     The `exc:<id>` fallbacks give a row with no flag link a key that is unique to itself, so it can never be wrongly merged with another row and the key is never NULL. New rows pass a pre-generated `exception_id`. This must produce exactly what M3's SQL backfill produces (task 8.2):
     `COALESCE(rule_key, 'rl:'||red_line_id, 'flag:'||flag_id, 'exc:'||id) || '|' || COALESCE(clause_key::text, CASE WHEN flag_id IS NULL THEN 'exc:'||id ELSE 'contract' END)`.
- **Tests:** existing gate tests pass unchanged; per-flag resolution for block, non-negotiable, position, red line, matrix, none; `dedup_key` for a null `rule_key` red line, for a null `rule_key` and null `red_line_id` (→ `flag:`), for a null `clause_key` with a flag (→ `|contract`, never `|None`), and for a row with rule_key, red_line_id and flag_id all null (→ `exc:<id>|exc:<id>`, never NULL); a table of cases whose expected strings are copied from the M3 SQL expression, so the Python and SQL forms are proven identical.
- **Done when:** tests pass.
- **Do not:** change which rows the gate creates (8.5).
- **Size:** M.

## 3.14 P1-D + C7 (part 2): decision state machine, locking, typed inputs, complete exception rows
- **Covers:** P1-D, C7 (accept side), C5 (decision side, first half), P2-K (record-decision `clause_type` fallback), plan §8 "Decisions", "C7".
- **Depends on:** 3.3, 3.13, 8.2, 8.3. **Owns:** `app/services/redline/operations.py`, `app/api/routes/redlines.py` (toggle, refine, decision handlers), `app/schemas/redline.py`, `app/db/repositories/redline_repo.py` (`get_redline_for_update`), `app/db/repositories/exception_repo.py` (find-open-by-dedup helper), `tests/unit/test_operations.py`, `tests/unit/test_redlines_route.py`.
- **Context:** Double accept creates two exceptions and two events; accepted → rejected is allowed; toggle after accept changes accepted text; `outcome` and `stance_mode` are plain `str` (500 on bad input). `_create_exception_for_acceptance` (`operations.py:223-255`) sets no `flag_id`/`sla_due_at`, uses `parameter_values={}`, ignores GC for block/non-negotiable, and writes `requested` with a null approver.
- **Steps:**
  1. `DecisionRequest.outcome: Literal["accepted","rejected"]`, `GenerateRedlinesRequest.stance_mode: Literal["light","balanced","firm"]` → 422 on bad input.
  2. `redline_repo.get_redline_for_update` (`SELECT … FOR UPDATE`); every handler uses it.
  3. Toggle, refine and decision only while `status == 'proposed'`; otherwise `RedlineNotProposedError` → 409 `not_proposed`.
  4. On accept of a yellow rung: build the exception via `resolver.resolve_for_flag`; take `rule_key` from the redline's flag (`flag.rule_key`), not today's fallback `str(position.rule_id)` (`operations.py:242`), which would never match the gate's key; copy `flag_id`, `flag.parameter_values`, `clause_key`, `rung`, `sla_due_at`, `floor_role_key`; status `requested` when an approver resolved, else `unassigned`; GC for block/non-negotiable. Compute `dedup_key` and look up any row with that key whose status is `requested`, `unassigned` **or `approved`** (the unique index covers all three). If the approved row's `expires_at` has passed, materialise it as `expired` first (same rule as 8.3) and treat it as absent. Then: an **approved, unexpired** row means the concession is already covered — create nothing and record `rationale.covered_by_exception=<id>`; an open row (e.g. the gate's) is updated in place; otherwise insert.
  5. Record-decision `clause_type` fallback: when the clause is gone, use the flag's `clause_type` (DTO field from 1.6 or `detail.clause_type`) instead of `""` (`redlines.py:208`) — P2-K item.
- **Tests:** a second decision → 409; toggle/refine after accept → 409; bad `outcome`/`stance_mode` → 422; double yellow accept → one exception; accept on a clause/rule whose exception is already approved → no new row and no `IntegrityError`; accept after that approval expired → a new `requested` row; the accept row's `dedup_key` equals the gate row's for the same flag (same `rule_key` and `clause_key`); accept after the gate's row → one row carrying `flag_id` and `parameter_values`; concurrent accepts serialise (mock the lock call).
- **Done when:** tests pass.
- **Do not:** touch the gate (8.5); add approval transitions (8.3/8.4).
- **Size:** L.

---

# Stage 4 — Memory and history (plan Wave 3)

## 4.1 P1-F step 1: fix the `counterparty_pattern` view and relabel the context
- **Covers:** P1-F (step 1 only); plan §8 "Negotiation memory".
- **Depends on:** 3.2 (`stance.py`), 7.8 (migration order: M6 follows M5). **Owns:** new migration M6, `app/db/repositories/nms_repo.py`, `app/services/redline/stance.py` (`build_nms_context` only), `tests/unit/test_nms_repo.py`, `tests/unit/test_stance.py`, new `tests/unit/test_counterparty_view_migration.py`.
- **Context:** The view (`004_nms_tables.py:26-33`) divides by `count(*)`, so every generation's `pending` event drags the rate down; `last_closed_text` takes any event with `final_text`; ties on `created_at` are non-deterministic. `build_nms_context` (`stance.py:95-119`) says "Historical acceptance rate" and pairs it with "where counterparty has shown flexibility", so the model reads reviewer behaviour as counterparty behaviour.
- **Steps:**
  1. Migration: `CREATE OR REPLACE` (drop/create) the view with `decided_count = count(*) FILTER (WHERE outcome IN ('accepted','rejected','countered'))`, `accept_rate = accepted / NULLIF(decided_count,0)`, `last_closed_text` from `accepted`/`countered` only, ordered `created_at DESC, id DESC`. Keep the `(counterparty_id, clause_type)` grain. Optional: a second view `counterparty_rule_pattern` at `(counterparty_id, rule_key)`.
  2. `CounterpartyPattern.decided_count`; optional `get_rule_pattern` preferred when `decided_count ≥ 3`, else the clause-type row.
  3. `build_nms_context`: state the rate only when `decided_count ≥ 3` ("Our team accepted N of M proposed redlines for this clause type"); otherwise "limited history (n=M)". Drop "counterparty has shown flexibility" wording.
- **Tests:** pending events excluded; rejected text never becomes `last_closed_text`; ties break by id; n<3 → "limited history".
- **Done when:** tests pass; offline SQL generates.
- **Do not:** filter by `actor` (no such column yet; 9.4 does it after N14). Do not add recency weighting.
- **Size:** M.

## 4.2 P2-I: the redline-history endpoint
- **Covers:** P2-I; plan §8 "History".
- **Depends on:** 4.1 (`nms_repo.py`), 7.3 (`repository.py`). **Owns:** `app/api/routes/repository.py` (`RedlineHistoryItem` and `get_redline_history` only), `app/db/repositories/nms_repo.py`, `tests/unit/test_repository_api.py`.
- **Context:** The route returns `[]` with a false "later migration" comment (`repository.py:273-282`); `RedlineHistoryItem` (`:75-78`) has the aggregate shape. The deprecated frontend expects one row per event (`frontend/lib/api/types.ts:257`).
- **Steps:** `nms_repo.get_closed_events_for_contract` (`outcome != 'pending'`, ordered `created_at, id`); map to `{clause_type, position_offered, recommended_stance, outcome, final_text, created_at}`; replace `RedlineHistoryItem` and `test_redline_history_returns_empty`; remove the comment.
- **Tests:** closed events oldest first in the frontend shape; pending excluded.
- **Done when:** tests pass. Report the open decision: this shape is defined by the deprecated `frontend/`; confirm before `frontend_v2` builds its panel.
- **Size:** S.

---

# Stage 5 — Quality (plan Wave 4)

## 5.1 P2-B: word-level tracked changes
- **Covers:** P2-B; plan §8 "Word diff".
- **Depends on:** 3.14 (`operations.py`). **Owns:** `app/core/diff/differ.py`, `app/services/redline/render.py`, `app/services/redline/operations.py` (`_changes_to_json` only), `tests/unit/test_differ.py` (new or existing), `tests/unit/test_render.py`.
- **Steps:** `diff(old, new, mode="char")`; `mode="word"` tokenises on `\w+|\s+|[^\w\s]`, maps tokens to single characters (the `diff_linesToChars` trick), diffs, and maps back to character offsets so `Change` is unchanged. Set `dmp.Diff_Timeout = 0` in both modes. S3 passes `mode="word"` in `render` and `operations._changes_to_json`. Version Comparison is untouched until 9.1.
- **Tests:** "thirty (30) days" → "six (6) months"-style number swap, a party-name swap and a whole-phrase rewrite each give whole-word changes; char mode output unchanged.
- **Done when:** tests pass.
- **Size:** S.

## 5.2 P2-D + N2: deterministic validators and the defined-term glossary
- **Covers:** P2-D, N2; plan §8 "Validators".
- **Depends on:** 5.1. **Owns:** new `app/services/redline/validators.py`, new `app/services/redline/glossary.py`, `app/services/redline/generate.py` (call after generate), `app/services/redline/operations.py` (call after refine), new `tests/unit/test_validators.py`, new `tests/unit/test_glossary.py`.
- **Steps:**
  1. `glossary.defined_terms(text) -> dict[term, definition_span]` by regex (`"X" means`, `(the "X")`, curly and straight quotes).
  2. `validators.check(original, replacement, *, alternatives, position_language, terms) -> (hard_fail: str | None, warnings: list[dict])`. Hard fail: empty replacement; identical after normalisation. Warn: numbers/currency/percent/durations in the original missing from the replacement and not explained by the position language; defined terms dropped or introduced (using the glossary, not capitalised-word guessing); unfilled `[X]`/`{{var}}`; an alternative identical to the replacement.
  3. Hard fail → one retry of the LLM call; still failing → persist with `rationale.validation_warnings` including the hard-fail code and add the flag to `failed` only if the text is empty.
  4. Refine runs the same checks.
- **Tests:** a positive and a negative case for every check; retry happens once.
- **Done when:** tests pass.
- **Do not:** add an LLM judge (§P2-D).
- **Size:** M.

## 5.3 N4 + N3 + N2 (prompt): S2 re-check, placeholders, party and term glossaries
- **Covers:** N4, N3, N2 (sending terms), P2-D (extended checks); plan §8 "N4".
- **Depends on:** 5.2, 8.1 (public matchers), 1.3/1.4 (party roles). **Owns:** `app/services/redline/validators.py`, `app/services/redline/generate.py`, `app/services/redline/llm_call.py`, `app/core/llm/prompts/redline_generate.md`, `tests/unit/test_validators.py`, `tests/unit/test_redline_llm_call.py`.
- **Steps:**
  1. Re-check the replacement and each alternative with U5's public phrase/regex red-line matcher (with the negation guard), `parse_parameter_value` + `zone_for_parameter` (context overrides as a list of dicts): the replacement must come out green (or no finding); each alternative no worse than its rung's zone. Warn `breaching_value_retained` when the flagged value is still present.
  2. Fill `[X]`/`[amount]` placeholders from `contract_field` via `rule_parameter.field_key`; when no field value exists, leave the placeholder and warn.
  3. Prompt: send the defined terms that appear in the clause or position text, and the `contract_party.role_label` mapping ("Customer (playbook) = Business Associate (this contract)"). Do not substitute strings in code.
- **Tests:** a replacement that still contains "36 months" → `breaching_value_retained`; a phrase red line in an alternative → warned; placeholder filled; prompt contains the term and role lines.
- **Done when:** tests pass.
- **Size:** M.

## 5.4 N5: cross-reference integrity
- **Covers:** N5, P2-D (extended check).
- **Depends on:** 5.3, 7.9 (U2). **Owns:** `app/services/redline/validators.py`, `tests/unit/test_validators.py`.
- **Steps:** extract `Section N(.M)` / `Clause N` references; those in the replacement must be a subset of the original's plus the position text's, and each must resolve against the contract's `section_number`s (including children after U2); skip `Article N of GDPR`-style external references. Warn otherwise.
- **Tests:** an invented reference is warned; an external GDPR article is ignored; a child reference resolves.
- **Done when:** tests pass.
- **Size:** S.

## 5.5 P2-G + C4: keep refine and toggle consistent; pick the objection for the current rung
- **Covers:** P2-G, C4, P2-K (`select_best_objection`); plan §8 "C4".
- **Depends on:** 5.2 (`operations.py`). **Owns:** `app/services/redline/operations.py`, `app/services/redline/ladder.py` (`select_best_objection`), `app/services/redline/persist.py`, `app/core/llm/prompts/redline_refine.md`, `tests/unit/test_operations.py`, `tests/unit/test_ladder.py`, `tests/unit/test_persist.py`.
- **Context:** `refine` overwrites the objection's response (`operations.py:197`); `rationale` is never recomputed after toggle/refine; the refine prompt demands "exactly 2 or 3 alternatives" but extras are dropped by index; refine never gets the flag, preferred language or ladder. `select_best_objection` (`ladder.py:99-127`) picks the *lowest offered fallback*, so the comment offers 18 months while the redline proposes 12.
- **Steps:**
  1. `select_best_objection(rule, current_position_id)`: the objection whose `recommended_position_id` equals the current rung; ties by id; none → use the model's comment. Cross-rule recommendations go to `rationale.related_moves`.
  2. Toggle and refine re-select the objection and update `objection_id` and `counterparty_comment`; when `objection_id` is set, refine keeps `objection.response`.
  3. After every toggle/refine: re-run render (interference, unanchored) and the validators, and update `rationale`.
  4. Refine prompt: N = `len(redline.alternatives)`, plus the flag quote and the current rung's language.
- **Tests:** the comment's objection recommends the active rung, and toggle swaps it; refine keeps the playbook response; rationale updated after toggle.
- **Done when:** tests pass.
- **Size:** M.

## 5.6 P2-C + C5: all of a clause's flags reach the model; one decision event per rule
- **Covers:** P2-C, C5 (decision events), C2 (dependency flags as secondary issues).
- **Depends on:** 5.5. **Owns:** `app/services/redline/generate.py`, `app/services/redline/eligibility.py`, `app/services/redline/llm_call.py`, `app/core/llm/prompts/redline_generate.md`, `app/services/redline/persist.py`, `app/services/redline/operations.py` (`record_decision`), tests.
- **Steps:** keep one redline per clause on the primary rule's ladder; pass every other qualifying flag's quote and detail (including dependency flags from 3.2's `secondary`) as additional anchored issues; record `rationale.addressed_flag_ids`. `persist` writes one `pending` event per addressed `rule_key`; `record_decision` writes one event per addressed `rule_key` with that rule's provenance.
- **Tests:** two flags on one clause → one redline, two addressed ids, two events on decision; the secondary issue appears in the prompt.
- **Done when:** tests pass.
- **Size:** M.

## 5.7 N7 + N8 + N9: deterministic explanation, rung metadata, withheld rungs
- **Covers:** N7, N8, N9.
- **Depends on:** 5.6, 8.1 (`offerable_positions`). **Owns:** `app/services/redline/ladder.py`, `app/services/redline/generate.py`, `app/services/redline/llm_call.py`, `app/core/llm/schemas/redline.py`, `app/core/llm/prompts/redline_generate.md`, `app/services/redline/persist.py`, `app/schemas/redline.py`, tests.
- **Steps:**
  1. N7: when a rule matched, `explanation` = position `summary` + first sentence of `risk_rationale`; drop `explanation` from the model schema for that path (keep it for the no-rule path).
  2. N8: attach `zone`, approver role key, `give_get` and `summary` to the active rung and each alternative; `internal_note` goes to the user-facing DTO only, never to the model prompt or the counterparty comment.
  3. N9: `rationale.withheld_rungs=[{rung, reason: "missing_context", missing_keys}]` from U5's `offerable_positions` (wrapping `routing._match_with_missing_keys`, `routing.py:90`).
- **Tests:** explanation is deterministic; `internal_note` never in the prompt; a rung needing `deal_value_band` is listed as withheld with that key.
- **Done when:** tests pass.
- **Size:** M.

## 5.8 N10: target the sub-clause that contains the flag
- **Covers:** N10, P1-A (offset extension).
- **Depends on:** 5.7. **Owns:** `app/services/redline/generate.py`, `app/services/redline/llm_call.py`, new `app/services/redline/targeting.py`, tests.
- **Steps:** keep `redline.clause_id` at level 1; choose the deepest child (`parent_id` chain, `get_clauses_for_contract(level="all")`) that fully contains the flag span; send only its text; rebase offsets to `target.char_start`; splice the result back into the level-1 text; record `rationale.target_clause_id` and `redline.target_clause_id`. With only level-1 clauses (today's seeded data), this is a no-op.
- **Tests:** a flag inside child 2 rewrites only child 2; a span across two children uses the parent; splice offsets are exact.
- **Done when:** tests pass. Report that validation on real data waits for the seeds to go through the new ingest.
- **Size:** M.

## 5.9 P2-A (part 1): anchored-edit apply module
- **Covers:** P2-A (code half); plan §8 "Anchored edits".
- **Depends on:** 3.12. **Owns:** new `app/services/redline/anchors.py`, new `tests/unit/test_anchors.py`.
- **Steps:** `apply_edits(text, edits: list[{find, replace}]) -> (new_text, errors)`: each `find` must occur exactly once, matched exactly or after normalising whitespace and quotes (and hyphens for later DOCX use); reject overlaps; apply in reverse order. `replace_span(text, start, end, new)` for wholesale fallback text, flagged `full_rewrite`. `sentence_bounds(text, start, end)` widens the allowed region to the containing sentence.
- **Tests:** not found; matches twice; overlap; whitespace and curly-quote normalisation; `replace_span`.
- **Done when:** pure module with tests; not wired.
- **Size:** M.

## 5.10 P2-A (part 2): wire anchored edits; strict render in the pipeline
- **Covers:** P2-A (wiring), P2-G (refine returns anchored edits).
- **Depends on:** 5.8, 5.9, 2.2's measurement (decides urgency). **Owns:** `app/services/redline/llm_call.py`, `app/core/llm/schemas/redline.py`, `app/core/llm/prompts/redline_generate.md`, `app/core/llm/prompts/redline_refine.md`, `app/services/redline/generate.py`, `app/services/redline/operations.py`, `app/services/redline/render.py`, `app/services/redline/validators.py` (reuse only), `app/workflows/review_pipeline.py`, tests.
- **Steps:** the model returns `edits: [{find, replace}]` + `counterparty_comment` (+ `explanation` on the no-rule path); code applies them with `anchors.apply_edits`; one retry on anchor failure, then persist with `validation_warnings` (never fail the request); rung-0 fallback text uses `replace_span` with `rationale.full_rewrite=true`, not interference. Widen the allowed region to the sentence that contains the quote (P2-A item 6): compute it with `anchors.sentence_bounds` and pass it to `render` as an explicit `allowed_span=(start, end)` keyword (clause-relative; defaults to the flag span), so an edit next to the quote but inside its sentence is not interference. The pipeline then calls `render(strict=True)` and turns a `NonInterferenceError` into a per-flag `failed` entry.
- **Tests:** anchor not found after retry → warning; whole-rung fallback → `full_rewrite`; an edit in the quote's sentence but outside the quote → no interference; strict render raises on an injected edit outside the sentence.
- **Done when:** tests pass.
- **Size:** L.

## 5.11 P2-J + P2-K: surface the quality signal; small cleanups
- **Covers:** P2-J, P2-K, §B3 "Page numbers on the redline".
- **Depends on:** 5.10, 8.4 (`schemas/redline.py`). **Owns:** `app/schemas/redline.py`, `app/api/routes/redlines.py` (decision handler), `app/services/redline/operations.py` (acknowledge check), tests.
- **Steps:**
  1. `RedlineDTO` adds `interference_detected`, `validation_warnings`, `unanchored`, `field_mismatches` (from the flag's `detail`), `position_id`, `objection_id`, `analysis_run_id`, `review_run_id`, `page_start`/`page_end` of the target clause. Use `AlternativeDTO` (extended with `position_id`, `rung`, N8 metadata) for `alternatives`; delete `TrackedChangeDTO` if still unused.
  2. `DecisionRequest.acknowledge_warnings: bool = False`; accepting a redline with interference, warnings or `unanchored` without it → 409 `acknowledge_required`. No hard block.
  3. Document `auto_applied` as "no approval needed; nothing is applied to redlines" in the gate docstring is 10.2's; here, add a DTO docstring that `redline.status` values `auto_applied`/`escalated` are reserved and never written.
- **Tests:** accept with warnings and no acknowledgement → 409; with it → 200; DTO fields present.
- **Done when:** tests pass.
- **Size:** M.

---

# Stage 6 — Decided P3 items (D1–D11)

§R10 lists N11, then N15, N17 and N16. This stage runs N11 → N16 table → N15 → N16 transfer → N17, because D11 says N15 reuses N16's eligibility table and §R9 lists N16 as a dependency of N17.

## 6.1 N11: stance × zone policy (D1–D4)
- **Covers:** N11, R6, D1, D2, D3, D4, C3 (under stance policy), N9 (stance-withheld rungs).
- **Depends on:** 5.11, 4.2 (`nms_repo.py`). **Owns:** `app/services/redline/ladder.py`, `app/services/redline/eligibility.py`, `app/services/redline/generate.py`, `app/services/redline/stance.py`, `app/services/redline/operations.py` (toggle confirm), `app/api/routes/redlines.py`, `app/schemas/redline.py`, tests.
- **Steps:**
  1. A rung is offerable when the rule is negotiable, conditions are met, it is strictly better than `flag.position_id` (C3), and its zone is allowed: Firm = green only (D1); Balanced and Light = green + yellow.
  2. Light opens at the most-conceding offerable green rung, else rung 0 (D4).
  3. Soft-empty (rungs exist, stance hides them) → `withheld_rungs` with reason `stance`; not C1. Toggle can step into them only with `confirm=true` (409 `needs_confirm` otherwise); accepting one still opens an exception (D2).
  4. Firm + green flag with nothing better than rung 0 → skipped, unless the counterparty has accepted rung 0 before (D3). Add the hook as `eligibility.counterparty_accepted_rung0(...)` returning **False** for now: until N14 writes `actor='counterparty'` events, `decision_event` only records *our reviewer's* decisions (plan P1-F semantics), so the exception must never fire on them (fail-safe: skip). Task 9.4 implements the real query.
  5. Negotiation memory never widens what is offered.
- **Tests (§R6):** Firm on green/yellow offers only rung 1; Firm on yellow/yellow is soft-empty, toggle reaches rung 1 with confirm and 409 without; non-negotiable → 409; Light opens at rung 1 on `payment.payment_terms`; a flag at rung 2 is offered only rung 1.
- **Done when:** tests pass.
- **Size:** M.

## 6.2 N16 (part 1): template eligibility table (D11)
- **Covers:** N16 (eligibility), R8, D11.
- **Depends on:** 6.1, 5.1 (word diff). **Owns:** new `app/services/redline/templates.py`, `app/services/redline/ladder.py` (accessor only), new `tests/unit/test_templates.py`.
- **Steps:** `template_substitutions(rung0_text, rung_n_text) -> list[{before, deleted, inserted, after}] | None` using the word diff; eligible at ≤3 changed spans and ≤15% of tokens; 3 tokens of context. Memoise per `(playbook_version_id, position_id)` in-process (the plan says "at publish time"; persisting it would need a column on a Playbook table, so this task computes deterministically and caches; report it).
- **Tests:** cap rungs 1–3 are eligible; a rewritten rung is not; deterministic across runs.
- **Done when:** tests pass; the report lists, as a decision for the Playbook owner, that §R8's "computed at publish time" is done as a deterministic in-process cache instead, and what a publish-time column would need.
- **Size:** S.

## 6.3 N15: post-redline residual risk (D8)
- **Covers:** N15, R7, D8.
- **Depends on:** 6.2, 5.3 (N4), 3.14 (C7), 8.3 (workflow; suspension columns from M3); U9 (8.7) if landed. **Owns:** new `app/services/redline/residual.py`, `app/services/redline/generate.py`, `app/services/redline/persist.py`, `app/services/redline/operations.py` (accept hook), new route `GET /redlines/{contract_id}/projection` in a new `app/api/routes/redline_projection.py`, tests.
- **Steps:**
  1. `rationale.residual = {rule_key: {zone, basis, checks}}` per addressed rule; residual zone = worst of: the offered rung's declared zone (zoned under the rung's own conditions), the phrase/regex red-line rescan, and presence checks (rung value present; breaching value absent). `basis="partial"` when the rule has semantic red lines.
  2. Rung value: `rule_position.parameter_values` (U9) when present, else 6.2's substitutions.
  3. Projection at read time: current run's flags with residual zones substituted for accepted redlines; proposed ones as a separate "if accepted" projection; `max_zone_for_flags`; never write `risk_score`. A `partial` residual displays as `green*`.
  4. On accept with a green residual: **suspend** the open exception (`suspended_at`, `suspended_reason="green_residual"`, status unchanged), never withdraw. A yellow rung still opens/updates the exception. The close-on-confirmation half lands in 9.3.
- **Tests (§R7):** cap rung-1 text → yellow residual; retained "36 months" → red with a warning; semantic-red-line rule → `partial`; accepted green residual lowers the projection; proposed does not.
- **Done when:** tests pass.
- **Size:** L.

## 6.4 N16 (part 2): template transfer and the verbatim path
- **Covers:** N16 (transfer), R8, D11.
- **Depends on:** 6.3, 5.10 (anchors), 5.2 (N2). **Owns:** `app/services/redline/templates.py`, `app/services/redline/generate.py`, `app/services/redline/llm_call.py`, tests.
- **Steps:** apply each eligible rung's substitutions to the final replacement via `anchors.apply_edits` (3-token context); every anchor must match exactly once, else call the LLM for that rung only; `rationale.alt_source = template|llm|verbatim`. Verbatim (no LLM) only when N10 replaces a whole sub-clause and N2 confirms every defined term exists; mark `full_rewrite=true` and run the validators.
- **Tests (§R8):** cap rungs 1–3 transfer onto text adapted to "Vendor"; a missing anchor falls back to the LLM; a double match is rejected.
- **Done when:** tests pass; the report gives the measured share of verbatim-eligible findings on the 38 seed findings, using N2's real glossary.
- **Size:** M.

## 6.5 N17: offline S3 evaluation (D9)
- **Covers:** N17, R9, D9.
- **Depends on:** 6.4, 1.6 (U10). **Owns:** new `backend/scripts/eval_redlines.py`, new `tests/unit/test_eval_redlines.py`.
- **Steps:** build a synthetic flag from each `rule_test_case` (expected zone, rung, red line) with no S2 call; run N11/C1/C3 selection; call `llm_call.generate_redline` through the fake gateway by default; cheap judge (golden text for template/verbatim; N15 presence checks and red-line rescan); full judge opt-in, same model tier as S2 extraction. Metrics: resolves to target, rung fidelity, C1 compliance, warning rate, traps produce no redline. Print the call count and require `--yes` before any real spend. Cost control (§R9): stratified sampling (`--sample N` per outcome category), cache outputs on N12's `input_hash`, and an opt-in `--batch` mode via `gateway.call_batch_results` (offline only). One-sentence samples cannot measure interference or over-editing, so add a `--seed-findings` mode that runs the 38 seed-contract findings for those two metrics. Report only; it never gates publishing.
- **Tests:** offline with the fake gateway; call count printed before spend; the deterministic subset is stable across runs.
- **Done when:** tests pass; the CI subset (ladder/stance/C1/C3 over the cases, template golden output, rung self-consistency) runs without an LLM.
- **Size:** M.

---

# Stage 7 — S7 Repository/Versioning and DP stream (parallel to Stages 2–5)

**R1 is not considered done until §B4 (3.7) and the stale-version guard (3.8) have landed.** Without them, `POST /redlines` would redline a stale version once new versions get clauses. Tasks 7.2 and 7.3 land earlier in the waves (W5/W6) because nothing deploys mid-plan; **if the owner ever ships a partial build, 7.2 and 7.3 must not be shipped without 3.7 and 3.8.**

## 7.1 U1: raw keys per version and run; `run_ingest(run_id=…)`
- **Covers:** U1, R1 fix items 1 and 5.
- **Owning pillar:** Document Processing for U1 (raw keys); S7 Repository/Versioning for R1 item 1 (`run_id` reuse).
- **Depends on:** 1.3 (`ingest.py`). **Owns:** `app/services/document_processing/ingest.py`, `tests/unit/test_dp_ingest.py`.
- **Context:** `ingest.py:250-251` hardcodes `contracts/{id}/v1/{extract,parse}.json`, so reprocessing v2 overwrites v1's raw files; the run row is created inside the task (`ingest.py:214`).
- **Steps:** keys `contracts/{cid}/v{n}/runs/{run_id}/{extract,parse}.json`; `run_ingest(factory, cid, vid, *, run_id=None)` reuses a pre-created `running` row when given; v1 and reprocess callers unchanged.
- **Tests:** keys are per run; a passed `run_id` is reused; v1 path unchanged.
- **Size:** S.

## 7.2 R1: promote in the same transaction as the clause write; failure path
- **Covers:** R1 fix items 2–3, D5.
- **Owning pillar:** S7 Repository/Versioning.
- **Depends on:** 7.1. **Owns:** `app/services/document_processing/ingest.py`, `app/db/repositories/analysis_repo.py` (`demote_runs_for_other_versions`), `app/db/repositories/qa_cache_repo.py` (clear helper), `tests/unit/test_versioning.py`, `tests/unit/test_dp_ingest.py`.
- **Context:** `run_ingest` overwrites parties, metadata, title, `canonical_text`, counterparty, type and context unconditionally; a failed ingest of any version marks the contract `failed` (`ingest.py:424-435`).
- **Steps:** lock the contract row; `promote = version_id == current_version_id or version_number > current.version_number`; always write clauses, signatories, fields, version text and page count; only when promoting write parties, metadata, type, `canonical_text`, counterparty, context, `current_version_id`, status `ready` (an `executed` contract stays `executed`, D5), title for v1 only, demote other versions' `analysis_run.is_current`, clear `qa_cache`. On failure, set the contract `failed` only if this version is current; otherwise only `fail_run`.
- **Tests:** success promotes every contract-level field, demotes the old run and clears `qa_cache`; failure leaves the contract and v1 intact; out-of-order v3 then v2; `executed` stays.
- **Size:** L.

## 7.3 R1: rewrite `store_version`; 202 route; version status
- **Covers:** R1 fix items 6–7.
- **Owning pillar:** S7.
- **Depends on:** 7.2. **Owns:** `app/services/repository/service.py`, `app/api/routes/repository.py` (`create_version` and `ContractVersionResponse`), `app/services/document_processing/ingest.py` (delete `extract_canonical_text`), `tests/unit/test_versioning.py`, `tests/unit/test_repository_api.py`, and the tests of `extract_canonical_text` (delete them).
- **Context:** `store_version` (`repository/service.py:22-106`) calls `extract_canonical_text` (an Extend upload + parse), stores under `contracts/{cid}/versions/{n}/{filename}` with the raw filename (`:80-82`) via a sync `storage.put`, and flips `current_version_id` immediately.
- **Steps:** follow §R1 fix item 6 in order (validate, lock, 409 `processing`, sweep stale runs, 409 `version_in_progress` unless same sha256 returns the existing row, 409 `duplicate_version`, `n = MAX+1`, parent = `current_version_id`, insert version with `contracts/{cid}/v{n}/{safe_filename}` + a `running` `ingest_run`, commit, `await asyncio.to_thread(storage.put, …)`). Delete `extract_canonical_text`. The route returns 202 and schedules `run_ingest(…, run_id=…)`. `ContractVersionResponse` gains `status`, `status_reason`, `is_current` from the latest `ingest_run`.
- **Tests (§R1):** upload doesn't flip current and makes no Extend call; 202 + scheduled with `run_id`; 409 while pending; idempotent on the same sha256; 409 on duplicate of current; parent = current.
- **Size:** L.

## 7.4 R1 + U6: sweep, reprocess guards
- **Covers:** R1 fix items 8–9, U6, C8.
- **Owning pillar:** S7 (U6: DP).
- **Depends on:** 7.3. **Owns:** `app/api/routes/documents.py`, `app/services/document_processing/ingest.py` (`sweep_stale`), `app/main.py`, tests.
- **Steps:** `sweep_stale` also fails `ingest_run` rows `running` > 15 minutes; call it at startup (`main.py:29`) and lazily on versions/document-detail reads. Reprocess: 409 while a version is pending; `force` deletes only the current version's runs and refuses (409 `decided_redlines`) while any non-`proposed` redline exists on that version (C8), deleting only `proposed` ones otherwise.
- **Tests:** stale sweep at startup and lazily; reprocess 409 while pending; force refused with decided redlines.
- **Size:** M.

## 7.5 R1 (S2 side): run currency after promotion; reuse scoped by version
- **Covers:** R1 fix item 9 (S2 bullet).
- **Owning pillar:** Contract Analysis (S2).
- **Depends on:** 1.7 (`service.py`), 7.2. **Owns:** `app/services/contract_analysis/service.py`, `app/db/repositories/analysis_repo.py` (`get_current_run` version filter), tests.
- **Steps:** a run that finishes after a promotion is not marked current; `_find_reusable_run` (`service.py:281`) and `get_current_run` (`analysis_repo.py:177`) filter by `contract.current_version_id`.
- **Tests:** the S2 race (finish after promotion).
- **Size:** S.

## 7.6 R1 follow-ons: precedent search on the current version
- **Covers:** R1 fix item 10 (first bullet; the second is 9.1).
- **Owning pillar:** S7.
- **Depends on:** 7.2. **Owns:** `app/services/repository/vector.py`, tests.
- **Steps:** filter `precedent_search` to clauses of each contract's current version.
- **Tests:** no duplicates across versions.
- **Size:** S.

## 7.7 R2: the clause matcher (pure)
- **Covers:** R2 (matcher), X2.
- **Owning pillar:** S7 (module under DP's package).
- **Depends on:** 0.1. **Owns:** new `app/services/document_processing/clause_matching.py`, new `tests/unit/test_clause_matching.py`.
- **Steps:** implement §R2 exactly: normalisation (NFKC quotes and dashes, strip leading labels, cross-refs → `section #`, collapse whitespace, lowercase); level-1 passes hash → norm-hash → unique normalised title → same type (not `other`) `token_set_ratio ≥ 85` → any type ≥ 92; children within a matched parent, breadth-first: hash → norm-hash → fuzzy ≥ 85 → local pass (best both ways, ≥ 60, ≥ 10 above runner-up); orphan children any type ≥ 92 global; length guard min/max ≥ 0.25; `split_from_key` when `partial_ratio ≥ 90` against a longer previous clause; one-to-one; ties by `fuzz.ratio`, then ordinal distance. Return `{ordinal: Match(clause_key, method, score, split_from_key)}`.
  - **Relative-label pass for children (§R2, "after U2 lands"):** U2 (7.9) lands in W1, so include it now: within a matched parent, before the fuzzy child passes, match children whose relative label (the last segment of `section_number`, e.g. `1` in `11.1` or `a` in `2(a)`) is equal and unique on both sides, as method `title`. When either side has no `section_number`, the pass does nothing.
- **Tests (§R2 Matcher):** relative-label child match after a parent renumber (`11.1` → `12.1`); identity reuse; insert at top keeps all keys; move; split and merge; number edits; heading rename; deletion; a within-parent counter at about 75; the 9.3/9.4 near-miss stays unmatched; the length guard; keys unique per version.
- **Size:** M.

## 7.8 R2: ingest hook, clause migration, re-link redlines
- **Covers:** R2 (hook and schema), C9 (recovery), X2.
- **Owning pillar:** S7 (+ DP for `ingest.py`, `clause_repo.py`).
- **Depends on:** 7.4, 7.7, 3.7 (migration order). **Owns:** `app/services/document_processing/ingest.py`, `app/db/repositories/clause_repo.py`, `app/db/models/clause.py`, new migration M5, tests.
- **Context:** `replace_clauses` sets `clause_key=uuid.uuid4()` (`clause_repo.py:120`; the plan says `:118`).
- **Steps:** between `build_result` (`ingest.py:268`) and `replace_clauses` (`:285`): `prev` = this version's own rows (same-version reprocess) else the `parent_version_id` rows; call `match_clauses`; `replace_clauses(…, matches=None)` takes `clause_key` from the match or `uuid4()`; write `match_method`, `match_score`, `split_from_key`. Migration M5. After clauses are written, re-link `redline.clause_id` by `(contract_version_id, clause_key)` for this version, with a new `clause_repo.relink_redlines(session, contract_version_id)` (a single `UPDATE redline … FROM clause …` in `clause_repo.py`, which this task owns; it does not edit `redline_repo.py`, which 3.8 owns in the same wave).
- **Tests (§R2 Integration):** reprocess keeps keys; v2 inherits keys from v1; S2's index holds across a reprocess; a redline's `clause_id` is re-linked after reprocess.
- **Size:** L.

## 7.9 U2: child `section_number` and `title`
- **Covers:** U2.
- **Owning pillar:** Document Processing.
- **Depends on:** 0.1. **Owns:** `app/services/document_processing/sections.py`, its tests.
- **Steps:** store the child label as a full path (`11.1`, `2(a)`) in `section_number`, and set `title` for numeric children with a run-in heading (`sections.py:370-390`).
- **Tests:** fixtures produce `11.1`, `2(a)`; level-1 unchanged.
- **Size:** S.

## 7.10 U3 (optional): defined terms at ingest
- **Covers:** U3.
- **Owning pillar:** Document Processing.
- **Depends on:** 5.2 (reuse `glossary.defined_terms`), 7.8. **Owns:** `app/services/document_processing/pipeline.py` and a new storage location chosen with the DP owner (no migration without the owner's go-ahead).
- **Steps:** only if the owner wants it; N2 already computes terms on the fly.
- **Size:** S.

## 7.11 U4: derive `deal_value_band` and `data_sensitivity`
- **Covers:** U4 (first two parts), C1 (upstream fix).
- **Owning pillar:** Document Processing.
- **Depends on:** 1.3. **Owns:** `app/services/document_processing/context_capture.py`, its tests.
- **Steps:** derive `deal_value_band` from the extracted `total_value_amount` when the user gave none, using band thresholds read from the seed playbooks' `applies_when`/`conditions`. **If no thresholds are defined anywhere, stop and report** — do not invent them. Derive `data_sensitivity` from `regimes` with an explicit mapping table. Leave `counterparty_tier` unset (owner decision); N9 reports rungs withheld for it. A user-typed value always wins.
- **Tests:** derived band; user value wins; missing amount leaves the key absent.
- **Size:** S.

---

# Stage 8 — Playbook stream (+ one S2 task)

## 8.1 U5: `resolve_pinned`, public helpers, `offerable_positions`
- **Covers:** U5.
- **Owning pillar:** Playbook.
- **Depends on:** 1.1 (`layer1_structural.py`), 1.5 (`evaluator.py`). **Owns:** `app/services/playbook/routing.py`, `app/services/contract_analysis/evaluator.py` (public alias only), `app/services/contract_analysis/layer1_structural.py` (public alias only), `tests/unit/test_playbook_routing.py`.
- **Steps:** `resolve_pinned(session, version_ids, context) -> ResolveResponse` (the same merge as `resolve`, `routing.py:288`, but over exactly the given versions); public `effective_limits = _effective_limits` (`evaluator.py:367`) and `find_red_line_matches = _find_red_line_matches` (`layer1_structural.py:238`); `offerable_positions(rule, context) -> list[(position, missing_keys)]` wrapping `_match_with_missing_keys` (`routing.py:90`).
- **Tests:** pinned resolution ignores a newer published version; missing keys reported.
- **Size:** M.

## 8.2 R3 (schema): `playbook_exception` migration
- **Covers:** R3 (migration), X3, P1-D (index, superseded), §B4 (`playbook_exception`), D8 (suspension columns).
- **Owning pillar:** Playbook.
- **Depends on:** 3.13 (the `dedup_key` formula), 1.2 (migration order). **Owns:** new migration M3, `app/db/models/exception.py`, new `tests/unit/test_exception_migration.py`.
- **Steps (in this order):**
  1. Add the new columns (all nullable at first).
  2. **Backfill `clause_key` and `rung` before anything reads them:** `clause_key` from the linked `flag.clause_key` via `flag_id`; `rung` from `rule_position.rung` via `position_id`. Rows with no `flag_id` keep `clause_key` NULL. Today's accept-created rows never set `flag_id` (`operations.py:223-255`), and a forced reprocess nulls it (FK `SET NULL`), so these rows exist.
  3. Backfill `dedup_key` in SQL with the 3.13 formula, `red_line_id` taken from the linked flag:
     `COALESCE(rule_key, 'rl:'||flag.red_line_id, 'flag:'||flag_id, 'exc:'||id) || '|' || COALESCE(clause_key::text, CASE WHEN flag_id IS NULL THEN 'exc:'||id ELSE 'contract' END)`.
     Every row gets a non-NULL key; then set it NOT NULL.
  4. Collapse duplicate open rows per `(contract_id, dedup_key)` (keep newest, rest `withdrawn`). Because step 2 ran first, the gate's existing per-`(rule_key, clause)` rows (`gate.py:308-313`) get different keys and are not collapsed. Rows with no flag link carry an `exc:<id>` key, so they are never collapsed; list how many there are in the migration's log output for the owner.
  5. Backfill `decided_by`/`decided_at` from `approved_by`/`approved_at`; status CHECK; unique `(contract_id, dedup_key) WHERE status IN ('requested','unassigned','approved')`; convert `required_info` to a JSON list.
- **Tests:** collapses true duplicates and enforces the index, including with a NULL `rule_key`; **two clauses that share one rule both keep their open row**; two legacy accept rows with no `flag_id` for the same rule both survive; a row with rule_key, red_line_id and flag_id all null gets a non-NULL key and the `SET NOT NULL` succeeds; the SQL keys equal 3.13's Python keys on the same fixtures; `clause_key`/`rung` backfilled from flag and position; downgrade.
- **Size:** M.

## 8.3 R3 (workflow): state machine, role rules, required info, SLA and expiry
- **Covers:** R3 (state machine, role rules, identity, required info, SLA and expiry), D6.
- **Owning pillar:** Playbook.
- **Depends on:** 8.2. **Owns:** new `app/services/approvals/workflow.py`, `app/db/repositories/exception_repo.py`, new `tests/unit/test_approval_workflow.py`.
- **Context:** `exception_repo.py:1-8` defers transitions to a "task 4.8" that never covered them. `approver_role.level` is not a total order (`cfo` and `general_counsel` are both 4).
- **Steps:** every transition loads `FOR UPDATE`; the §R3 table (reassign, approve, reject with note, withdraw; approved past `expires_at` reads `expired` and is materialised on the next transition or list). **On approve, set `expires_at = today + 12 months`** (the §R3 recommended default) unless the request body gives another date; keep the 12 as a module constant `DEFAULT_EXPIRY_MONTHS` (a `config.py` setting is not allowed here: that file belongs to the 2.4 → 3.11 → 9.6 chain). approving `unassigned` → 409 `no_approver`; terminal states. Role rules per row: block/non-negotiable → exactly `general_counsel` else 403; escalate red line or yellow → assigned role, same `function` at a higher `level`, or `general_counsel`; cross-function denied (D6). `decided_by` (required) + `acting_role_key`, documented as self-asserted. Approve requires `provided_info` with a non-empty answer per item (422). `overdue`/`overdue_by` computed on read with an injectable clock. A **suspended** row (`suspended_at` set by 6.3, D8) keeps its status and can still be approved, rejected, reassigned or withdrawn; any of those clears `suspended_at`/`suspended_reason`; list endpoints expose `suspended: bool`.
- **Tests (§R3):** every transition and each disallowed one (double approve, approve `unassigned`); block **and non-negotiable** rows: `commercial_counsel` and `cfo` 403, GC passes; approve sets `expires_at` 12 months out; a suspended row can be approved and the suspension clears; yellow: same function higher passes, cross-function denied, GC passes; per-row floor; reassign below floor 409; missing info/no-note 422; overdue with a frozen clock; expired excluded from reuse; two concurrent approvals → one success, one 409.
- **Size:** L.

## 8.4 R3 (API): exceptions routes, `approval_state`, redline `exception_status`
- **Covers:** R3 (endpoints, effects).
- **Owning pillar:** Playbook.
- **Depends on:** 8.3, 3.8 (`review.py`), 3.14 (`schemas/redline.py`). **Owns:** new `app/api/routes/exceptions.py`, new `app/schemas/exception.py`, `app/schemas/review.py`, `app/api/routes/review.py` (DTO field), `app/schemas/redline.py` (`exception_status`), tests.
- **Steps:** `GET /api/exceptions?status=&role_key=&contract_id=&review_run_id=&overdue=&zone=` sorted by `sla_due_at`; `GET /exceptions/{id}`; `POST …/approve|reject|reassign|withdraw`; `GET /contracts/{id}/exceptions`. OpenAPI description states identity is self-asserted. Run DTO gains derived `approval_state` (`pending|cleared|rejected`; `cleared` needs every non-green flag covered by an approved or pre-approved exception and at least one row; a suspended, not-yet-approved row counts as `pending`). `gate_decision` is never modified. `RedlineDTO.exception_status`; a rejection surfaces "approval rejected, redline must be revised" with no automatic revert. No `decision_event` rows.
- **Tests:** list filters; `approval_state` derivation, including a suspended row → `pending`; `gate_decision` unchanged.
- **Size:** M.

## 8.5 R3 + C7 (gate side): one request per non-green flag, deduped, own approver
- **Covers:** R3 ("gate must create rows for all non-green flags"), C7 (gate dedupe, `pre_approved`).
- **Owning pillar:** Playbook (gate is shared with S3).
- **Depends on:** 8.3, 3.13, 2.3. **Owns:** `app/workflows/gate.py`, `app/services/approvals/resolver.py`, `tests/unit/test_gate.py`.
- **Context:** `_create_approval_requests` (`gate.py:281-334`) keys on `(rule_key, clause_id)` among worst-zone flags only, with one shared approver; with red worst, yellow flags get no rows.
- **Steps:** for every non-green flag: skip `pre_approved`; `resolve_for_flag`; compute `dedup_key`; look up a row with that key in `requested`, `unassigned` or `approved` (materialise an expired approval first, as in 8.3). Approved and unexpired → covered, create nothing; open → update in place; none → insert one carrying `flag_id`, `parameter_values`, `clause_key`, `rung`, `floor_role_key`, `sla_due_at`. **Keep 2.3's quality-failure-only path** (requests only for the flags of interfering redlines, a green flag routed as yellow); route it through the same per-flag lookup.
- **Tests:** one block + one yellow flag → two rows, the yellow one approvable by its own role; gate and accept dedupe to one row; `pre_approved` yellow → no row; a gate re-run after an approval (cached analysis, same flag) → no new row and no `IntegrityError`; 2.3's quality-only tests still pass (no rows for unrelated green flags; the approver is resolved).
- **Size:** M.

## 8.6 U7: `rule_position` constraints and write-time checks
- **Covers:** U7.
- **Owning pillar:** Playbook.
- **Depends on:** 8.1 (`routing.py`), 4.1 (migration order: M7 follows M6). **Owns:** new migration M7, `app/db/models/playbook.py` (constraints), `app/services/playbook/service.py` and/or `versions.py` (write checks), `app/services/playbook/routing.py` (`merge_rule_strictness`), tests.
- **Steps:** CHECKs on `zone`/`kind`; partial unique one preferred per rule and `(rule_id, rung)` (collapse violators first or stop and report if seed data violates); on write, a yellow rung needs an approver and a non-negotiable rule has 0 fallbacks; `merge_rule_strictness` strips fallbacks when it sets `negotiable=False`.
- **Tests:** each check; merge strips fallbacks.
- **Size:** M.

## 8.7 U9: `rule_position.parameter_values`
- **Covers:** U9.
- **Owning pillar:** Playbook.
- **Depends on:** 8.6 (migration order). **Owns:** new migration M8, `app/db/models/playbook.py`, `app/schemas/playbook.py` (expose on `RulePositionResponse`), seed YAML (values), tests.
- **Steps:** nullable JSONB; populate seed values only for single-parameter rules where `parse_parameter_value` extracts exactly one value from the rung language and it zones to the rung's declared zone; leave null otherwise and list them.
- **Tests:** column round-trip; seed loader accepts the field.
- **Size:** M.

## 8.8 §R7 playbook data-quality findings
- **Covers:** §R7 "Possible playbook data errors".
- **Owning pillar:** Playbook (data).
- **Depends on:** 8.7 (seed files), 8.6 (write checks). **Owns:** the two seed YAML files involved (only after the owner confirms), a note in the report.
- **Steps:** §R7 lists these as possible errors *for the playbook owner*, so this task **reports, it does not edit**:
  1. Vendor insurance fallback 1 (US$3M cyber, declared green, green limit 5M). Recommend yellow (the cautious direction), and note that a yellow rung then needs an `approver_role_id` under U7's write check (8.6), so the owner must name the approver at the same time.
  2. Mutual NDA survival rung 2 (declared yellow, value zones green). Recommend leaving it yellow unless the owner confirms green.
  3. Edit the seed YAML only for a finding the owner has confirmed, with the approver they name.
- **Done when:** both findings, with file and line, are in the report for the owner; any confirmed change is applied and passes 8.6's write checks.
- **Size:** S.

## 8.9 U11: S2 `input_hash`, exception reuse matching, risk-score scope
- **Covers:** U11.
- **Owning pillar:** Contract Analysis (S2).
- **Depends on:** 7.5 (`service.py`), 8.2 (`rung` column). **Owns:** `app/services/contract_analysis/service.py`, `app/services/contract_analysis/exceptions.py`, tests.
- **Context:** `apply_exception_reuse` (`exceptions.py:59-81`) matches on `position_id` + full `parameter_values`, so it never matches a parameter rule and breaks on republish.
- **Steps:** add `contract.context`, `party_role`, `counterparty_id` and the reuse setting to `input_hash`; match reuse on `(rule_key, rung)` plus the deciding parameter; scope the risk-score read to the current run.
- **Tests:** approve, re-analyse, and the flag reads `pre_approved` even after a republish; a context change produces a new run.
- **Size:** M.

---

# Stage 9 — After X1/X2 (plan Wave 5)

## 9.1 P2-H: Version Comparison redesign (§R2)
- **Covers:** P2-H (as redesigned in §R2), R1 follow-on (version comparison reads each version's clauses).
- **Owning pillar:** S7 Repository/Versioning (§R2: "Owner: S7 … for the matcher hook, P2-H and N14's trigger").
- **Depends on:** 7.8, 5.1. **Owns:** `app/workflows/version_comparison.py`, `app/core/diff/aligner.py`, `app/workflows/version_semantic_summary.py`, `app/schemas/versions.py`, `app/api/routes/versions.py` (response model only), `tests/unit/test_version_comparison.py`, `tests/unit/test_version_semantic_summary.py`.
- **Context:** `version_comparison.py:84` loads current-version clauses and buckets a whole-document diff by offset overlap. `aligner.align` keys on its own dataclass's `clause_id` (`aligner.py:14-18`) and has no production caller.
- **Steps:** load clauses per version (`get_clauses_for_contract(version_id=…, level="all")`); 409 `version_not_processed` when a version has none; `align` keys on `clause_key`, computes unchanged on normalised text, exposes `renumbered`, adds `moved` via LIS of old ordinals per level and parent, emits deletions at their old position; word-mode diff per modified pair with `Diff_Timeout=0`; parents diffed on their own lead-in text only. New response: `clauses[]` with `{clause_key, change, renumbered, old, new, parent_key, level, changes[]}`, plus `match_method` and `summary_counts`; drop `global_changes`. Update `version_semantic_summary.py:38-43`.
- **Tests (§R2 P2-H):** insert at top → no `moved`, one insert; move; delete at old position; insert on a boundary; determinism.
- **Size:** L.

## 9.2 N14 (part 1): the counterparty-response classifier
- **Covers:** N14 (classifier), D10, R2 (N14 design).
- **Depends on:** 5.1. **Owns:** new `app/services/redline/response_detection.py`, new `tests/unit/test_response_detection.py`.
- **Steps:** pure `classify(original, our_final, next_text, key_map) -> (kind, detail)`: rewrite cross-references through the key map first; equals final → `accepted`; equals original → `ignored`; all original→final hunks present (3 tokens context) → `accepted_with_changes`; some → `partially_accepted` (ratio); none → `countered`; unmatched with nothing among unmatched siblings under the matched parent (floor 50) → `removed`.
- **Tests:** the six classes; a retargeted cross-reference reads as countered.
- **Size:** M.

## 9.3 N14 (part 2): storage, trigger, and closing suspended requests
- **Covers:** N14 (storage, trigger), R2 (S7 trigger), N15 (close half, D8), D10, P1-F (keeps the reviewer view reviewer-only until step 2).
- **Owning pillar:** S7 for the trigger; S3 for the classifier and storage.
- **Depends on:** 9.2, 7.8, 6.3, 9.5 (migration order: M10 follows M9). **Owns:** new migration M10, `app/db/models/nms.py`, `app/services/document_processing/ingest.py` (post-success hook), new `app/services/redline/response_runner.py`, tests.
- **Steps:** M10 columns and index. In the same migration, recreate `counterparty_pattern` exactly as 4.1 left it but with `WHERE actor = 'reviewer'`, so counterparty outcomes never leak into "our team accepted N of M" while 9.4 is blocked. This is a reviewer-only filter, not the forbidden counterparty-only filter: today every row is `reviewer` (the column default), so memory never goes empty. After a successful ingest of a version with a parent, for each redline from the parent version that our reviewer accepted (rejected ones were never sent), classify the same-`clause_key` clause and write a `decision_event` with `actor='counterparty'` (accepted→`accepted`, ignored→`rejected`, else `countered`, fine kind in `response_detail`); idempotent via the unique index. When the kind is `accepted` and the redline's exception is suspended (6.3), move it to `withdrawn` with reason `counterparty_accepted_green_residual` by **calling 8.3's `workflow.withdraw(...)`** (this task calls it and does not edit `workflow.py` or `exception_repo.py`).
- **Tests:** idempotent re-detection; rejected redlines excluded; suspended request closed; a counterparty event does not change the reviewer-view `accept_rate`.
- **Size:** M.

## 9.4 P1-F step 2: split the views by actor (BLOCKED until N14 produces events)
- **Covers:** P1-F (step 2), N14 (negotiation memory), R2 (memory side), D3 (real query).
- **Depends on:** 9.3, 6.1 **and** the owner confirming N14 is producing events in a deployed DB. **Owns:** new migration M11, `app/db/repositories/nms_repo.py`, `app/services/redline/stance.py`, `app/services/redline/eligibility.py` (D3 hook only), tests.
- **Steps:** `counterparty_pattern` filters `actor='counterparty'`; a new reviewer-stats view carries the 4.1 numbers; `build_nms_context` labels each source; add `nms_repo.counterparty_accepted_rung0(counterparty_id, rule_key)` over `actor='counterparty'` events and wire it into 6.1's `eligibility.counterparty_accepted_rung0` hook (this task then also owns `app/services/redline/eligibility.py`, after 6.1).
- **Tests:** the view filters on actor; both labels present; D3: Firm green flag is redlined at rung 0 only when a counterparty `accepted` event at `preferred` exists for that rule.
- **Do not:** start before the owner's confirmation, or memory goes empty.
- **Size:** M.

## 9.5 R5: DP typing fix for untitled run-in children
- **Covers:** R5 (root-cause fix), N6 prerequisite.
- **Owning pillar:** Document Processing (+ S2 reads `issue_keys`).
- **Depends on:** 7.9 (U2), 8.7 (migration order). **Owns:** `app/services/document_processing/clause_typing.py`, `app/db/models/taxonomy.py`, new migration M9, the taxonomy seed, tests.
- **Context:** children inherit the parent's type (`clause_typing.py:198-200`), so untitled run-ins under "GENERAL PROVISIONS" become `other`.
- **Steps:** `clause_family.presence_patterns` JSONB with the §R5 patterns (assignment, amendment, notices, entire agreement, force majeure, breach notification, sub-processors); type an untitled level≥2 clause under an `other`/`miscellaneous` parent from its first sentence; set `issue_keys` on parents; exclude definitions, recitals and the preamble.
- **Tests:** the 17.x run-in children get assignment, amendment, entire agreement, force majeure and notices; Layer 1 on the four fixtures gives missing = {audit, compliance, insurance, subprocessors, suspension}.
- **Size:** M.

## 9.6 N6 gate and the labelled seed set (insertion stays disabled)
- **Covers:** N6 (gate), R5 (gate and enable threshold).
- **Depends on:** 9.5. **Owns:** new `app/services/redline/insertion_gate.py`, `app/core/config.py` (`redline_insertion_families: list[str] = []`), new `seed/contracts/data/halcyon/missing_expected.yaml`, new `tests/unit/test_insertion_gate.py`.
- **Steps:** the five deterministic conditions of §R5; heading with a body under 40 chars → `append`, not insert. Draft `missing_expected.yaml` with every entry marked `reviewed: false`; it must be hand-labelled by the owner independently of the patterns. A test asserts zero false inserts from the gate against the reviewed labels; while labels are unreviewed, it is marked `xfail(strict=False)` with that reason.
- **Done when:** the gate exists; the allowlist is empty; the owner has the labelling task. Report as a deviation from §R5: its CI test "asserting zero false inserts" is `xfail` until the owner marks the labels reviewed, then becomes a hard test (remove the `xfail`).
- **Do not:** enable any family.
- **Size:** M.

## 9.7 N6 insertion builder (disabled)
- **Covers:** N6 (insertion design), R5 (insertion design).
- **Depends on:** 9.6, 6.4 (`generate.py`), 1.3/1.4 (party roles). **Owns:** new `app/services/redline/insertion.py`, `app/services/redline/generate.py` (the allowlist-gated call only), `tests/unit/test_insertion.py`.
- **Steps:** anchor after the last level-1 clause of an adjacent family, else before `signature_block`, else after General; next top-level number or `N.(last+1)`; never renumber; rung-0 language for each `required_rule_keys` entry in rule_key order with party names from the role map; `clause_id=NULL`, one insert change. Not called from `generate_for_flags` unless the family is on the (empty) allowlist and the flag passes 9.6's gate; never for `unverified_missing` (§R5 gate condition 1, which supersedes N6's "firm stance only" note).
- **Tests:** anchor, number, single insert; the 08 "SAFEGUARDS" empty-body case gives append; an `unverified_missing` flag is never inserted; with the empty allowlist, `generate_for_flags` never calls the builder.
- **Size:** M.

---

# Stage 10 — Docs, stale comments, final verification

## 10.1 Correct the status doc
- **Covers:** Part A §0.
- **Depends on:** Stages 1–9 (as far as they landed). **Owns:** `redlining&suggestion_status.md`.
- **Steps:** add a corrections banner at the top (the way `contract_analysis_status.md` had one): every row of plan §0, plus what this plan changed, and the code contradictions found while writing this plan (see the end of this document). Do not describe uncommitted work as merged.
- **Size:** S.

## 10.2 Fix the stale comments
- **Covers:** P2-K (stale comments), U12 (comment), R2 ("Fix the false comment").
- **Depends on:** 7.8 (so the comment states the truth), 8.9 (`service.py`). **Owns:** `app/services/contract_analysis/service.py` (comment at `:539-546`), `app/api/routes/redlines.py` (toggle docstring), `app/db/models/redline.py` (`:22-27` bare-`'fallback'` comment; `:53-55` FK comment if 3.7 added the FK), `app/db/models/nms.py` ("nothing populates them yet"), `app/db/repositories/exception_repo.py` ("task 4.8" docstring), `app/workflows/gate.py` (document `auto_applied` = "no approval needed; nothing applied to redlines"), `db/views.sql` (`v_rule_usage` comment only; the view itself is S9's call).
- **Steps:** rewrite each to state current behaviour.
- **Size:** S.

## 10.3 (Optional) old `frontend/` type updates
- **Covers:** R3 frontend note; P2-I shape.
- **Owns:** `frontend/lib/api/types.ts`.
- **Steps:** add `needs_approval` to `GateDecision` (`:36`); new `RedlineDTO` fields; keep `RedlineHistoryItem` (`:257`) as the 4.2 shape.
- **Size:** S.

## 10.4 Final verification
- **Depends on:** every non-blocked task. **Owns:** no files.
- **Steps:**
  1. Full backend unit suite and `tests/integration` with 0.1's command (raise the alarm to 900 s); compare with the baseline.
  2. Run the S3 suites in alphabetical and reverse order (0.2's check).
  3. `ruff check` and `ruff format --check` on every touched file (from `git status`).
  4. `uv run alembic upgrade head --sql` from base to head; confirm M1–M10 are a single linear chain (M11 only if unblocked).
  5. A scripted end-to-end check with `FakeLLMGateway` and mocked sessions: pipeline → gate → accept a yellow redline → one exception row → regenerate → decided redline kept → history shows the event. No network, no DB.
  6. Grep guards: no `delete_redline_for_flag_in_run`; no `routing.resolve(` under `services/redline`; no `str(flag.detail)` in `llm_call.py`; no `"of your own"` reachable for a rule-matched flag; `redline_insertion_families` is empty.
  7. List every file changed since the 0.1 snapshot.
- **Done when:** a written summary lists results and remaining risks. **No commit, push, stash or reset.**
- **Size:** M.

---

## 3. Dependency summary (quick reference)

```
0.1 ── 0.2 ── 2.1 ─┬─ 2.2
                   ├─ 2.3 ── 3.13 ─┬─ 8.2 ── 8.3 ─┬─ 3.14 ── 3.8 ── 3.9 ── 3.10 ─┬─ 3.11
                   │               │              ├─ 8.4                        └─ 3.12
                   │               │              └─ 8.5
                   ├─ 2.4 ─┐
                   └─ 2.5 ─┴─ 3.1 ── 3.2 ── 3.3 ── 3.4 ── 3.5 ── 3.6
3.7 ── 3.8    3.2 ── 4.1 ── 4.2    8.2 ── 3.7 (migration order: M3 before M4)    8.1 ── 1.6 ── 3.1
3.14 ── 5.1 ── 5.2 ── 5.3 ── 5.4 ;  5.2 ── 5.5 ── 5.6 ── 5.7 ── 5.8 ── 5.10 ── 5.11 ── 6.1 ── 6.2 ── 6.3 ── 6.4 ── 6.5
3.12 ── 5.9 ── 5.10
0.1 ── 1.1 ─┬─ 1.4 ── 1.6 ── 1.7 ── 7.5 ── 8.9      1.1 ── 1.2 ── 1.3 ── 7.1 ── 7.2 ── 7.3 ── 7.4 ── 7.8 ── 9.1   (7.2 ── 7.5)
            └─ 8.1 (with 1.5) ── 3.5, 3.6, 5.3, 5.7, 8.6 ── 8.7 ── 8.8
1.2 ── 1.3 ── 7.11
7.7 ── 7.8 ;  7.9 ── 5.4, 9.5 ── 9.6 ── 9.7 ;  5.1 ── 9.2 ── 9.3 ── 9.4 (blocked: owner confirms N14 events)
R1 done ⇐ 3.7 + 3.8
```

## 4. How to orchestrate

1. Run W0, then launch each wave's tasks as parallel agents. Give each agent its task text, §0, the §2.3 conflict table and the §2.4 migration rules.
2. After each wave, check each report against its "Done when", run the task's own test file once yourself, and only then start the next wave.
3. If an agent reports it needed a file it does not own, resolve it in the conflict table before re-running; never let two agents edit one file.
4. Keep a running list of "decisions the owner should know about" from the reports; surface it at 10.4.
5. Blocked or owner-gated items (2.2's live run, 7.10, 9.4, 9.6's labels, both of 8.8's findings (insurance and NDA), 4.2's shape confirmation) stay parked until the owner acts.

---

## 5. Traceability: plan item → task

Every ID in `redlining&suggestion_plan.md` is implemented by a task, owned by a cross-stream task in this plan, or listed as not in this plan with a reason.

| Plan item | Task(s) |
|---|---|
| P1-A | 2.1 (rebase, tests), 2.2 (measurement), 2.3 (gate quality-only branch); 5.8 extends the rebase |
| P1-B | 3.1 |
| P1-C | 3.7 (indexes, corrected), 3.8 (logic, run-scoped reads) |
| P1-D | 3.14 (state machine, locking, typed inputs); index superseded by §R3 → 8.2 |
| P1-E | 2.4 |
| P1-F | 4.1 (step 1), 9.4 (step 2, after N14) |
| P2-A | 5.9, 5.10 (sized by 2.2) |
| P2-B | 5.1 |
| P2-C | 5.6 |
| P2-D | 5.2 (+ 5.3, 5.4) |
| P2-E | 3.10, 3.11; the `gather` "Verify" item is removed by 3.5 (C6) |
| P2-F | 3.12 |
| P2-G | 5.5 (+ 5.10 for anchored refine) |
| P2-H | 9.1 (as redesigned in §R2) |
| P2-I | 4.2 (+ 10.3 optional frontend type) |
| P2-J | 5.11 (+ 2.1's `unanchored`) |
| P2-K | 3.14 (decision `clause_type` fallback), 5.11 (DTO, reserved statuses), 10.2 (stale comments, `auto_applied` doc, `v_rule_usage` docstring), 5.5 (`select_best_objection`, via C4) |
| P3 (§4) | Not in this plan: DOCX export, jump-to-rung, "modified" outcome (undecided owner decisions); approval workflow endpoints → 8.3/8.4 (UI → X7, not here) |
| X0 | 1.1 |
| X1 | 7.1–7.6 (via R1) |
| X2 | 7.7, 7.8 (via R2) |
| X3 | 8.2–8.5 (via R3) |
| X4 | 1.7 (restated: the blocking call is now Layer 2's executor, not `call_batch`) |
| X5 | Not in this plan: needs an owner decision on a hosted embedding provider and the owning pillar |
| X6 | Not a code task: owner ops (bring the live DB to head); recorded in 0.1 and §2.4 |
| X7 | Not in this plan: frontend pillar (UI) |
| C1 | 3.3 (+ 7.11 upstream via U4) |
| C2 | 3.2 (+ 5.6 for dependency flags as secondary issues) |
| C3 | 3.3 (+ 6.1 under stance policy) |
| C4 | 5.5 |
| C5 | 3.7 (index grain), 3.14 (decision side, first half), 5.6 (one `decision_event` per addressed `rule_key`) |
| C6 | 3.5 |
| C7 | 3.13 (shared resolver), 3.14 (accept side), 8.5 (gate side) |
| C8 | 7.4 (via U6) |
| C9 | 2.5 (409), 7.8 (re-link by `clause_key`) |
| C10 | 3.4 |
| N1 | 3.6 |
| N2 | 5.2 (glossary), 5.3 (sent to the model) |
| N3 | 5.3 |
| N4 | 5.3 |
| N5 | 5.4 |
| N6 | 9.5 (prerequisite typing fix), 9.6 (gate, disabled), 9.7 (builder, disabled); 3.2 skips `missing` meanwhile |
| N7 | 5.7 |
| N8 | 5.7 |
| N9 | 5.7 (missing keys), 6.1 (stance-withheld) |
| N10 | 5.8 |
| N11 | 6.1 |
| N12 | 3.12 |
| N13 | 3.9 |
| N14 | 9.2, 9.3 (+ 9.4 memory side) |
| N15 | 6.3 (+ 9.3 close half) |
| N16 | 6.2 (eligibility table), 6.4 (transfer) |
| N17 | 6.5 |
| §B4 | 3.7, 3.8 (redline); 8.2 (`playbook_exception`, superseded by §R3); 5.6 (`decision_event` per rule) |
| U1 | 7.1 |
| U2 | 7.9 |
| U3 | 7.10 (optional) |
| U4 | 7.11 (`counterparty_tier` source not in this plan: owner decision) |
| U5 | 8.1 |
| U6 | 7.4 |
| U7 | 8.6 |
| U8 | 1.2, 1.3, 1.4 (superseded by §R4); `OWN_ORG_NAMES` itself is the owner's ops action |
| U9 | 8.7 |
| U10 | 1.6, 3.1 (the `analyze(review_run_id=…)` caller) |
| U11 | 8.9 |
| U12 | 1.1 (X0), 10.2 (comment) |
| R1 | 7.1–7.6, 9.1 (version comparison reads each version's clauses); done only after 3.7 + 3.8 |
| R2 | 7.7, 7.8 (matcher, hook, schema), 9.1 (P2-H), 9.2–9.4 (N14), 10.2 (comment) |
| R3 | 3.13 (resolver), 8.2, 8.3, 8.4, 8.5, 10.3 (optional frontend `needs_approval`) |
| R4 | 1.2, 1.3, 1.4 (+ 3.1 for S3 surfacing `guessed`) |
| R5 | 9.5 (typing fix), 9.6, 9.7 (gate and insertion, disabled) |
| R6 | 6.1 |
| R7 | 6.3 (N15), 1.5 (training-frequency bug), 8.8 (data findings) |
| R8 | 6.2, 6.4 |
| R9 | 6.5 |
| R10 | §2.1–§2.2 (stage and wave order) |
| D1 | 6.1 |
| D2 | 6.1 |
| D3 | 6.1 (hook returns False until counterparty events exist), 9.4 (real query) |
| D4 | 6.1 |
| D5 | 7.2 |
| D6 | 8.3 |
| D7 | 1.3 step 6 (optional suggestion with confirmation); no silent inference anywhere |
| D8 | 8.2 (suspension columns), 6.3 (suspend), 9.3 (close) |
| D9 | 6.5 |
| D10 | 9.2, 9.3 |
| D11 | 6.2 (built first), 6.4 |
| §8 test hygiene | 0.2 (first two bullets), 2.1 (`test_render.py`) |
| §B3 "Page numbers on the redline" | 5.11 |
| §B3 "DOCX export correction to P3" | Not in this plan (DOCX export is an undecided owner decision) |
| §R7 `personnel_training_frequency_months` | 1.5 |

**Deferred, deliberately not in this plan:** DOCX export with tracked changes; jump-to-rung; the "modified" outcome; `frontend_v2` redlining and approvals UI (X7); a source for `counterparty_tier`; replacing `sentence-transformers` (X5); an `exception_event` history table (§R3 "can come later"); bounding boxes from `parse.json`; recency weighting in negotiation memory; an LLM judge for redlines (§P2-D).

**Task numbering note:** Stage 3 runs 3.1–3.14 but the required order on shared files is not numeric (3.14 lands before 3.8; see §2.3). Waves in §2.2 are authoritative.

---

## 6. Where the code contradicts the plan (found while writing this document)

| Plan says | Code at HEAD | Effect on tasks |
|---|---|---|
| `clause_repo.py:118` assigns `uuid4()` | It is `clause_repo.py:120` | Cosmetic; 7.8 cites `:120`. |
| C8: "A plain reprocess sets `redline.clause_id` to NULL" | A plain reprocess returns 409 `has_analysis` whenever any flag or redline exists (`documents.py:377-382`); `force` deletes `analysis_run` rows, which cascade to their redlines (`:384-395`) | C9 is reachable mainly for redlines with `analysis_run_id` NULL that survive a forced reprocess. 2.5 and 7.4 still apply. |
| X4: `call_batch` polls with `time.sleep` inside `analyze()` | `analyze()` no longer calls `call_batch`. Layer 2 runs `call_structured` in a `ThreadPoolExecutor` (`layer2_content.py:725`), called synchronously from async `analyze()` (`service.py:485`). `time.sleep` (`gateway.py:401`) is now reached only via `playbook/bootstrap.py:324` and `playbook/testing.py:442`; the latter is inside the sync `_call_model_for_pending`, whose async callers are `playbook/versions.py:214` and `:305` | 1.7 wraps `service.py:485`, `bootstrap.py:324` and `versions.py:214`/`:305` in `asyncio.to_thread`. |
| §R7 cites `dpa_processor_1_1.yaml:954-957` | The parameter is also declared in `seed/playbooks/data/halcyon/playbooks/dpa_processor/rules.yaml:812` | 1.5 owns both files and fixes the unit in code. |
| §R10: §B4 provenance must land "before C1 is deployed" | §B4 says "must land before X1" | Followed §B4: R1 is not done until 3.7 + 3.8. |
| D8: a green residual "suspends" the request | §R3's status CHECK has no `suspended` value | M3 adds `suspended_at`/`suspended_reason` with the status unchanged (8.2, 6.3). |
| §R7: rung value "from the rung-0→rung-n word diff (C8)" | C8 is the reprocess collision; the diff table is §R8 (N16) | 6.3 uses 6.2's table. |
| Template test command uses `timeout` | macOS has no `timeout`/`gtimeout` | §0 uses `perl -e 'alarm …'`; 0.1 confirms. |
| (Not a contradiction) new routes need wiring | Routers are auto-discovered (`main.py:56-61`) | New route modules need no registration. |
