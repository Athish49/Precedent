"""Tests for the N6 insertion gate (task 9.6; plan §R5).

Three kinds of test here:

1. Direct unit tests of ``evaluate_insertion_gate``'s five conditions and
   the condition-4 append override, each isolated with small synthetic
   clauses -- no DB, no YAML, no migration loading.
2. Two tests of the new ``Settings.redline_insertion_families`` config
   field (default empty; comma-separated env parsing) -- kept here
   rather than in ``test_config.py`` because this task's Owns list does
   not include that file.
3. A seed-harness test against ``seed/contracts/data/halcyon/
   missing_expected.yaml`` (task 9.6's hand-labelled, currently-
   unreviewed ground truth), using the *real* migration-035
   ``presence_patterns`` and migration-010/016 family synonyms, loaded
   the same way ``test_dp_clause_typing_run_in.py`` already does (real
   seed data, not a hand-rolled stand-in).

On the harness tests: ``missing_expected.yaml`` is a *draft* this task
wrote by reading the raw contracts directly (see that file's header
comment for exactly how), and every entry is `reviewed: false` -- task
9.6's spec requires that, since only the playbook owner can confirm a
label is actually correct. Three harness tests read it:

- ``test_truth_missing_entries_match_real_check_missing_flag_type``
  pins each `truth: missing` entry's `flag_type`/`zone` against a real
  `_check_missing` run, so a stale premise (a heading that looks
  red-`missing` but Layer 1 actually downgrades to yellow) is caught
  rather than silently assumed -- see that test's docstring for the
  mistake this task made and caught this way.
- ``test_draft_labels_match_their_own_expected_route`` and
  ``test_zero_false_inserts_in_draft_labels_today`` run unconditionally
  today, over every draft entry regardless of `reviewed`, using this
  task's own (unreviewed) `truth`/`expected_route` as the comparison.
  They exist so the false-insert check itself -- the code path, not the
  ground truth -- is exercised now, and a regression in the gate (or a
  self-contradictory draft label) is caught immediately.
  ``_false_inserts`` flags any entry where the gate (family force-
  allowlisted) returns `"insert"` but `expected_route != "insert"` --
  i.e. a `present`/`present_partial_absence` entry the gate would
  insert for, or a `missing`/`append` entry the gate would insert for
  instead of appending.
- ``test_zero_false_inserts_in_reviewed_labels`` is the owner-gated one:

  - Only ever scores `reviewed: true` entries (never grades an unreviewed
    draft label as if it were ground truth).
  - First asserts the reviewed set is non-empty. With nothing reviewed
    yet (today's state), that assertion itself fails -- which is the
    correct, honest reason for the test to be `xfail(strict=False)` right
    now: there is no sense in which "zero false inserts" has been
    demonstrated when zero labels have been checked by a human.
    ``strict=False`` means a future owner edit that gets this file to a
    real pass does not need the marker removed in the same commit to see
    green; removing the `xfail` after that is still the accepted-done step
    (task 9.6's spec, "Report as a deviation ... CI test ... xfail until
    the owner marks the labels reviewed, then becomes a hard test").
  - Once reviewed entries exist, it is the production-shaped version of
    the always-on check above, scoped to `reviewed: true` only -- the
    actual false-insert measurement §R5's "Enable threshold" wants per
    family, independent of whether the family happens to be enabled yet.

Known recall gap, not a false insert: two entries (`_KNOWN_RECALL_GAPS`)
are `truth: missing` / `expected_route: append` where the gate's exact
word-containment condition 4 falls short of the heading and it safely
skips instead of appending; see that constant's comment.

Coverage note: ``missing_expected.yaml`` only labels contracts 1, 3 and 8
so far (16 entries: 4 `missing`, 2 `present_partial_absence`, 10
`present`; none `insert`-route), and the `present` entries are all
post-9.5 run-in children Layer 1 would never actually flag `missing` any
more -- the harness forces `missing`/`red` on them to exercise condition
3 as a second line of defence, not to measure Layer 1's real
false-missing rate. Extending this file to the other 9 seed contracts,
to fixtures beyond the seed, and to real insert-route (bare absence, no
heading at all) cases, is follow-up work for whoever does the labelling
review, not part of this task.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from app.core.config import Settings
from app.services.contract_analysis.layer1_structural import _check_missing
from app.services.redline.insertion_gate import evaluate_insertion_gate

_BACKEND = Path(__file__).resolve().parents[2]

_SETTINGS_ENV = {
    "DATABASE_URL": "postgresql+psycopg://user:pass@ep-test.us-east-2.aws.neon.tech/testdb",
    "ANTHROPIC_API_KEY": "sk-ant-test",
    "OBJECT_STORAGE_ENDPOINT": "https://storage.invalid",
    "OBJECT_STORAGE_BUCKET": "test-bucket",
    "OBJECT_STORAGE_ACCESS_KEY": "test-access-key",
    "OBJECT_STORAGE_SECRET_KEY": "test-secret-key",
}


def test_redline_insertion_families_defaults_to_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Task 9.6's 'done when' criterion: the allowlist is empty by
    default (no family enabled). A developer's real `.env` must not
    leak into this check, hence `_env_file=None`.
    """
    for k, v in _SETTINGS_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("REDLINE_INSERTION_FAMILIES", raising=False)
    settings = Settings(_env_file=None)
    assert settings.redline_insertion_families == []


