# Contract Analysis (S2) — Implementation Plan

**Date:** 2026-11-17
**Companion to:** `contract_analysis_plan.md` (the why). This document is the how: tasks a sub agent can pick up one at a time.
**Item IDs** (P1-A…, P2-…, N1…, C1…) refer to `contract_analysis_plan.md`. Part A = audit fixes, Part B = integration with the Playbook and Document Processing streams.
**Authority:** if any other document disagrees with this one on ordering, ownership or the no-commit rule, this document wins. The only related documents are `contract_analysis_status.md` (the old state, with a corrections banner at the top that must be read first) and `contract_analysis_plan.md` (the why).

---

## 0. Working agreement (applies to every task)

1. **No git writes.** Do not commit, push, stash, checkout, reset, rebase or create branches or worktrees. The owner will commit and push manually after everything is done. Edits go straight into the working tree on local `main`.
2. **Shared working tree, so file ownership matters.** Each task lists the files it **owns**. Edit only those (plus new files it creates). If a task needs a change in a file it does not own, stop and report it; do not edit it. Two tasks that list the same file are **never** run at the same time (see the conflict table in §2).
3. **The tree is already dirty.** Many files (`evaluator.py`, migrations 010–013, `gate.py`, …) are uncommitted work from earlier phases. Never revert or "clean up" changes you did not make. Read a file fully before editing it.
4. **Tests.**
   - Add or extend unit tests in `backend/tests/unit/` for every behaviour change. Use the fake LLM gateway (`tests/fake_llm.py`). No live API calls, no network.
   - Run only the test files named in the task (plus any you add), with a timeout, for example `cd backend && timeout 120 python -m pytest tests/unit/test_scoring.py -q`. Task 0.1 fixes the exact command. A full-suite run happens only in task 7.3.
   - Some suites (for example `test_gate.py`) hung in an earlier audit, probably waiting on a database. Task 0.1 records which suites need one. Do not point tests at the remote database.
5. **Database.** Writing migrations is allowed; **applying** them to any database is not, unless the owner says so. Verify migrations with `alembic upgrade head --sql` (offline SQL) and by reading them. Use read-only queries only if a task says so.
6. **Principles.** Deterministic code first, LLM only for judgment, no ML models or heavy dependencies (free-tier deploy). Do not change behaviour that the plan lists under "leave alone".
7. **Style.** Match the surrounding code. Run `ruff check` and `ruff format --check` on files you touched. Keep comments to the non-obvious "why".
8. **Report back** in this shape: files changed, tests added and their result (pass/fail counts), anything you could not do and why, any decision you made that the owner should know about, and any follow-up you noticed but did not do. Never claim a test passed without running it.
9. **Fail-safe direction.** When an input is unknown or ambiguous, the answer is the *more severe* zone (red), never the safer one. A silent omission is a defect.

---

## 1. Task format

Each task has: **Covers** (plan IDs), **Depends on**, **Owns** (files), **Context**, **Steps**, **Tests**, **Done when**, **Do not**, **Size** (S ≈ under 1 hour, M ≈ 1–3 hours, L ≈ more).

---

## 2. Orchestration

### 2.1 Stages

| Stage | Theme | Can start | Needs from other streams |
|---|---|---|---|
| 0 | Baseline | now | nothing |
| 1 | Fail-open fixes and hardening (Part A) | after 0.1 | nothing |
| 2 | Consume playbook fields already in the schema (Part B) | after the Stage 1 tasks named in each | nothing (the fields exist in `ResolvedRule`) |
| 3 | Prompt economy | after 3.0 measurement | nothing |
| 4 | Run table, provenance, approvals (data model) | after 1.12 (4.1), then as listed | migration ordering (see §2.4) |
| 5 | Document Processing integration | **blocked** | Document Processing migrations and ingest landed |
| 6 | Playbook integration: test harness, dependencies | 6.1–6.2 now; 6.3 **blocked** | machine-readable `rule_dependency` |
| 7 | Docs and final verification | after the rest | — |

### 2.2 Waves (what can run in parallel)

Tasks in the same wave touch disjoint files and can run at the same time. A wave starts when everything it depends on is done.

| Wave | Tasks (run together) | Why they are safe together |
|---|---|---|
| W0 | 0.1 | alone |
| W1 | 1.0, 1.3, 1.4, 1.8, 1.9, 1.13 | 1.0 `models.py`; 1.3 and 1.4 new modules only; 1.8 gateway/registry; 1.9 Layer 1 + new regex module; 1.13 redline lookup. All disjoint |
| W2 | 1.1, 1.2, 1.5, 1.10 | evaluator; scoring; Layer 2 (needs 1.3, 1.4); Layer 1 (needs 1.4, 1.9) |
| W3 | 1.6, 1.11, 2.2 | Layer 2 (after 1.5); Layer 1 + matcher + `service.py` (after 1.10); evaluator + `models.py` (after 1.1) |
| W4 | 1.7, 1.12, 2.5 | Layer 2 (needs 1.5, 1.6, 1.8); `service.py` + analysis routes (needs 1.11); Layer 1 (needs 1.11) |
| W5 | 2.1, 2.3, 1.14, 3.0, 6.1 | routing + pipeline (needs 1.13, 1.12); evaluator + Layer 2 (needs 2.2, 1.7, 1.11); analysis route + repo (needs 1.12); scratchpad only; new harness module (needs 1.1, 1.10) |
| W6 | 2.4, 2.6, 6.2, 4.1 | Layer 2 + prompts + LLM schema (needs 1.7, 2.2); routing (needs 2.1); test helpers (needs 1.7); migration + db models (needs 1.12) |
| W7 | 2.7 | `models.py`, Layer 2, `service.py`, `schemas/analysis.py` (needs 2.4). Alone, because it touches four shared files |
| W8 | 3.1, 4.2 | Layer 2 (needs 3.0, 2.7); repo + `schemas/analysis.py` (needs 4.1, 2.7) |
| W9 | 3.2, 4.3 | Layer 2 + prompts (needs 3.1); `service.py` + scoring + `models.py` (needs 4.1, 4.2, 2.7) |
| W10 | 3.3, 4.4, 4.5 | Layer 2 + prompts (needs 3.2); pipeline + gate + persist (needs 4.3, 1.13, 2.1); migration + `views.sql` (needs 4.3) |
| W11 | 4.6, 4.7 | migration + exception model + operations + gate (needs 4.4, 4.5); redlines route + pipeline (needs 4.4). `gate.py` is edited only by 4.6 here; `review_pipeline.py` only by 4.7 |
| W12 | 6.4, 7.1 | `service.py` + config (needs 4.6); docs |
| W13 | 7.3 | final verification, alone |
| Blocked | 5.1–5.6, 6.3, 7.2 | start when their upstream dependency lands; each lists what it needs |

If an agent is free and the next wave is not ready, it should not start a task whose dependencies are unfinished, even if the files look free.

### 2.3 File conflict table (never run two of these at once)

| File | Tasks that edit it, in required order |
|---|---|
| `contract_analysis/models.py` | 1.0 → 2.2 → 2.7 → 4.3 (→ 5.x) |
| `contract_analysis/evaluator.py` | 1.1 → 2.2 → 2.3 |
| `contract_analysis/scoring.py` | 1.2 → 4.3 |
| `contract_analysis/layer1_structural.py` | 1.9 → 1.10 → 1.11 → 2.5 (→ 5.1, 5.3) |
| `contract_analysis/layer2_content.py` | 1.5 → 1.6 → 1.7 → 2.3 → 2.4 → 2.7 → 3.1 → 3.2 → 3.3 (→ 5.2, 5.5) |
| `contract_analysis/rule_matcher.py` | 1.11 → 5.1 |
| `contract_analysis/service.py` | 1.11 → 1.12 → 2.7 → 4.3 → 6.3/6.4 → 5.x |
| `core/llm/gateway.py`, `registry.py` | 1.8 |
| `core/llm/prompts/analysis_*.md`, `core/llm/schemas/analysis.py` | 2.4 → 3.2 → 3.3 |
| `workflows/review_pipeline.py` | 1.13 → 2.1 → 4.4 → 4.7 (→ 5.1, 5.4) |
| `api/routes/redlines.py` | 1.13 → 4.7 |
| `api/routes/analysis.py` | 1.12 → 1.14 |
| `db/repositories/analysis_repo.py` | 1.14 → 4.2 |
| `schemas/analysis.py` | 1.14 → 2.7 → 4.2 |
| `services/playbook/routing.py` | 2.1 → 2.6 |
| `schemas/playbook.py` | 2.1 |
| `db/models/analysis.py`, `db/models/redline.py`, `db/models/review_run.py` | 4.1 |
| `migrations/versions/*` (new files) | 4.1 → 4.5 → 4.6, one at a time |
| `workflows/gate.py` | 4.4 → 4.6 |
| `services/redline/persist.py` | 4.4 |
| `services/redline/operations.py` | 4.6 |
| `core/config.py` | 6.4 |

**Test files follow the order of the source file they test** (for example `test_layer2_content.py` follows the `layer2_content.py` chain; `test_analysis_service.py` follows 1.11 → 1.12 → 1.14 → 4.3; `test_contract_analysis_evaluator.py` follows 1.1 → 2.2 → 2.3). A task that adds a *new* test file owns it alone.

### 2.4 Migration ownership and numbering

- Current head in the working tree is `013`. Other streams (Playbook, Document Processing) will add migrations too, and their plans give stale head numbers. **Before writing any migration run `alembic heads` and use the actual current head as `down_revision`.** Use the next free number at that moment.
- Intended order across streams: Playbook → Document Processing A → B → S2 (4.1, then 4.5, then 4.6) → Document Processing C. If a Document Processing migration lands first, rebase our `down_revision` onto it.
- **Document Processing migration A owns** the `flag.clause_id` and `redline.clause_id` foreign keys. S2 migrations must not add them.
- Every migration has a working `downgrade()`. No migration is applied to a database by an agent.

### 2.5 Cross-stream items this plan does not implement (tracked so nothing is lost)

| ID | Item | Owner stream | S2 effect |
|---|---|---|---|
| X1 | Add the six missing clause families (`breach_notification`, `data_transfers`, `non_solicitation`, `publicity`, `security`, `subprocessors`) and heading-synonym/token-containment typing | Playbook (`clause_family` migration) + Document Processing (`clause_typing.py`). Part of P1-A | Until it lands, task 2.5 prevents the false red "missing" flags |
| X2 | `exhibit`/`schedule` families; bound `signature_block` | Document Processing | S2 would otherwise skip exhibits (C10) |
| X3 | Structured ingest warnings; `type_source`; `secondary_families`; `contract_field` registry aligned to playbook parameter keys; `verified` confidence; `clause_key` carry-over; `party_role_source` | Document Processing | Unblocks Stage 5 |
| X4 | `rule_position.parameter_values`; machine-readable `rule_dependency`; unified `context_overrides` shape; publish lint; test-case outcome additions | Playbook | Unblocks 2.3 refinements and 6.3 |

---

# Stage 0 — Baseline

## 0.1 Baseline: test command, suite status, safety snapshot
- **Covers:** working agreement items 4–5.
- **Depends on:** nothing. **Owns:** no repo files (writes only to the session scratchpad).
- **Context:** The working tree has many uncommitted changes and no commits are allowed during this project, so we need a record of "how things were before we started" and a known way to run tests.
- **Steps:**
  1. Find how tests are run (`pyproject.toml`, CI workflow, `uv`/`pip`). Record the exact command and the Python environment that works.
  2. Run each suite relevant to Contract Analysis separately with a 120 s timeout: `test_layer1_structural.py`, `test_rule_matcher.py`, `test_layer2_content.py`, `test_contract_analysis_evaluator.py`, `test_scoring.py`, `test_gate.py`, `test_analysis_service.py`, `test_playbook_routing.py`, `test_ladder.py`, `test_operations.py`, `test_persist.py`, `test_llm_gateway.py`, `test_llm_batch.py`, `test_playbook_testing.py`. For each, record pass/fail counts, duration, and whether it hangs or needs a database.
  3. Copy `backend/app`, `backend/migrations`, `backend/db`, `backend/tests` to a timestamped folder in the scratchpad (outside the repo) as a read-only reference snapshot. Record `git status --short | wc -l` and `git diff --stat | tail -1`.
  4. Run `alembic heads` offline if possible (no DB connection), and record the head revision.
- **Done when:** a baseline file in the scratchpad lists the test command, the per-suite status table, the snapshot path, and the alembic head. Pre-existing failures are listed so later tasks are not blamed for them.
- **Do not:** commit, stash, or modify any repo file.
- **Size:** S.

---

# Stage 1 — Fail-open fixes and hardening (Part A, no upstream dependency)

## 1.0 Zone vocabulary
- **Covers:** P1-C (foundation).
- **Depends on:** 0.1. **Owns:** `contract_analysis/models.py`, `tests/unit/test_zone_vocabulary.py` (new).
- **Context:** Evaluator, scoring and the gate each treat zones as free strings. An unknown value such as `"amber"` ranks 0 in `scoring._ZONE_ORDER`, so `max_zone` is None and the gate returns `auto_applied`.
- **Steps:**
  1. In `models.py` add `VALID_ZONES = ("green","yellow","red")`, a rank map, and `normalize_zone(value, *, default="red") -> str | None`: `None`→`None`; a valid value (case-insensitive, trimmed) → lowercase; anything else → `"red"` (fail-closed). Also `worse_zone(a, b)`.
  2. Add a docstring that the code, not the model, owns zones.
- **Tests:** table-driven: valid, mixed case, whitespace, `"amber"`, `"none"`, `""`, `None`, `worse_zone` ordering.
- **Done when:** helper exists with tests passing; nothing else changed. 1.1 and 1.2 import from here.
- **Do not:** change `AnalysisFlag` fields yet.
- **Size:** S.

## 1.1 Evaluator hardening
- **Covers:** P1-C (evaluator source), P2-C, P2-D, P2-F, P2-G, plan note on `context_overrides.preferred_value`.
- **Depends on:** 1.0. **Owns:** `contract_analysis/evaluator.py`, `tests/unit/test_contract_analysis_evaluator.py`.
- **Context:** The audit reproduced these in `evaluator.py`: a fallback rung with zone `"amber"` is returned as-is (~line 425) and `default_zone="none"` likewise; `matched_red_lines[0]` (~line 360) hides a later `block` red line from the gate; a string/dict limit compared with a number raises `TypeError` and aborts the whole analysis; `set_membership`/`exact` comparisons are case-sensitive; when every extracted parameter is green and no position is labelled, step 5 turns a compliant clause into a `default_zone` deviation (~lines 384–400); `_effective_limits` (~206–240) ignores `context_overrides.preferred_value` and `exact` uses the base `preferred_value` (~310).
- **Steps:**
  1. Pass every zone the evaluator emits (rung zone, `default_zone`) through `normalize_zone`.
  2. Red-line selection: among matched red lines prefer `action == "block"`, then the first remaining. Keep behaviour for a single match.
  3. Wrap parameter comparisons so a type mismatch returns `red` (fail-safe) and records a reason; never raise.
  4. Normalise strings (strip, casefold) for `exact` and `set_membership`.
  5. If every extracted parameter is green, no red line fired, and no position matched, return no finding (zone `None`) instead of a `default_zone` deviation. If at least one parameter is yellow or red, keep current behaviour.
  6. Apply `preferred_value` from `context_overrides` in `_effective_limits` and use the effective value in `exact`.
  7. Keep all existing ladder semantics: red line beats position, inclusive boundaries, `None` value → red, missing `default_zone` → red, worse-of reconciliation.
- **Tests:** one failing-before test per item above, plus the existing suite unchanged and green.
- **Done when:** the new tests fail on the old code and pass now; `test_contract_analysis_evaluator.py` fully passes; no `TypeError` can escape `evaluate_finding` for any combination of string/number/dict/None limits.
- **Do not:** change step order of the ladder; touch Layer 2 parsing (1.5).
- **Size:** M.

## 1.2 Scoring hardening
- **Covers:** P1-C (scoring), P2-E, scoring items in §4 of Part A.
- **Depends on:** 1.0. **Owns:** `contract_analysis/scoring.py`, `tests/unit/test_scoring.py`.
- **Context:** `max_zone_for_flags` ignores unknown zones; `_severity_base` maps an unknown severity ("critical") to low and leaves `max_clause_severity` None; a rule with `risk_weight` 0 gives a red flag zero points; three regex matches of one phrase score three times; with ~60 rules one red flag scores ≈0.017.
- **Steps:**
  1. Unknown non-None zone → treated as `red` in `max_zone_for_flags`. Unknown severity → treated as `high`.
  2. Clamp `risk_weight` to [1, 10] at read time (`ResolvedRule.risk_weight` is an unbounded float).
  3. De-duplicate flags before scoring by `(clause_id, rule_key, red_line_id)`, keeping the highest severity; flags with no `rule_key` (ungoverned) dedupe by `(clause_id, flag_type)`.
  4. Add `red_count`, `yellow_count` and points-per-zone to the returned `ContractScore` (additive fields; keep existing fields and `WEIGHTS_VERSION = "v2"` formula unchanged so stored scores stay comparable).
- **Tests:** unknown zone → red; unknown severity → high; weight 0 and 11; duplicate matches; formula and 1.0 cap unchanged on the existing cases.
- **Done when:** existing formula tests still pass, new tests pass, `max_zone` never None when any flag has a non-None zone.
- **Do not:** change the normalisation denominator (a discussion item for the owner, not this task).
- **Size:** M.