def test_redline_insertion_families_parses_comma_separated_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guards the ``NoDecode`` fix in config.py: pydantic-settings'
    default list parsing tries ``json.loads()`` on the raw env string
    before any validator runs, so a plain ``REDLINE_INSERTION_FAMILIES=
    assignment,notices`` would otherwise raise ``SettingsError`` instead
    of parsing -- the same fix ``own_org_names`` now also has, for the
    same reason (see ``test_config.py``).
    """
    for k, v in _SETTINGS_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("REDLINE_INSERTION_FAMILIES", "assignment,notices")
    settings = Settings(_env_file=None)
    assert settings.redline_insertion_families == ["assignment", "notices"]


_MISSING_EXPECTED_PATH = (
    _BACKEND / "tests" / "fixtures" / "insertion_gate" / "missing_expected.yaml"
)
# ^ Vendored copy of seed/contracts/data/halcyon/missing_expected.yaml (tests may
# never reference the seed folder by path -- test_seed_isolation.py). Keep this
# file in sync by hand whenever the real seed file is edited (e.g. once the
# owner reviews an entry and flips `reviewed: true`).


def clause(
    *,
    ordinal: int = 0,
    level: int = 1,
    parent_ordinal: int | None = None,
    clause_type: str = "other",
    title: str | None = None,
    heading_text: str | None = None,
    text: str = "",
) -> SimpleNamespace:
    """A minimal duck-typed clause -- only the attributes
    ``evaluate_insertion_gate`` actually reads.
    """
    return SimpleNamespace(
        ordinal=ordinal,
        level=level,
        parent_ordinal=parent_ordinal,
        clause_type=clause_type,
        title=title,
        heading_text=heading_text,
        text=text,
    )


# ---------------------------------------------------------------------------
# Direct unit tests, one per condition
# ---------------------------------------------------------------------------


def test_condition1_unverified_missing_never_eligible():
    decision = evaluate_insertion_gate(
        flag_type="unverified_missing",
        zone="yellow",
        family="assignment",
        allowlist=["assignment"],
        presence_patterns={"assignment": [r"may not assign"]},
    )
    assert decision.action == "skip"
    assert decision.reasons[0] == "condition1_fail:not_red_missing"


def test_condition1_requires_red_zone_too():
    decision = evaluate_insertion_gate(
        flag_type="missing",
        zone="yellow",
        family="assignment",
        allowlist=["assignment"],
        presence_patterns={"assignment": [r"may not assign"]},
    )
    assert decision.action == "skip"
    assert decision.reasons[0] == "condition1_fail:not_red_missing"


def test_condition2_not_allowlisted_skips():
    decision = evaluate_insertion_gate(
        flag_type="missing",
        zone="red",
        family="assignment",
        allowlist=[],  # the real, always-empty default
        presence_patterns={"assignment": [r"may not assign"]},
    )
    assert decision.action == "skip"
    assert "condition2_fail:not_allowlisted" in decision.reasons


def test_condition3_no_seeded_patterns_fails_closed():
    """A family with no seeded ``presence_patterns`` at all must never
    pass condition 3 by default -- "nothing to search with" is not
    "search found nothing" (see module docstring's fail-closed note).
    """
    decision = evaluate_insertion_gate(
        flag_type="missing",
        zone="red",
        family="insurance",
        allowlist=["insurance"],
        presence_patterns={},  # insurance has no migration-035 patterns
    )
    assert decision.action == "skip"
    assert "condition3_fail:no_patterns" in decision.reasons


def test_condition3_pattern_found_in_body_skips():
    other_clause = clause(
        ordinal=5,
        level=2,
        clause_type="other",
        text="Neither Party may assign this Agreement without prior written consent.",
    )
    decision = evaluate_insertion_gate(
        flag_type="missing",
        zone="red",
        family="assignment",
        allowlist=["assignment"],
        clauses=[other_clause],
        presence_patterns={"assignment": [r"assign this agreement"]},
    )
    assert decision.action == "skip"
    assert "condition3_fail:pattern_found" in decision.reasons


def test_condition3_excludes_definitions_and_preamble():
    """A matching sentence sitting inside a ``definitions`` or
    ``preamble`` clause must not count as evidence -- those are the
    plan's named exclusions.
    """
    definitions_clause = clause(
        ordinal=1,
        level=1,
        clause_type="definitions",
        text='"Force Majeure Event" means any event described in the force majeure clause.',
    )
    decision = evaluate_insertion_gate(
        flag_type="missing",
        zone="red",
        family="force_majeure",
        allowlist=["force_majeure"],
        clauses=[definitions_clause],
        presence_patterns={"force_majeure": [r"force majeure"]},
    )
    assert decision.action == "insert"
    assert "condition3_pass:no_pattern_match" in decision.reasons


def test_condition2_allowlist_blocks_append_too():
    """A non-allowlisted family must get neither insert nor append --
    "insertion stays disabled" covers both automated actions, so the
    allowlist gate is checked before condition 4's append route, not
    only before the final insert.
    """
    safeguards_heading = clause(
        ordinal=10,
        level=1,
        clause_type="other",
        title="SAFEGUARDS",
        heading_text="4. SAFEGUARDS",
        text="4. SAFEGUARDS",
    )
    decision = evaluate_insertion_gate(
        flag_type="missing",
        zone="red",
        family="security",
        required_rule_keys=["security.safeguards"],
        allowlist=[],  # not allowlisted
        clauses=[safeguards_heading],
        presence_patterns={},
    )
    assert decision.action == "skip"
    assert decision.reasons[-1] == "condition2_fail:not_allowlisted"


def test_condition4_short_body_heading_routes_to_append_not_insert():
    """The named edge case: a heading that names the family exists, but
    its body is under 40 characters -- the 08 SAFEGUARDS fixture shape.
    Append, never insert, once allowlisted and anchored.
    """
    safeguards_heading = clause(
        ordinal=10,
        level=1,
        clause_type="other",
        title="SAFEGUARDS",
        heading_text="4. SAFEGUARDS",
        text="4. SAFEGUARDS",
    )
    decision = evaluate_insertion_gate(
        flag_type="missing",
        zone="red",
        family="security",
        required_rule_keys=["security.safeguards"],
        allowlist=["security"],
        clauses=[safeguards_heading],
        presence_patterns={},  # deliberately no patterns -- append doesn't need them
    )
    assert decision.action == "append"
    assert decision.target_ordinal == 10
    assert "condition4_route:short_heading_body" in decision.reasons


def test_condition4_long_body_heading_skips_not_inserts():
    """A heading that names the family with a *real* body (>=40 chars)
    means a section plausibly dedicated to the family already exists --
    the opposite of "absent". Fail-safe: skip, never insert (ground
    rule 6), even with patterns that would otherwise pass condition 3.
    """
    heading = clause(
        ordinal=10,
        level=1,
        clause_type="other",
        title="SAFEGUARDS",
        heading_text="4. SAFEGUARDS",
        text="4. SAFEGUARDS\n\nBusiness Associate shall apply the HIPAA Security Rule "
        "safeguards described in Schedule B to all electronic PHI it processes.",
    )
    decision = evaluate_insertion_gate(
        flag_type="missing",
        zone="red",
        family="security",
        required_rule_keys=["security.safeguards"],
        allowlist=["security"],
        clauses=[heading],
        presence_patterns={"security": [r"nonsense_pattern_that_never_matches"]},
    )
    assert decision.action == "skip"
    assert "condition4_skip:heading_has_body" in decision.reasons


def test_condition4_boundary_39_chars_appends_40_chars_skips():
    """The only numeric threshold in the spec: body length is compared
    with ``<`` 40, so 39 appends and 40 skips.
    """
    body_39 = "x" * 39
    body_40 = "x" * 40

    def _decision(body: str):
        heading = clause(
            ordinal=1,
            level=1,
            clause_type="other",
            title="SAFEGUARDS",
            heading_text="4. SAFEGUARDS",
            text=f"4. SAFEGUARDS\n\n{body}",
        )
        return evaluate_insertion_gate(
            flag_type="missing",
            zone="red",
            family="security",
            required_rule_keys=["security.safeguards"],
            allowlist=["security"],
            clauses=[heading],
            presence_patterns={},
        )

    assert _decision(body_39).action == "append"
    assert _decision(body_40).action == "skip"


def test_condition4_ambiguous_multiple_headings_skips():
    first = clause(
        ordinal=1, level=1, clause_type="other", title="SAFEGUARDS", text="4. SAFEGUARDS"
    )
    second = clause(
        ordinal=2,
        level=1,
        clause_type="other",
        title="SECURITY SAFEGUARDS ANNEX",
        text="SECURITY SAFEGUARDS ANNEX",
    )
    decision = evaluate_insertion_gate(
        flag_type="missing",
        zone="red",
        family="security",
        required_rule_keys=["security.safeguards"],
        allowlist=["security"],
        clauses=[first, second],
        presence_patterns={"security": [r"nonsense_pattern_that_never_matches"]},
    )
    assert decision.action == "skip"
    assert "condition4_skip:ambiguous_heading_match" in decision.reasons


def test_condition4_heading_match_is_exact_not_fuzzy():
    """A heading that names the issue *loosely* -- missing one word of
    the rule_key tail ('INDIVIDUAL RIGHTS' vs
    'individual_rights_support') -- does NOT match. An earlier version
    of this module added a fuzzy fallback for exactly this case; a full
    sweep of every real seed heading against every family (see the
    module docstring) found it produced far more nonsense matches than
    intended ones, so it was removed. This heading correctly falls
    through to condition 3, which fails closed (``data_protection`` has
    no seeded presence_patterns) -- skip, not append or insert.
    """
    heading = clause(
        ordinal=11,
        level=1,
        clause_type="other",
        title="INDIVIDUAL RIGHTS",
        heading_text="5. INDIVIDUAL RIGHTS",
        text="5. INDIVIDUAL RIGHTS",
    )
    decision = evaluate_insertion_gate(
        flag_type="missing",
        zone="red",
        family="data_protection",
        required_rule_keys=["data_protection.individual_rights_support"],
        allowlist=["data_protection"],
        clauses=[heading],
        presence_patterns={},
    )
    assert decision.action == "skip"
    assert "condition4_pass:no_matching_heading" in decision.reasons
    assert "condition3_fail:no_patterns" in decision.reasons


def test_heading_match_is_word_containment_not_substring():
    """Regression for a real bug found while sweeping all 12 seed
    contracts' headings: the exact-match check used to test substring
    containment on the raw heading string, so the ``confidentiality``
    family's synonym "nda" matched inside the unrelated word
    "standards" ('SERVICE STANDARDS'). Word-token containment must not
    match this.
    """
    heading = clause(
        ordinal=1,
        level=1,
        clause_type="other",
        title="SERVICE STANDARDS",
        heading_text="5. SERVICE STANDARDS",
        text="5. SERVICE STANDARDS",
    )
    decision = evaluate_insertion_gate(
        flag_type="missing",
        zone="red",
        family="confidentiality",
        allowlist=["confidentiality"],
        clauses=[heading],
        presence_patterns={"confidentiality": [r"nonsense_pattern_that_never_matches"]},
        family_synonyms=["confidentiality", "nda", "non-disclosure"],
    )
    assert decision.action != "append"
    assert "condition4_pass:no_matching_heading" in decision.reasons


def test_general_provisions_heading_does_not_match_notices():
    """Regression for the bug this task's own draft fixture caught: the
    generic run-in parent heading 'GENERAL PROVISIONS' (the most common
    heading across all 12 seed contracts) must never, by itself, match
    any specific family -- it hosts run-in children of many families,
    none of which it names.
    """
    heading = clause(
        ordinal=20,
        level=1,
        clause_type="other",
        title="GENERAL PROVISIONS",
        heading_text="11. GENERAL PROVISIONS",
        text="11. GENERAL PROVISIONS",
    )
    decision = evaluate_insertion_gate(
        flag_type="missing",
        zone="red",
        family="notices",
        required_rule_keys=["notices.method"],
        allowlist=["notices"],
        clauses=[heading],
        presence_patterns={"notices": [r"nonsense_pattern_that_never_matches"]},
        family_synonyms=[
            "notices",
            "notice requirements",
            "notice",
            "notice provisions",
            "notices and communications",
        ],
    )
    # No matching heading found -> falls through to condition 2/3/5, not append.
    assert decision.action != "append"
    assert "condition4_pass:no_matching_heading" in decision.reasons


def test_condition5_unanchored_family_skips():
    decision = evaluate_insertion_gate(
        flag_type="missing",
        zone="red",
        family="assignment",
        allowlist=["assignment"],
        presence_patterns={"assignment": [r"nonsense_pattern_that_never_matches"]},
        unanchored_families={"assignment"},
    )
    assert decision.action == "skip"
    assert "condition5_fail:unanchored" in decision.reasons


def test_all_five_conditions_pass_inserts():
    decision = evaluate_insertion_gate(
        flag_type="missing",
        zone="red",
        family="assignment",
        required_rule_keys=["assignment.consent_requirement"],
        allowlist=["assignment"],
        clauses=[],
        presence_patterns={"assignment": [r"nonsense_pattern_that_never_matches"]},
        unanchored_families=set(),
    )
    assert decision.action == "insert"
    assert decision.reasons == (
        "condition1_pass:red_missing",
        "condition2_pass:allowlisted",
        "condition5_pass:anchored",
        "condition4_pass:no_matching_heading",
        "condition3_pass:no_pattern_match",
    )


def test_malformed_pattern_regex_does_not_raise():
    other_clause = clause(ordinal=1, level=2, clause_type="other", text="some text")
    decision = evaluate_insertion_gate(
        flag_type="missing",
        zone="red",
        family="assignment",
        allowlist=["assignment"],
        clauses=[other_clause],
        presence_patterns={"assignment": ["("]},  # invalid regex
    )
    # Treated as "no usable pattern matched" -> condition 3 passes, not a crash.
    assert decision.action == "insert"


# ---------------------------------------------------------------------------
# Seed-harness test against missing_expected.yaml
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
def real_presence_patterns() -> dict[str, list[str]]:
    m035 = _load_migration_module("035_clause_family_presence_patterns.py")
    return dict(m035._PRESENCE_PATTERNS)


@pytest.fixture(scope="module")
def real_family_synonyms() -> dict[str, list[str]]:
    m010 = _load_migration_module("010_playbook_lookups.py")
    m016 = _load_migration_module("016_doc_proc_schema_a.py")
    synonyms: dict[str, list[str]] = {
        fam["key"]: list(fam["synonyms"]) for fam in m010._CLAUSE_FAMILIES
    }
    for fam in m016._NEW_FAMILIES:
        synonyms[fam["key"]] = json.loads(fam["synonyms"])
    return synonyms


def _load_missing_expected() -> list[dict]:
    with open(_MISSING_EXPECTED_PATH, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    entries: list[dict] = []
    for contract in data["contracts"]:
        for entry in contract["entries"]:
            entries.append(
                {**entry, "contract_id": contract["id"], "contract_file": contract["file"]}
            )
    return entries


def _entry_clauses(entry: dict) -> list[SimpleNamespace]:
    return [clause(**c) for c in entry.get("clauses", [])]


def _run_gate_for_entry(
    entry: dict,
    presence_patterns: dict[str, list[str]],
    family_synonyms: dict[str, list[str]],
    *,
    force_allowlist: bool,
) -> object:
    family = entry["family"]
    allowlist = [family] if force_allowlist else []
    return evaluate_insertion_gate(
        # Most entries are the real_check_missing shape (red `missing`),
        # but some (e.g. contract 8's `compliance`) are confirmed by the
        # real _check_missing to downgrade to yellow `unverified_missing`
        # before the gate is ever asked -- see that entry's evidence.
        flag_type=entry.get("flag_type", "missing"),
        zone=entry.get("zone", "red"),
        family=family,
        required_rule_keys=entry.get("required_rule_keys", []),
        allowlist=allowlist,
        clauses=_entry_clauses(entry),
        presence_patterns=presence_patterns,
        family_synonyms=family_synonyms.get(family, []),
        unanchored_families=set(),
    )


def _false_inserts(
    entries: list[dict],
    presence_patterns: dict[str, list[str]],
    family_synonyms: dict[str, list[str]],
) -> list[tuple[str, str, tuple[str, ...]]]:
    """Every entry in *entries* where the gate (family force-allowlisted,
    so the always-empty real allowlist can't hide the answer) returns
    `"insert"` but the entry's own `expected_route` says it shouldn't --
    i.e. a `present`/`present_partial_absence` entry the gate would
    insert for, or a `missing`/`append` entry the gate would insert for
    instead of appending (also a false insert: it would duplicate the
    existing, near-empty heading). A `missing`/`insert` entry getting
    `"insert"` is correct and never appears here.
    """
    false_inserts = []
    for entry in entries:
        decision = _run_gate_for_entry(
            entry, presence_patterns, family_synonyms, force_allowlist=True
        )
        if decision.action == "insert" and entry["expected_route"] != "insert":
            false_inserts.append((entry["contract_file"], entry["family"], decision.reasons))
    return false_inserts


def test_truth_missing_entries_match_real_check_missing_flag_type(real_family_synonyms):
    """Pins each `truth: missing` entry's (optional) `flag_type`/`zone`
    against the *real* `_check_missing` (not a hand-run script, which
    would go stale silently) run on exactly that entry's own `clauses`.

    This exists because of a mistake this task made and caught twice:
    assuming every red-`missing`-looking heading (an empty section under
    a plausible title) actually produces a red `missing` flag from Layer
    1. For contract 8's `compliance` entry, it doesn't -- the heading
    "GENERAL COMPLIANCE" itself contains the family token "compliance",
    which `_check_missing`'s own evidence check reads as "maybe not
    really missing" and downgrades to yellow `unverified_missing` before
    the N6 gate is ever asked. Whoever adds entries to
    missing_expected.yaml later must set `flag_type`/`zone` to match
    what Layer 1 actually emits for that entry, and this test is what
    would catch it if they didn't.
    """
    for entry in _load_missing_expected():
        if entry["truth"] != "missing":
            continue
        family = entry["family"]
        rule = SimpleNamespace(
            id=uuid.uuid4(), rule_key=f"{family}.pinning_test_rule", required=True
        )
        clauses = _entry_clauses(entry)
        flags = _check_missing(
            uuid.uuid4(),
            {family: [rule]},
            clauses,
            synonyms_by_family=real_family_synonyms,
            all_clauses=clauses,
        )
        matching = [f for f in flags if f.clause_type == family]
        assert matching, (
            f"{entry['contract_file']}/{family}: _check_missing produced no flag at "
            f"all for this entry's clauses -- the entry's `clauses` list may be wrong"
        )
        flag = matching[0]
        expected_flag_type = entry.get("flag_type", "missing")
        expected_zone = entry.get("zone", "red")
        assert (flag.flag_type, flag.zone) == (expected_flag_type, expected_zone), (
            f"{entry['contract_file']}/{family}: real _check_missing produced "
            f"({flag.flag_type!r}, {flag.zone!r}), entry declares "
            f"({expected_flag_type!r}, {expected_zone!r}) -- update the entry's "
            f"flag_type/zone (and re-check expected_route/truth) to match"
        )


def test_missing_expected_yaml_structure():
    """Structural sanity on the fixture itself -- not a judgement about
    any entry's label, which is exactly what must stay reviewable. This
    must not assert anything about `reviewed` values: that would break
    the moment the owner actually reviews an entry.
    """
    entries = _load_missing_expected()
    assert entries, "missing_expected.yaml must have at least one entry"
    for entry in entries:
        assert entry["family"]
        assert entry["truth"] in {"missing", "present", "present_partial_absence"}
        assert entry["expected_route"] in {"insert", "append", "skip", "not_applicable"}
        assert isinstance(entry["reviewed"], bool)
        assert entry.get("evidence")


# Known, named recall gaps (append expected, gate actually skips) --
# (contract_file, family) pairs. Kept here, not in missing_expected.yaml,
# so the yaml's `expected_route` stays the independent human-ideal
# judgement call task 9.6's spec asks for, never adjusted to match the
# gate. Exactly these two pairs are allowed to miss; every other
# `missing` entry (including `security`/SAFEGUARDS, the plan's own named
# append case) must hit its `expected_route` exactly, so a regression
# that makes SAFEGUARDS silently fall back to `skip` is caught, not
# quietly tolerated by a blanket append-or-skip rule.
_KNOWN_RECALL_GAPS = {
    ("08_baa_hipaa_counterparty_missing", "audit"),
    ("08_baa_hipaa_counterparty_missing", "data_protection"),
}


def test_draft_labels_match_their_own_expected_route(real_presence_patterns, real_family_synonyms):
    """Sanity check on this task's own draft labels (not a grading of
    reviewed ground truth -- see module docstring): with each entry's
    family force-allowlisted, the gate's route should match what the
    draft claims, for every `truth: missing` entry. This is a check on
    the fixture author's work, independent of whether any label is
    actually correct per the owner.

    `expected_route: append` is the *ideal* human answer for a `truth:
    missing` entry (a heading exists with an empty/near-empty body) --
    not something this task adjusted to match the gate's own behaviour
    (task 9.6's spec: labels must not be influenced by the gate's own
    logic). The gate's exact-word-containment condition 4 misses two
    named entries (``_KNOWN_RECALL_GAPS``) and falls through to a safe
    `skip` instead of the ideal `append` -- a known recall gap (a missed
    append, not a false insert), tolerated only for those two pairs.
    Every other entry, including `security`/SAFEGUARDS (the plan's own
    named append case), must match exactly, so a regression there is
    caught rather than silently absorbed by a blanket tolerance.
    """
    for entry in _load_missing_expected():
        if entry["truth"] != "missing":
            continue
        decision = _run_gate_for_entry(
            entry, real_presence_patterns, real_family_synonyms, force_allowlist=True
        )
        key = (entry["contract_file"], entry["family"])
        acceptable = {entry["expected_route"]}
        if entry["expected_route"] == "append" and key in _KNOWN_RECALL_GAPS:
            acceptable.add("skip")
        assert decision.action in acceptable, (
            f"{entry['contract_file']}/{entry['family']}: gate said "
            f"{decision.action} ({decision.reasons}), draft label expected "
            f"{entry['expected_route']}"
        )


def test_zero_false_inserts_in_draft_labels_today(real_presence_patterns, real_family_synonyms):
    """Not the owner-gated assertion (see the xfail test below) -- this
    runs unconditionally in CI today, over every draft entry regardless
    of `reviewed`, using this task's own (unreviewed) `expected_route` as
    the comparison. It exists so the false-insert check itself -- the
    code path, not the ground truth -- is exercised now rather than only
    after a human reviews a label, and so a regression in the gate (or a
    self-contradictory draft label) is caught immediately.
    """
    entries = _load_missing_expected()
    false_inserts = _false_inserts(entries, real_presence_patterns, real_family_synonyms)
    assert false_inserts == [], f"false inserts against draft labels: {false_inserts}"

    # Condition 3 (the operative-pattern search) should be the specific
    # reason every `truth: present` entry skips, not merely "not insert
    # for some reason" -- this is what actually proves the gate does the
    # work the "false missing families" root cause (§R5) needs it to do.
    for entry in entries:
        if entry["truth"] != "present":
            continue
        decision = _run_gate_for_entry(
            entry, real_presence_patterns, real_family_synonyms, force_allowlist=True
        )
        assert "condition3_fail:pattern_found" in decision.reasons, (
            f"{entry['contract_file']}/{entry['family']}: expected the presence-pattern "
            f"search to be why this skips, got {decision.reasons}"
        )


@pytest.mark.xfail(
    strict=False,
    reason=(
        "task 9.6 (plan §R5): missing_expected.yaml is a fresh draft and every "
        "entry is reviewed: false -- only the playbook owner can confirm a label "
        "is actually correct. There is nothing to assert a hard pass against "
        "yet. Once the owner reviews at least one entry (flips reviewed: true, "
        "correcting truth/expected_route first if this draft got it wrong), "
        "this becomes a real test and the xfail marker should be removed."
    ),
)
def test_zero_false_inserts_in_reviewed_labels(real_presence_patterns, real_family_synonyms):
    entries = _load_missing_expected()
    reviewed = [e for e in entries if e["reviewed"]]
    assert reviewed, "no reviewed labels yet -- see xfail reason"

    false_inserts = _false_inserts(reviewed, real_presence_patterns, real_family_synonyms)
    assert false_inserts == [], f"false inserts against reviewed labels: {false_inserts}"