## 1.3 Parameter value parser (new module)
- **Covers:** P1-B.
- **Depends on:** 0.1. **Owns:** new `contract_analysis/parameter_values.py`, new `tests/unit/test_parameter_values.py`. (No existing file.)
- **Context:** `layer2_content._parse_parameter_value` (~lines 348–375) takes the first number and drops the unit. "18 months" → 18, "2 years" → 2, "$2M" → 2, "1.5 million" → 1.5, "Net-30" → -30, "10-15 days" → 10. For a `duration_days` parameter with `lower_is_better` green limit 30, these come out green: a fail-open defect.
- **Steps:**
  1. Implement `parse_parameter_value(raw, value_type, unit=None) -> ParsedValue | None` where `ParsedValue` carries `value` (float or str/bool), `normalized_unit`, `candidates` and `ambiguous: bool`.
  2. `duration_days`: number + unit (day, week, month, year; singular/plural; "business days" kept distinct and returned ambiguous unless the parameter unit says business days). Convert to days (month = 30, year = 365; document the constants). "Net 30", "thirty (30) days" handled; spelled-out numbers up to one hundred.
  3. `currency_usd`: handle `$`, `USD`, thousands separators, `k`, `M`, `million`, `billion`, "1.5 million". A non-USD currency symbol → ambiguous (None).
  4. `percent`: `%` and "percent". `number`: plain numbers with separators. `boolean`, `enum`: pass through trimmed (case-insensitive match against allowed values done by the caller).
  5. Sign only when it is at a token start or after whitespace or an opening parenthesis; a hyphen between a word and digits ("Net-30") is not a sign.
  6. Ranges ("10-15 days", "10 to 15 days"): return both ends and set `candidates`; callers need a `worst_case(direction)` helper (max for `lower_is_better`, min for `higher_is_better`).
  7. A unit that is present but not convertible (for example "calendar quarters") → return `None` (the evaluator already treats `None` as red).
  8. `value_appears_in(text, parsed)` helper: true if the number occurs in a source string (quote or clause) after normalising separators, used by 1.5 to reject a number the model invented.
- **Tests:** a table of at least 40 inputs including every example above, ranges, spelled-out numbers, unit mismatch, empty, and unicode dashes.
- **Done when:** pure functions, no I/O, no new dependency; all table cases pass.
- **Do not:** wire it into `layer2_content.py` (1.5 does that).
- **Size:** M.

## 1.4 Matching text view (new module)
- **Covers:** C5, P2-B, P2-I (foundation).
- **Depends on:** 0.1. **Owns:** new `contract_analysis/match_text.py`, new `tests/unit/test_match_text.py`.
- **Context:** Clause text will contain markdown table pipes and separator rows (Document Processing keeps tables as markdown), curly quotes, double spaces and line breaks. Phrase red lines and model quotes fail to match on these, and a "No." in a table header can suppress a match.
- **Steps:**
  1. `matching_view(text) -> str` returning a string of **identical length** with: curly quotes/apostrophes folded to straight, `|` and markdown table separator rows (`---`, `:---:`) replaced by spaces, non-breaking and other unicode spaces replaced by a space, soft hyphen and zero-width characters replaced by a space (never removed, so offsets stay valid).
  2. `phrase_pattern(phrase) -> re.Pattern`: tokens joined by `\s+`, escaped, case-insensitive, with `\b` edges only where the edge character is a word character.
  3. `find_quote(clause_text, quote) -> (start, end) | None`: try exact, then matching view, then whitespace-insensitive match mapped back to original offsets, then a bounded fuzzy fallback (`difflib`, ratio ≥ 0.92, only on a window of the clause) that returns offsets and a `fuzzy=True` marker.
  4. Document that offsets always refer to the original text.
- **Tests:** length invariance property test, curly quotes, double spaces, newline inside a phrase, table header with "No.", quote that omits pipes, quote that differs by one character, quote absent.
- **Done when:** all tests pass; the function never changes string length.
- **Do not:** edit Layer 1 or Layer 2 (1.10 and 1.5 consume it).
- **Size:** M.

## 1.5 Layer 2: use the parser, verify quotes
- **Covers:** P1-B (wiring), P2-I.
- **Depends on:** 1.3, 1.4. **Owns:** `contract_analysis/layer2_content.py`, `tests/unit/test_layer2_content.py`.
- **Context:** `_parse_parameter_value` (~348–375) and `_locate_quote` (~515–525); a red line the model marks `triggered:true` with no verifiable quote still produces a red zone (~402–407).
- **Steps:**
  1. Replace `_parse_parameter_value` with `parameter_values.parse_parameter_value`. Use the rule parameter's `value_type`/`unit`. A `None` result stays `None`.
  2. For numeric parameters require `value_appears_in` against the model's quote or the clause text; otherwise treat the value as `None` (fail-safe red) and record the reason in the flag `detail`.
  3. Use `match_text.find_quote` for quote location; keep offsets `None` when not found but set `detail["quote_verified"]=False`. A semantic red line with no verifiable quote still triggers (fail-safe) but is marked `needs_review=True` in `detail`.
  4. Log (structured) the quote-miss rate per run.
- **Tests:** "18 months" vs a days parameter becomes 540 days; "$2M"; "Net-30"; invented number not in the quote; curly-quote quote; red line without a quote; existing 24 tests still pass.
- **Done when:** none of the audit examples produces a wrong green; existing tests green.
- **Do not:** change prompts or schemas (2.4); do not alter batching.
- **Size:** M.

## 1.6 Layer 2: input hygiene and free-flag zones
- **Covers:** P1-C (free-standing flags), C3 (partial).
- **Depends on:** 1.5. **Owns:** `contract_analysis/layer2_content.py`, `tests/unit/test_layer2_content.py`.
- **Context:** Free-standing flags (`high_risk`, `vague`, `inconsistent`) are created with `zone=None` (~553–566), so the gate ignores them; a contract whose only finding is a high-severity ungoverned flag is auto-applied. Clauses typed `preamble` or `signature_block` (Document Processing will emit them) must not be sent as "ungoverned" clauses.
- **Steps:**
  1. Free-standing flags get a zone from severity: high → red, medium → yellow, low → green (green flags are persisted but never raise the gate). Put the mapping in one function.
  2. Exclude clauses whose `clause_type` is `preamble` or `signature_block` from LLM units and from the inconsistency-candidate scan. If neither type exists yet in the data, this is a no-op.
  3. Validate model-supplied severity against `{low, medium, high}`; unknown → `high`.
- **Tests:** free flag high/medium/low zones; preamble/signature_block not in the prompt; unknown severity.
- **Done when:** every flag emitted by Layer 2 has a non-None zone.
- **Do not:** change the gate (it already reads `zone`).
- **Size:** S.

## 1.7 Layer 2: completeness and failure handling
- **Covers:** P1-D (completeness, per-batch failure), P2-H (call site).
- **Depends on:** 1.5, 1.6, 1.8. **Owns:** `contract_analysis/layer2_content.py`, `tests/unit/test_layer2_content.py`.
- **Context:** `_to_flags` (~545–580) never checks that every submitted clause and offered rule came back; an omitted item reads as compliant. One failed or refused batch raises and discards the other batches' results (`gateway.py` per-item errors after 1.8). The Message Batches API is used when the prompt exceeds 60k characters, which can take up to 24 hours.
- **Steps:**
  1. After parsing, compute missing clause ids and missing `(clause, rule_key)` pairs. Re-ask only those once via `call_structured`. If still missing, emit a yellow `needs_review` flag (`flag_type="not_assessed"`, zone yellow, detail lists clause and rule) instead of dropping it.
  2. Replace the `call_batch` path in the synchronous analysis with `call_structured` calls for each split, run with a small bounded thread pool (settings-driven, default 3). Keep `call_batch` available for offline jobs.
  3. A failed split is retried once; if it still fails, mark every clause in that split `not_assessed` (yellow `needs_review`) and continue. Raise only if all splits fail.
  4. Use temperature settings from 1.8; do not add any new retry loop inside the gateway.
- **Tests:** model omits a clause; omits a rule; one split fails then succeeds on retry; one split fails permanently (others kept, `not_assessed` flags emitted); all fail (raises).
- **Done when:** no input leads to a silent drop; the analysis never raises because a single split failed.
- **Do not:** edit `gateway.py` (1.8 owns it).
- **Size:** L.

## 1.8 LLM gateway: determinism, per-item errors, polling limits
- **Covers:** P2-H, P1-D (gateway).
- **Depends on:** 0.1. **Owns:** `core/llm/gateway.py`, `core/llm/registry.py`, `tests/unit/test_llm_gateway.py`, `tests/unit/test_llm_batch.py`.
- **Context:** No `temperature` is passed for structured calls, so zones can flip between reruns. `call_batch` raises on any non-succeeded item (~359–377), polling has no deadline and no `expired` handling, and the temporary dev bypass (~lines 20–27) must stay untouched.
- **Steps:**
  1. Pass `temperature=0` for the `clause_analysis` task (and other extraction tasks that are classification-like); make it a per-task registry setting so creative tasks (drafting, redline text) keep their current behaviour.
  2. `call_batch` returns per-item results (success or error) instead of raising for the whole batch; keep a thin wrapper with the old raising behaviour for existing callers.
  3. Add a polling deadline (setting, default 30 minutes) and handle `expired`/`canceled` item states as errors.
  4. Leave `LLMError` behaviour for refusals and `None` parsed output unchanged in `call_structured`/`call_text`.
- **Tests:** temperature present for `clause_analysis` and absent for drafting; mixed batch results; deadline reached; expired item.
- **Done when:** existing gateway/batch tests pass; new tests pass; the dev bypass code path is unchanged.
- **Do not:** remove the dev bypass (owner decision).
- **Size:** M.

## 1.9 Layer 1: regex safety
- **Covers:** P1-H.
- **Depends on:** 0.1. **Owns:** `contract_analysis/layer1_structural.py`, new `contract_analysis/regex_safety.py`, new `tests/unit/test_regex_safety.py`, `tests/unit/test_layer1_structural.py`.
- **Context:** User-supplied regex has no timeout; `(a+)+$` against 28 `a` plus `!` took 19 s (`layer1_structural.py` ~129–136). `_compile_regex_flags` silently ignores unknown flag letters and allows verbose mode.
- **Steps:**
  1. `regex_safety.validate_pattern(pattern, flags) -> list[str]` returns reasons it is unsafe: length over 200, nested quantifier (a quantified group containing a quantifier), alternation inside a quantified group with overlap risk, backreferences, unknown or `x` flags.
  2. Layer 1 compiles a pattern only if valid; an invalid pattern is skipped and recorded as a structured warning on the result (not silently), and counts as `needs_review`.
  3. Scan at most the first 20,000 characters of a clause for regex conditions.
  4. Export `validate_pattern` so the playbook save path can call it later (do not edit playbook files here).
- **Tests:** `(a+)+$`, `(a|aa)+$`, long pattern, backreference, valid typical patterns still compile, unknown flag letter.
- **Done when:** the known catastrophic pattern is rejected in milliseconds; every existing Layer 1 test passes.
- **Do not:** touch negation or phrase logic (1.10).
- **Size:** M.

## 1.10 Layer 1: negation guard and phrase matching
- **Covers:** P2-A, P2-B, C5 (Layer 1 side).
- **Depends on:** 1.4, 1.9. **Owns:** `contract_analysis/layer1_structural.py`, `tests/unit/test_layer1_structural.py`.
- **Context:** The audit confirmed these false negatives: "Not later than 30 days after notice, Vendor shall accept unlimited liability" (suppressed), "no less than $1M … unlimited liability" (suppressed), "Without limitation, Vendor accepts unlimited liability" (suppressed), heading "No Waiver\n\nVendor accepts unlimited liability" (suppressed), a `;` or newline not ending the scope. Phrase matching uses `re.escape(phrase)`, so double spaces, line breaks and curly quotes (`provided “as is”`) miss. The sentence boundary `[.!?]` treats "6.1", "2." and "$1.5M" as sentence ends.
- **Steps:**
  1. Phrase conditions use `match_text.phrase_pattern` against the matching view; offsets map back to the original text (length-invariant, so identical).
  2. Before the negation search, blank out benign idioms in the window: `not later than`, `no later than`, `no less than`, `not less than`, `no more than`, `not more than`, `not earlier than`, `without limitation`, `without prejudice`, `including without limitation`.
  3. Sentence boundary: `.`/`!`/`?` only when followed by whitespace and not part of a number or section reference (digit before and digit after, or a short numbered-list prefix like `2.`), plus `;` and newline.
  4. Window 40 characters and stop at a comma; extend the negation word list with `cannot`, `n't`, `none`, `nor`, `neither`, `exclude`, `excluding`; "without limitation" is not a negation.
  5. Strip a leading heading line (text up to the first blank line when it is short and has no sentence punctuation) from the negation scope so "No Waiver" does not suppress the next paragraph.
- **Tests:** every example above (both the suppressed-but-should-match and the must-still-be-suppressed negations, e.g. "shall not accept unlimited liability"), curly quotes, double spaces, newline inside phrase, number/section-reference boundary.
- **Done when:** all audit repros behave correctly, the original 45 Layer 1 / matcher tests pass.
- **Do not:** change rule/playbook/global scoping (1.11).
- **Size:** M.

## 1.11 Layer 1: family-aware matching, all scopes
- **Covers:** P1-F, C4 (primary families).
- **Depends on:** 1.10. **Owns:** `contract_analysis/layer1_structural.py`, `contract_analysis/rule_matcher.py`, `contract_analysis/service.py`, `tests/unit/test_layer1_structural.py`, `tests/unit/test_rule_matcher.py`, `tests/unit/test_analysis_service.py`.
- **Context:** `service.py:42` feeds Layer 1 `routing.rules_by_clause_type(resolved)` which keeps one rule per clause type. Simulated on the seed playbooks it drops three DPA phrase red lines and the required-clause check for SaaS MSA `indemnification`/`intellectual_property` and DPA `security`. `service.py:46` calls `run_layer1` without `playbook_red_lines`/`global_red_lines`, so playbook-scope and global red lines never run.
- **Steps:**
  1. Change `run_layer1` to take the full list of resolved rules (grouped by `clause_type` internally) instead of the collapsed dict.
  2. Missing check: for each family with at least one **required** rule and no clause of that family, emit one flag per family using the first required rule's id and key (as today: once per family).
  3. Red lines: for every clause, evaluate the red lines of **every** rule in its family; set `matched_rule_id` and `rule_key` to the rule that owns the red line.
  4. Fetch playbook-scope red lines for each distinct `source_playbook_id` among the resolved rules, and global red lines, from the playbook repository (read-only); pass them in; de-duplicate by red-line id.
  5. Update the callers and docstrings. Also replace the Layer 1 module docstring (~lines 28–30) that calls the `clause.text == [char_start:char_end]` offset assumption "unverified": it was verified sound (`document_processing/segmentation.py:188-192`). Keep `rules_by_clause_type` in `routing.py` (other callers exist; 1.13 handles the redline callers).
- **Tests:** a family with two rules (first optional, second required) → missing flagged; DPA red lines no longer dropped; a global red line fires; a playbook-scope red line fires; no duplicate flag when two rules share a red line.
- **Done when:** the three audit examples are covered by tests that fail on the old code; all existing Layer 1, matcher and analysis service tests pass.
- **Do not:** add `secondary_families` handling (5.1), or `type_source` logic (2.5).
- **Size:** L.

## 1.12 Analysis service: status guard and interim lock
- **Covers:** N1, C2, P1-G (interim).
- **Depends on:** 1.11. **Owns:** `contract_analysis/service.py`, `api/routes/analysis.py` (error mapping only), `tests/unit/test_analysis_service.py`.
- **Context:** `analyze()` runs on `processing`/`failed` contracts with zero clauses (false reds) and then sets `analyzed` (`service.py` ~25–34, ~103); it also downgrades `redlined`/`executed`. Two concurrent calls both delete then insert, leaving duplicate flags and two `risk_score` rows. (The run table in Stage 4 replaces the interim lock.)
- **Steps:**
  1. **Status facts (verified):** `ck_contract_status` allows only `processing`, `analyzed`, `redlined`, `executed`, and today's synchronous ingest leaves every new contract in `processing` until analysis. So `processing` **must stay allowed**. Do not reject it, or no contract could be analysed. Reject with a typed error (HTTP 409, code `contract_not_ready`) only when the status is `failed` (the value does not exist yet; handle it by name so the check works when Document Processing adds it) or when the contract has no level-1 clauses.
  2. Never move status backwards. Order: `processing` < `ready` < `analyzed` < `redlined` < `executed`. Set `analyzed` only when the current status is earlier in that order.
  3. Also fix the stale comments in this file (the "Layer 1 still keys by the old shape" note, ~lines 36–41) once 1.11 has changed it.
  4. Take `pg_advisory_xact_lock(hashtextextended(contract_id::text, 0))` at the start of `analyze()` (before the LLM call) so concurrent runs serialise. Document that it is replaced by 4.3.
- **Tests:** status matrix (`processing` with clauses allowed, `processing` with zero clauses → 409, `failed` → 409, `redlined` not regressed); lock statement issued (assert on the executed SQL with the existing fake session pattern).
- **Done when:** the guard works in tests; existing service tests pass.
- **Do not:** add columns or migrations.
- **Size:** M.

## 1.13 Redlines: look up the rule by `flag.rule_key`
- **Covers:** P1-E.
- **Depends on:** 0.1. **Owns:** `workflows/review_pipeline.py`, `api/routes/redlines.py`, `tests/unit/test_operations.py`, new `tests/unit/test_review_pipeline_rule_lookup.py`.
- **Context:** `review_pipeline.py:57,75` and `redlines.py:64,74` use `rules.get(clause.clause_type)`, which keeps the first rule per type (sorted by `rule_key`). A flag under `limitation_of_liability.consequential_damages_exclusion` therefore gets a redline built from `limitation_of_liability.cap_amount`, and `persist.py:131-135` writes the decision event with the wrong `rule_key`/`rule_id`/`position_id`, which corrupts the negotiation-memory data. `stance.queue_clauses` also emits one flag per clause, chosen by severity only.
- **Steps:**
  1. Build `rules_by_key = {r.rule_key: r for r in resolved.rules}` and resolve the rule from `flag.rule_key`. Fall back to the clause-type shim only when `flag.rule_key` is None (ungoverned flags).
  2. Make `stance.queue_clauses`' output keyed by `(clause_id, rule_key)` so each flagged rule on a clause gets its own redline; keep the existing cap/ordering logic. If this requires editing `services/redline/stance.py`, report it instead (not owned here) and implement the lookup change only.
  3. Ensure the decision event and the NMS pattern use the flag's rule family, not the clause's.
- **Tests:** two flags on one clause for two rules get redlines from the right rules; a flag with no `rule_key` falls back; decision-event `rule_key` matches the flag.
- **Done when:** the multi-rule example from the audit generates the right rule and event.
- **Do not:** reorder the pipeline (4.4).
- **Size:** M.

## 1.14 Analysis API: filters in SQL
- **Covers:** P2-K.
- **Depends on:** 1.12. **Owns:** `api/routes/analysis.py`, `db/repositories/analysis_repo.py`, `schemas/analysis.py` (query param types only), `tests/unit/test_analysis_service.py` or a new `tests/unit/test_analysis_route.py`.
- **Context:** `GET /analysis/{id}/flags` loads the full analysis and re-filters in Python; it supports only `flag_type`/`severity`; no `zone`/`rule_key`. `analysis_repo.get_flags_for_contract` already filters in SQL and is unused here.
- **Steps:** add `zone` (validated against the valid set) and `rule_key` params; push all filters to the repository query; skip the risk-score fetch for the flags endpoint; keep response shape unchanged.
- **Tests:** each filter, combined filters, invalid zone → 422.
- **Done when:** filters execute in SQL (assert on the compiled statement) and responses are unchanged for the old params.
- **Do not:** add an index (4.5).
- **Size:** S.

---

# Stage 2 — Consume playbook fields that already exist in `ResolvedRule`

## 2.1 Fail-closed context handling
- **Covers:** C9, N6.
- **Depends on:** 1.13, 1.12. **Owns:** `services/playbook/routing.py`, `schemas/playbook.py` (add a field to `ResolveResponse`), `workflows/review_pipeline.py`, `tests/unit/test_playbook_routing.py`.
- **Context:** `routing.matches()` returns False when a context key is absent (~line 78), so a rule with `applies_when` silently disappears when the contract's context is `{}`.
- **Steps:**
  1. Absent context key → keep the rule and record `{rule_key, missing_keys}` in a new `context_notices` list on `ResolveResponse`. A key that is present and does not match still drops the rule.
  2. Position `conditions` follow the same rule where they are evaluated (ladder) — report if that lives in a file not owned here.
  3. In the pipeline, surface `context_notices` as `needs_review` reasons on the analysis result (field added in 2.7; until then log and pass through in `PipelineResult`).
- **Tests:** present-matching, present-not-matching, absent key (kept + notice); existing routing tests still pass (adjust any that asserted the old drop and say so in the report).
- **Done when:** no rule is dropped because context is unknown.
- **Do not:** change precedence/merge behaviour (2.6).
- **Size:** M.

## 2.2 Evaluator: playbook rule flags
- **Covers:** N5 (evaluator parts).
- **Depends on:** 1.1. **Owns:** `contract_analysis/evaluator.py`, `contract_analysis/models.py` (flag fields only, after 1.0), `tests/unit/test_contract_analysis_evaluator.py`.
- **Context:** `ResolvedRule` carries `negotiable`, `needs_human_judgment`, `judgment_note` (`schemas/playbook.py` ~602–607); nothing in `contract_analysis` reads them. Position `conditions` are enforced only in redline ladder (`services/redline/ladder.py:72`).
- **Steps:**
  1. `negotiable is False`: a deviation (any non-compliant outcome) is red regardless of `default_zone`; the flag carries `non_negotiable=True`.
  2. `needs_human_judgment`: never return "no finding" silently; floor the zone at yellow, put `judgment_note` in the flag detail, set `needs_judgment=True`.
  3. Matched fallback rung whose `conditions` do not match the deal context (context passed in via `context_overrides`/a new `deal_context` argument) → treat as `max(rung zone, default_zone)` with reason "rung not permitted for <context>".
  4. Add `non_negotiable`, `needs_judgment`, `reason` to the flag model (additive).
- **Tests:** one per behaviour; a non-negotiable rule with a green fallback label still red when deviating; judgment rule with compliant text yields a yellow informational flag.
- **Done when:** behaviours covered by tests; existing evaluator tests pass.
- **Do not:** change gate logic (reading `non_negotiable` in the gate is a follow-up in 4.4).
- **Size:** M.

## 2.3 Parameter-type red lines
- **Covers:** N5 (red-line `parameter`).
- **Depends on:** 2.2, 1.7, 1.11. **Owns:** `contract_analysis/evaluator.py`, `contract_analysis/layer2_content.py`, relevant tests. (Not Layer 1.)
- **Context:** Red-line `condition_type = "parameter"` (`{"parameter_key": "...", "op": "is_absent" | comparison}`) is skipped by Layer 1 (`layer1_structural.py` ~54/138) and Layer 2 only evaluates `semantic` red lines. The playbook's authoring standard prefers `parameter` red lines, so most would never fire.
- **Steps:** after parameter values are extracted for a rule, evaluate that rule's `parameter` red lines in the evaluator: `is_absent`, `is_present`, `<`, `<=`, `>`, `>=`, `==`, `!=`, `in`, using the parsed (unit-normalised) value. A missing value with a comparison op is *not* a match; `is_absent` matches. Layer 1 passes only phrase/regex; the parameter evaluation happens once, in the evaluator, called from Layer 2.
- **Tests:** each operator; absent value; unit-converted value; a red line that fires produces `red_line_id` and zone red.
- **Done when:** a rule with only a `parameter` red line fires in an end-to-end fake-gateway test.
- **Do not:** add a new condition type.
- **Size:** M.

## 2.4 Layer 2: `addressed` and missing required issues
- **Covers:** N5 (missing vs deviation).
- **Depends on:** 1.7, 2.2. **Owns:** `contract_analysis/layer2_content.py`, `core/llm/schemas/analysis.py`, `core/llm/prompts/analysis_own_paper.md`, `core/llm/prompts/analysis_counterparty.md`, tests.
- **Context:** `ExtractedPositionOut.match_kind` is `preferred | acceptable_variant | fallback | none`. "Not addressed" is indistinguishable from "addressed but matches nothing", so a required issue absent from a present clause becomes a `default_zone` deviation, or nothing, instead of the `missing` finding the plan specifies.
- **Steps:** add `addressed: bool` to `RuleExtractionOut` (default true for backward compatibility with recorded outputs); update both prompts to define it; when `addressed` is false and the rule is `required`, emit a `missing` flag for that rule (red by default, honouring `negotiable`); when false and not required, no flag. Keep "model never assigns a zone".
- **Tests:** addressed false + required; addressed false + optional; old-style output without the field.
- **Done when:** schema change is backward compatible with existing recorded fixtures.
- **Do not:** restructure prompts beyond this field (3.2).
- **Size:** M.

## 2.5 Grade `missing` by evidence
- **Covers:** N4, P1-A (S2 side).
- **Depends on:** 1.11. **Owns:** `contract_analysis/layer1_structural.py`, `tests/unit/test_layer1_structural.py`.
- **Context:** Until Document Processing's new typing lands (X1), unclassified (`other`) clauses cause false red "missing" flags. Later, `type_source` and ingest warnings refine this (5.3).
- **Steps:** a family is flagged missing red only if the contract has no clause of that family **and** no clause typed `other` whose heading or text contains a token-containment match of the family's name or synonyms (reuse the family synonyms already in the code, read-only). If `other` clauses exist but no match, emit a **yellow** `unverified_missing` flag (`detail.reason = "no_classified_clause"`). Expose a hook parameter `unanchored_families: set[str]` (default empty) that 5.3 will fill.
- **Tests:** truly missing family → red; unclassified clause with matching heading → not flagged; other clauses present, no match → yellow.
- **Done when:** the six-family false-red scenario from the audit does not produce red.
- **Do not:** edit `clause_types.py` (Document Processing owns it and plans to delete it).
- **Size:** M.

## 2.6 Overlay stricter-or-equal guard
- **Covers:** N14.
- **Depends on:** 2.1. **Owns:** `services/playbook/routing.py`, `tests/unit/test_playbook_routing.py`.
- **Context:** Rules merge by `rule_key` with highest precedence winning, so an overlay (precedence 30) with a looser rule silently replaces a stricter baseline rule.
- **Steps:** when an overlay's rule replaces a lower-precedence rule with the same `rule_key`, compare strictness deterministically (red-line count, `negotiable`, parameter limits in the `better` direction, `default_zone` rank, `required`). If the overlay is looser on any axis, keep the stricter value on that axis and record a `merge_notice`. Pure function with unit tests; report that a publish-time check belongs to the Playbook stream.
- **Also:** fix the stale header comment in `routing.py` (~lines 203–210, "tasks 4.3–4.6 not landed").
- **Tests:** looser overlay limited; stricter overlay applied; equal.
- **Done when:** documented comparison function with tests.
- **Do not:** change the precedence convention.
- **Size:** M.

## 2.7 Per-rule assessments and `needs_review`
- **Covers:** N8 (in-memory part), N13 (shape).
- **Depends on:** 2.4. **Owns:** `contract_analysis/models.py`, `contract_analysis/layer2_content.py`, `contract_analysis/service.py`, `schemas/analysis.py`, tests.
- **Context:** Only the deciding parameter and one flag per finding persist; compliant rules leave no trace, which blocks dependency checks, rung analytics and decision-event data.
- **Steps:** introduce `RuleAssessment(rule_key, clause_id, addressed, matched_kind, rung, params, zone, needs_review, reasons)` produced for **every** rule offered; return the list on the internal analysis result and as an optional field on `AnalysisResult` (`assessments`, `needs_review`, `needs_review_reasons`, `assumptions`). Persistence is 4.3. Fill `needs_review_reasons` from 2.1 context notices, `not_assessed` flags (1.7) and unverifiable quotes (1.5).
- **Tests:** compliant rule produces an assessment and no flag; reasons aggregated.
- **Done when:** API response is backward compatible (new fields optional).
- **Do not:** persist anything.
- **Size:** M.

---

# Stage 3 — Prompt economy (measure first)

## 3.0 Measure prompt size and token cost
- **Covers:** N11 (measurement).
- **Depends on:** 0.1 (any time before 3.1). **Owns:** a script in the session scratchpad only.
- **Steps:** using the 12 synthetic contracts under `backend/seed/contracts/data/halcyon/` (read-only) and the seed playbooks (read the YAML, do not load into any database), build the Layer 2 prompt in memory for each contract with the full resolved rule set per agreement type, and report: characters per prompt, number of splits at `layer2_max_prompt_chars`, rules per clause, and the share of text that is rule blocks versus clause text. Estimate tokens as characters ÷ 4 and say it is an estimate.
- **Done when:** a table and a recommendation: proceed with 3.1/3.2 only if any contract exceeds the single-call budget or rule text exceeds clause text.
- **Do not:** call any LLM.
- **Size:** S.

## 3.1 Deterministic candidate-rule pre-filter
- **Covers:** N11.
- **Depends on:** 3.0, 2.7. **Owns:** new `contract_analysis/rule_prefilter.py`, `contract_analysis/layer2_content.py`, tests.
- **Steps:** for each clause and rule in its family, compute a cheap relevance signal (keywords from `detection_guidance`/`clause_issue.detection_hints`, parameter units or number patterns, position key phrases). Offer the model only rules with a signal, always offering rules that are `required` or have `semantic` red lines when the family matched, and fall back to offering all rules when no rule has a signal (never offer none). Record how many rules were skipped.
- **Tests:** skipped rules produce no flags and are listed as `not_offered` in assessments (not "compliant"); fallback to all.
- **Done when:** on the 3.0 corpus the number of rule blocks per prompt drops with no change in the recorded-output tests.
- **Do not:** use embeddings or any model.
- **Size:** M.

## 3.2 Define rules once per batch
- **Covers:** N11.
- **Depends on:** 3.1. **Owns:** `layer2_content.py`, both analysis prompts, `core/llm/schemas/analysis.py`, tests.
- **Steps:** render each distinct rule once in a "Rules" section and reference it from clauses by `rule_key`; keep the response schema identical. Gate semantic red-line text behind the pre-filter.
- **Done when:** prompt characters shrink on the corpus and every Layer 2 test passes with fake outputs unchanged.
- **Do not:** change the output contract.
- **Size:** M.

## 3.3 Output size and prompt-cache review (optional, measured)
- **Covers:** Part A priority 3 (output size, prompt cache).
- **Depends on:** 3.2. **Owns:** `layer2_content.py`, both analysis prompts, `core/llm/schemas/analysis.py`, tests.
- **Steps:** (1) Check, from the Anthropic caching documentation, whether the system prompt (~700 tokens) reaches the minimum cacheable length for the model in use; if not, report that `cache_prefix` is a no-op and place any cache marker only on a prefix that qualifies (the shared Rules section from 3.2). (2) Allow the model to omit non-matching rules for a clause; treat an omitted rule as "not matched" but only for rules the pre-filter offered and only when 1.7's completeness check records it as intentionally omitted, never as compliant. Skip this half if it makes 2.4's `addressed` semantics ambiguous, and say why.
- **Done when:** a short report states whether each change was made and the measured prompt/output size before and after on the 3.0 corpus.
- **Size:** S.

---

# Stage 4 — Run table, provenance and approvals (data model)

All migrations: follow §2.4. Models and migrations must agree. No application of migrations.

## 4.1 Migration 014a: `analysis_run` and new columns (nullable)
- **Covers:** P1-G, P2-J, P2-L, N12, plan §B4.
- **Depends on:** 1.12. **Owns:** new migration file, `db/models/analysis.py`, `db/models/redline.py`, `db/models/review_run.py`, new `tests/unit/test_analysis_run_migration.py`.
- **Steps:**
  1. Create `analysis_run(id, contract_id FK cascade, contract_version_id nullable, review_run_id nullable FK set null, playbook_version_ids jsonb, prompt_version, model, weights_version, status check(running/completed/failed), input_hash, is_current bool, started_at, completed_at)`; partial unique indexes: one `running` per contract; one `is_current` per contract.
  2. `flag` add nullable: `analysis_run_id` (FK cascade), `contract_version_id`, `clause_key`, `playbook_version_id`, `clause_type`, `approver_role_id`, `needs_review bool default false`, `non_negotiable`, `needs_judgment`, `dedup_key`.
  3. `risk_score` add nullable `analysis_run_id`, `red_count`, `yellow_count`.
  4. `redline` add nullable `analysis_run_id`.
  5. `review_run` add nullable `analysis_run_id`, `contract_version_id`.
  6. Backfill: one synthetic completed `analysis_run` per contract that has flags or a risk score; set `flag.analysis_run_id`/`risk_score.analysis_run_id`; backfill `flag.zone` from severity where NULL (high→red, medium→yellow, low→green); de-duplicate multiple `risk_score` rows per contract (keep latest); mark the synthetic run `is_current`.
  7. Do not add `clause_id` FKs (owned by Document Processing migration A).
  8. Fix the stale comments in `db/models/analysis.py` (~lines 35, 44–45, 84–89: "nothing populates them yet", "review_run table is created in a later task", `max_zone` "later").
  9. Add a downgrade; verify with `alembic upgrade head --sql`.
- **Tests:** migration module imports; upgrade/downgrade SQL generated offline contains each statement; ORM models match the columns (`test_models.py` pattern).
- **Done when:** offline SQL generates cleanly from the real head; no application to any database.
- **Do not:** make anything NOT NULL yet (4.5).
- **Size:** L.

## 4.2 Repository and schemas for runs
- **Covers:** P2-K (repo side), run support.
- **Depends on:** 4.1. **Owns:** `db/repositories/analysis_repo.py`, `schemas/analysis.py`, tests.
- **Steps:** add `create_run`, `complete_run`, `fail_run`, `get_current_run`, `list_runs`; make `get_flags_for_contract` default to the current run and accept `run_id`; `risk_score` getter by run; keep old function signatures working for existing callers until 4.3.
- **Done when:** repo tests pass using the existing fake-session pattern.
- **Size:** M.

## 4.3 `analyze()` becomes run-scoped
- **Covers:** P1-G, P2-O, N12, N8 (persistence), N13.
- **Depends on:** 4.1, 4.2, 2.7. **Owns:** `contract_analysis/service.py`, `contract_analysis/scoring.py` (persisting counts only), `contract_analysis/models.py`, tests.
- **Steps:**
  1. Create the run (`running`) under the advisory lock from 1.12; compute `input_hash = sha256(clause texts + resolved rule ids/versions + paper_origin + prompt_version + model + weights_version)`. If a completed run with the same hash exists for the contract, mark it current and return it without calling the LLM.
  2. Persist flags and the risk score against the run with provenance (`playbook_version_id`, `contract_version_id` if available, `clause_type`, `needs_review`, `non_negotiable`, `needs_judgment`, `matched_rule_id`). Store assessments in the run's `detail`/JSONB column added in 4.1 if present; if no column exists, report it and store only counts.
  3. Stop deleting prior flags; flip `is_current` to the new run on success; mark the run `failed` on error.
  4. Return `AnalysisResult` with `needs_review`, `assessments` (optional) and the run id.
- **Tests:** rerun with identical inputs reuses the run with zero LLM calls; changed rule version creates a new run; failure marks failed and keeps the previous current run; concurrent call blocked by the lock.
- **Done when:** history is preserved and no code path deletes flags on rerun.
- **Do not:** change the gate or redline code (4.4).
- **Size:** L.

## 4.4 Review pipeline order and links
- **Covers:** P2-J, N15 (inputs), C6.
- **Depends on:** 4.3, 1.13, 2.1. **Owns:** `workflows/review_pipeline.py`, `workflows/gate.py`, `services/redline/persist.py`, tests (`test_gate.py`, `test_persist.py`).
- **Steps:** create the `review_run` first (`running`) and pass its id into analysis and redline persistence; set `redline.analysis_run_id` and a real `flag_id`; finish the review run in the gate and store `analysis_run_id`/`contract_version_id`. In the gate, read `non_negotiable` (cannot be cleared by a yellow approver) and persist `approver_role_id`/`approver_source` onto the worst-zone flags instead of re-querying each rule (removes the per-flag rule lookup).
- **Tests:** gate unit tests with the fake session; ordering assertion for the pipeline.
- **Done when:** `flag.review_run_id` and `redline.review_run_id` are populated in tests.
- **Size:** L.

## 4.5 Migration 014b: constraints, indexes, views
- **Covers:** P2-L, P2-M.
- **Depends on:** 4.3. **Owns:** new migration file, `db/views.sql`, `tests/unit/test_analytics_views_sql.py`.
- **Steps:** `flag.analysis_run_id` NOT NULL; `flag.zone` NOT NULL with CHECK; unique `(analysis_run_id, clause_key, rule_key, red_line_id)` NULLS NOT DISTINCT (use COALESCE-based unique index if the PostgreSQL version in use predates NULLS NOT DISTINCT; check, do not assume); `risk_score.analysis_run_id` NOT NULL unique; FKs `flag.matched_rule_id` (SET NULL), `flag.playbook_version_id` (RESTRICT), `flag.review_run_id` (SET NULL), `redline.flag_id` (SET NULL); indexes `(analysis_run_id, zone)`, `(contract_id, zone)`, `rule_key`, `(playbook_version_id, rule_key)`, `position_id`, `red_line_id`. Rewrite `v_portfolio_risk` to drive from `contract` with LEFT JOINs to the current completed run, add `max_zone` and red/yellow counts from `flag.zone`, and align flag weights with scoring; add `v_rule_usage`. Keep existing column names and add new ones. If Document Processing migration C changes `contract_metadata` columns that other views read, leave those views to that migration and report it.
- **Done when:** offline SQL generates; the views SQL test is updated and passes; downgrade restores the previous view.
- **Size:** L.

## 4.6 Approval requests and `playbook_exception` fixes
- **Covers:** N15, C8.
- **Depends on:** 4.4, 4.5. **Owns:** new migration file (after 4.5), `db/models/` exception model, `services/redline/operations.py`, `workflows/gate.py` (only the request creation), tests.
- **Steps:** make `playbook_exception.approved_by`/`approved_at` nullable and add `flag_id` (FK), `requested_by`, `sla_due_at`, `required_info`; on a non-auto gate result create one request row per (rule_key, clause) for the worst-zone flags with `status='requested'`; when no approver resolves, create the row with `approver_role_id` NULL (relax the NOT NULL) and status `unassigned`. Remove the `"pending"` placeholder.
- **Tests:** yellow gate creates requests; none-configured creates `unassigned`; red with block routes to the top legal role.
- **Size:** M.

## 4.7 Redline idempotency
- **Covers:** P2-N.
- **Depends on:** 4.4. **Owns:** `api/routes/redlines.py`, `workflows/review_pipeline.py` (clearing only), tests.
- **Steps:** before regenerating redlines for a contract, delete or supersede redlines for the same `(analysis_run_id, flag_id)`; with run history, regenerate only for the current run. Never delete decision events.
- **Done when:** calling the endpoint twice yields one redline per flag.
- **Size:** S.

---

# Stage 5 — Document Processing integration (BLOCKED until its migrations and ingest land)

Each task starts by reading the current Document Processing code and tables, and stops (reporting what is missing) if the required column or service does not exist.

## 5.1 Secondary families, child sections, level-1 default
- **Covers:** N2, N3, C1, C4.
- **Needs:** `clause.level`, `parent_id`, `secondary_families` (X3), `clause_repo` default current-version level-1. Note: S2 writes `clause.issue_keys` today (`service.py:54-55`, from the playbook stream's task 1.3). That write stays until this task; remove it here, in coordination with Document Processing taking over that column for compound families. **Owns:** `rule_matcher.py`, `layer1_structural.py`, `service.py`, `review_pipeline.py`, `redlines.py`, tests.
- **Steps:** match rules for `clause_type ∪ secondary_families` (and child-section types) deduped by `rule_key`; the missing check counts secondary families as present; remove any code that writes `clause.issue_keys` (S2 stops mutating clause rows) and store issue matches on the flag detail; never pass level-2 clauses to Layer 1/2 as units (use for attribution and for splitting an oversized section only).
- **Done when:** a compound "Governing Law and Disputes" clause matches both families; no write to `clause` from S2.
- **Size:** L.

## 5.2 Field-first parameter evaluation
- **Covers:** N7.
- **Needs:** `contract_field` with evidence and `values_in_force`, registry keys aligned to playbook parameter keys and `rule_parameter.field_key` (X3, X4). **Owns:** new `contract_analysis/field_binding.py`, `layer2_content.py`, `service.py`, tests.
- **Steps:** bind a parameter to a field via `field_key` plus a unit-transform table; use the field only when its evidence offsets fall inside a clause of the rule's family; pass it as `parameter_values` with quote/offsets and omit that parameter from the prompt; low-confidence or missing field → ask the model; on a mismatch between field and model take the worse zone and mark `needs_review`; honour `source='user'` corrections; mark analysis stale when a field is edited.
- **Done when:** a rule whose parameters are all bound makes no LLM call for those parameters in a replay test.
- **Size:** L.

## 5.3 Ingest warnings and `type_source` into analysis
- **Covers:** N4, N13.
- **Needs:** structured `ingest_run.warnings` and `clause.type_source` (X3). **Owns:** `layer1_structural.py`, `service.py`, tests.
- **Steps:** feed unanchored families into 2.5's `unanchored_families` hook; `type_source='none'` clauses count as unclassified; map `low_anchor_rate`, `own_org_not_found` and dropped fields to `needs_review_reasons`; low-confidence extracted contract type adds a reason.
- **Size:** M.

## 5.4 Party role and assumptions
- **Covers:** C11.
- **Needs:** `contract_party.role`/`role_label`, `contract.party_role_source` (X3). **Owns:** `service.py`, `review_pipeline.py`, `redlines.py`, tests.
- **Steps:** derive `party_role` from the own party's `role_label` (supplier→vendor, customer/client→customer, mutual otherwise); remove the silent `"vendor"` and `""` defaults; return an `assumptions` list on the result when a value is guessed.
- **Size:** M.

## 5.5 `clause_key` and text hash on flags; cache key
- **Covers:** N12.
- **Needs:** `clause.clause_key`, `clause.text_sha256`. **Owns:** `service.py`, `layer2_content.py`, tests.
- **Steps:** copy `clause_key` onto flags; extend the `input_hash` (4.3) to use `text_sha256` per clause; support per-clause reuse when only some clauses changed (optional, only if simple).
- **Size:** M.

## 5.6 Reprocess interaction
- **Covers:** C6.
- **Needs:** Document Processing's `reprocess` endpoint. **Owns:** a function in `contract_analysis/service.py` (`discard_analysis(contract_id)`), tests.
- **Steps:** provide the function Document Processing calls for `force=true`: delete flags, redlines and risk scores for the contract (the run table makes this one cascade) and reset analysis state; refuse analysis while a reprocess is running.
- **Size:** S.

---

# Stage 6 — Playbook integration, test harness, dependencies

## 6.1 Deterministic rule test-case harness
- **Covers:** N10.
- **Depends on:** 1.1, 1.10; **first read** the existing playbook test runner `app/services/playbook/testing.py` (functions such as `_structural_red_line_match`, `_missing_result`, `_case_passes`; tests in `tests/unit/test_playbook_testing.py`; it keeps its own `_normalize_zone`, which should reuse `normalize_zone` from task 1.0 if you are allowed to touch it, else report) and extend or reuse it rather than duplicating. **Owns:** a new module under `services/playbook/` or `contract_analysis/` (decide after reading; prefer reuse), tests.
- **Steps:** run `rule_test_case` rows without any LLM: Layer 1 phrase/regex red lines including `is_trap` negation cases, missing cases, the evaluator driven by an oracle extraction (from `expected_*`), numeric cases through the parameter parser. Return per-category pass rates (trap, red line, fallback, compliant, missing).
- **Done when:** the seed trap cases run deterministically; categories reported separately.
- **Size:** M.

## 6.2 Replay harness for model-dependent cases
- **Covers:** N10.
- **Depends on:** 1.7. **Owns:** `tests/` helpers (recorded-output loader built on `tests/fake_llm.py`), fixtures under `tests/fixtures/s2_replay/`, tests.
- **Steps:** record-once, replay-many keyed by `(case id, prompt version)`; a flag in the helper to refresh a recording is **manual-only** and must not run in CI or in tests; assert zone, rung and red-line key.
- **Done when:** replay tests run offline and fail when the prompt version changes without a re-record.
- **Size:** M.

## 6.3 Dependency post-pass (BLOCKED on machine-readable `rule_dependency`, X4)
- **Covers:** N9.
- **Steps:** over `RuleAssessment`: `requires` (A conceded and B red/missing → yellow `dependency` flag naming both), `conflicts_with` (both conceded), `trade_against` (attach B's `give_get` to A's flag). Pure function, no LLM. Ignore dependencies whose `related_rule_key` is not in the resolved set.
- **Owns:** new `contract_analysis/dependencies.py`, `service.py`, tests.
- **Size:** M.

## 6.4 Exception reuse (opt-in)
- **Covers:** N16.
- **Depends on:** 4.6. **Owns:** new `contract_analysis/exceptions.py`, `service.py`, setting in `core/config.py`, tests.
- **Steps:** behind a setting (default off), if an approved, unexpired `playbook_exception` exists for the same counterparty and `rule_key` and the same rung/limits, annotate the yellow flag with the exception id and mark it `pre_approved`; never alter a red flag or a `block` red line; rejected or expired exceptions give no relief.
- **Size:** M.

---

# Stage 7 — Documents and final verification

## 7.1 Correct the status and planning docs
- **Covers:** Part A §0, status doc corrections.
- **Depends on:** most of Stage 1–4. **Owns:** `contract_analysis_status.md`, `development_docs/PRD.md` §8, `development_docs/Architecture.md` playbook build-status table.
- **Steps:** a corrections banner already sits at the top of `contract_analysis_status.md`; fold its points into the body and remove the banner. Correct the claim that the three-zone gate shipped in commit `db562d7` on 2026-08-26 (the code is uncommitted working-tree work), mark which items in the plan are done, and update the layer descriptions. Do not describe uncommitted work as merged.
- **Size:** S.

## 7.2 Hand-off note for upstream plan changes (BLOCKED on owner decision)
- **Covers:** §B5.
- **Steps:** produce a short list of the exact edits Part B §B5 proposes for `playbook_plan.md`, `playbook_implementation.md`, `document_processing_plan.md`, `document_processing_implementation.md`. **Do not edit those files**; the owner decides.
- **Size:** S.

## 7.3 Final verification
- **Depends on:** every non-blocked task. **Owns:** no files.
- **Steps:**
  1. Run the full backend unit suite (with the baseline's command) and compare with the 0.1 baseline; list any new failure and any previously failing suite that changed.
  2. `ruff check` and `ruff format --check` on every touched file (list them via `git status`).
  3. Offline migration SQL generation from base to head.
  4. CI guard tests (`test_ci_guards.py`): the `core/llm` import rule must still pass.
  5. Grep guards: no remaining `rules_by_clause_type` call in analysis/redline code paths; no `zone=None` constructors for emitted flags; no `[0]` on matched red lines in the evaluator.
  6. Read the diff of every touched file once for leftovers (debug prints, commented-out code, TODOs added).
  7. Read-only check that `settings.llm_file_queue_bypass` (`core/config.py`) defaults to off, and report it. Do not remove the bypass; that is the owner's decision.
  8. List every file changed since the 0.1 snapshot so the owner can review before committing.
- **Done when:** a written summary lists results and remaining risks. **No commit, push, stash or reset.**
- **Size:** M.

---

## 3. Dependency summary (quick reference)

```
0.1 ─┬─ 1.0 ─┬─ 1.1 ── 2.2 ── 2.3
     │       └─ 1.2
     ├─ 1.3 ─┐
     ├─ 1.4 ─┴─ 1.5 ── 1.6 ── 1.7 ── 2.4 ── 2.7 ── 3.1 ── 3.2
     │    └──── 1.10 ── 1.11 ── 1.12 ── 1.14
     ├─ 1.8 ───────────────┘(into 1.7)
     ├─ 1.9 ── 1.10
     ├─ 1.13 ── 2.1 ── 2.6
     └─ 3.0 ── 3.1
1.12 ── 4.1 ── 4.2 ── 4.3 ── 4.4 ── 4.6, 4.7        4.3 ── 4.5 ── 4.6      3.2 ── 3.3
1.11 ── 2.5
Blocked: 5.1–5.6 (Document Processing), 6.3 (dependency schema), 7.2 (owner decision)
```

## 4. How to orchestrate

1. Run W0, then launch the W1 tasks as parallel agents, each with its task text, §0 (working agreement), and the §2.3 conflict table.
2. After each wave, check each agent's report against its "Done when", run the task's own test file once yourself, and only then start the next wave.
3. If an agent reports it needed a file it does not own, resolve it in the conflict table before re-running; do not let two agents edit one file.
4. Keep a running list of "decisions the owner should know about" from the reports; surface it at 7.3.
5. Blocked tasks stay parked until the owner confirms the upstream stream has landed.

---

## 5. Traceability: plan item → task

Every item in `contract_analysis_plan.md` is either implemented by a task below, owned by another stream, or listed as deferred.

| Plan item | Task(s) |
|---|---|
| P1-A | 2.5 (S2 side); X1 (Playbook + Document Processing); 5.3 (later refinement) |
| P1-B | 1.3, 1.5 (and 5.2 for the field-first path) |
| P1-C | 1.0, 1.1, 1.2, 1.6 |
| P1-D | 1.7, 1.8 |
| P1-E | 1.13 (and 5.1 for compound clauses) |
| P1-F | 1.11 |
| P1-G | 1.12 (interim lock), 4.3 (run table) |
| P1-H | 1.9 |
| P2-A, P2-B | 1.10 (with 1.4) |
| P2-C, P2-D, P2-F, P2-G | 1.1 |
| P2-E | 1.2 |
| P2-H | 1.8 |
| P2-I | 1.4, 1.5 |
| P2-J | 4.4 |
| P2-K | 1.14 (repo side in 4.2) |
| P2-L | 4.1, 4.5 (clause FKs: Document Processing migration A) |
| P2-M | 4.5 |
| P2-N | 4.7 |
| P2-O | 4.3 (and 5.5 for `text_sha256`) |
| P3: score discrimination, `risk_weight` clamp | 1.2 |
| P3: output size, prompt cache | 3.3 |
| P3: `context_overrides.preferred_value` | 1.1 |
| P3: limit-order validation | X4 (Playbook publish lint) |
| P3: stale comments, dev bypass | 1.11, 1.12, 2.6, 4.1 (comments); 7.3 (bypass check, report only); 7.1 (docs) |
| N1 | 1.12 |
| N2 | 5.1 |
| N3 | 1.13, 5.1 |
| N4 | 2.5, 5.3 |
| N5 | 2.2, 2.3, 2.4 |
| N6 | 2.1 |
| N7 | 1.3, 5.2 |
| N8 | 2.7, 4.3 |
| N9 | 6.3 |
| N10 | 6.1, 6.2 |
| N11 | 3.0, 3.1, 3.2, 3.3 |
| N12 | 4.3, 5.5 |
| N13 | 2.7, 5.3 |
| N14 | 2.6 |
| N15 | 4.4, 4.6 |
| N16 | 6.4 |
| C1 | 5.1 |
| C2 | 1.12 |
| C3 | 1.6 |
| C4 | 1.11, 1.13, 5.1 |
| C5 | 1.4, 1.10 |
| C6 | 4.4, 5.6 |
| C7 | §2.4 |
| C8 | 4.6 |
| C9 | 2.1 |
| C10 | X2 |
| C11 | 5.4 |
| §B5 upstream adjustments | X1–X4, 7.2 |

**Deferred, deliberately not in this plan:** deterministic defined-term candidates; informational flag for unsigned or missing signatures; a cheaper model tier for extraction-only clauses.

**Task numbering note:** there is no task 1.15. It was folded into 1.11, 1.12, 2.6, 4.1 and 7.3 to avoid two tasks editing the same files.
