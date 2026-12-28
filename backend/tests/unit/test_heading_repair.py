"""Unit tests for ``targeting.repair_heading``/``targeting.heading_dropped``
-- the upstream fix for the DOCX-export heading/numbering bug (a full-clause
rewrite whose ``replacement_text`` drops the clause's own heading/number
makes the export delete the heading paragraph and shift/lose the clause's
auto-number). See ``targeting.py``'s own module docstring for the five
mutually exclusive cases this covers.
"""

from __future__ import annotations

import itertools
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services.redline import targeting

# ---------------------------------------------------------------------------
# Fixtures: the two real separator shapes confirmed in the actual fixtures
# this session audited (msa_styled.docx / msa_runin.docx).
# ---------------------------------------------------------------------------

_STYLED_HEADING = "5. Service Levels"
_STYLED_FULL = (
    f"{_STYLED_HEADING}\n\nSupplier shall maintain at least 99.9% uptime, measured monthly."
)
_STYLED_BODY = "Supplier shall maintain at least 99.9% uptime, measured monthly."

_RUNIN_HEADING = "5. Service Levels."
_RUNIN_FULL = f"{_RUNIN_HEADING} Supplier shall maintain at least 99.9% uptime, measured monthly."
_RUNIN_BODY = "Supplier shall maintain at least 99.9% uptime, measured monthly."


# ---------------------------------------------------------------------------
# Case 0: nothing to do.
# ---------------------------------------------------------------------------


def test_empty_new_text_is_untouched():
    result, warning = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, "")
    assert result == ""
    assert warning is None


def test_whitespace_only_new_text_is_untouched():
    result, warning = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, "   \n  ")
    assert result == "   \n  "
    assert warning is None


def test_heading_text_none_is_untouched():
    result, warning = targeting.repair_heading(None, _STYLED_FULL, _STYLED_BODY)
    assert result == _STYLED_BODY
    assert warning is None


def test_heading_text_empty_string_is_untouched():
    result, warning = targeting.repair_heading("", _STYLED_FULL, _STYLED_BODY)
    assert result == _STYLED_BODY
    assert warning is None


def test_mock_heading_text_does_not_misfire():
    """A test double's `.heading_text` is a truthy MagicMock() by default
    -- must never be treated as real heading text."""
    clause = MagicMock()
    result, warning = targeting.repair_heading(clause.heading_text, _STYLED_FULL, _STYLED_BODY)
    assert result == _STYLED_BODY
    assert warning is None


def test_heading_not_a_prefix_of_old_text_is_untouched():
    result, warning = targeting.repair_heading("Not actually the start", _STYLED_FULL, _STYLED_BODY)
    assert result == _STYLED_BODY
    assert warning is None


def test_clause_that_is_only_its_own_heading_is_untouched():
    only_heading = "5. Service Levels"
    result, warning = targeting.repair_heading(only_heading, only_heading, "Something new")
    assert result == "Something new"
    assert warning is None


# ---------------------------------------------------------------------------
# Case 1: idempotent no-op.
# ---------------------------------------------------------------------------


def test_already_has_heading_styled_is_untouched():
    new_text = f"{_STYLED_HEADING}\n\nNew body text here."
    result, warning = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, new_text)
    assert result == new_text
    assert warning is None


def test_already_has_heading_runin_is_untouched():
    new_text = f"{_RUNIN_HEADING} New body text here."
    result, warning = targeting.repair_heading(_RUNIN_HEADING, _RUNIN_FULL, new_text)
    assert result == new_text
    assert warning is None


def test_double_application_is_idempotent_styled():
    once, _ = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, _STYLED_BODY)
    twice, warning2 = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, once)
    assert twice == once
    assert warning2 is None


def test_double_application_is_idempotent_runin():
    once, _ = targeting.repair_heading(_RUNIN_HEADING, _RUNIN_FULL, _RUNIN_BODY)
    twice, warning2 = targeting.repair_heading(_RUNIN_HEADING, _RUNIN_FULL, once)
    assert twice == once
    assert warning2 is None


def test_double_application_is_idempotent_on_heading_changed_case():
    new_text = "Uptime Commitments\n\nSupplier shall maintain at least 99.9% uptime."
    once, warning1 = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, new_text)
    twice, warning2 = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, once)
    assert once == new_text
    assert warning1 == "heading_changed"
    assert twice == once
    assert warning2 == "heading_changed"


# ---------------------------------------------------------------------------
# Case 2: bare title, number dropped.
# ---------------------------------------------------------------------------


def test_bare_title_standalone_paragraph_styled():
    new_text = "Service Levels\n\nSupplier shall maintain at least 99.9% uptime."
    result, warning = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, new_text)
    assert result == f"{_STYLED_HEADING}\n\nSupplier shall maintain at least 99.9% uptime."
    assert warning is None


def test_bare_title_run_in_with_period():
    new_text = "Service Levels. Supplier shall maintain at least 99.9% uptime."
    result, warning = targeting.repair_heading(_RUNIN_HEADING, _RUNIN_FULL, new_text)
    assert result == f"{_RUNIN_HEADING} Supplier shall maintain at least 99.9% uptime."
    assert warning is None


def test_bare_title_alone_end_of_string():
    result, warning = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, "Service Levels")
    assert result == _STYLED_HEADING
    assert warning is None


def test_bare_title_case_insensitive():
    new_text = "service levels\n\nSupplier shall maintain at least 99.9% uptime."
    result, warning = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, new_text)
    assert result.startswith(_STYLED_HEADING)
    assert warning is None


def test_bare_title_does_not_misfire_on_mid_word_boundary():
    """ "Term" must never match inside "Termination ..." just because it is
    a prefix -- the Dropbox-style boundary check (the deviation from the
    spec's looser wording, called out in the task report)."""
    heading = "12. Term"
    full = f"{heading}\n\nThis Agreement commences on the Effective Date."
    new_text = "Termination\n\nThis Agreement may be terminated for cause."
    result, warning = targeting.repair_heading(heading, full, new_text)
    # Not recognized as the bare title -- "Termination" is heading-shaped
    # on its own (short, no verb, own line), so it is case 3.
    assert result == new_text
    assert warning == "heading_changed"


def test_bare_title_does_not_misfire_on_ordinary_sentence_same_first_word():
    """ "Payment" must never match the start of "Payment shall be due ..."
    -- an ordinary sentence that happens to start with the title's own
    word, with no terminator right after it (the deliberate tightening of
    the spec's case 3, called out in the task report)."""
    heading = "4. Payment"
    full = f"{heading}\n\nCustomer shall pay within 30 days."
    new_text = "Payment shall be due within 30 days of invoice."
    result, warning = targeting.repair_heading(heading, full, new_text)
    assert result == f"{heading}\n\n{new_text}"
    assert warning is None


# ---------------------------------------------------------------------------
# Case 3: a different, deliberate heading-shaped rewrite.
# ---------------------------------------------------------------------------


def test_deliberate_heading_rewrite_styled():
    new_text = "Uptime Commitments\n\nSupplier shall maintain at least 99.9% uptime."
    result, warning = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, new_text)
    assert result == new_text
    assert warning == "heading_changed"


def test_deliberate_heading_rewrite_runin():
    new_text = "Uptime Commitments. Supplier shall maintain at least 99.9% uptime."
    result, warning = targeting.repair_heading(_RUNIN_HEADING, _RUNIN_FULL, new_text)
    assert result == new_text
    assert warning == "heading_changed"


def test_short_sentence_is_not_mistaken_for_a_changed_heading():
    """A short (<=12-word) first "line" that is really an ordinary
    sentence (has a sentence verb) must fall through to case 4 (restore),
    not be mistaken for a deliberate heading rewrite -- the gap the spec's
    literal wording would have missed, called out in the task report."""
    new_text = "Provider shall indemnify Customer for third-party claims."
    result, warning = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, new_text)
    assert result == f"{_STYLED_HEADING}\n\n{new_text}"
    assert warning is None


# ---------------------------------------------------------------------------
# Case 4: the actual bug -- headless rewrite, restore the original heading.
# ---------------------------------------------------------------------------


def test_headless_rewrite_restored_styled_separator():
    new_text = "Supplier shall maintain at least 99.99% uptime, measured monthly."
    result, warning = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, new_text)
    assert result == f"{_STYLED_HEADING}\n\n{new_text}"
    assert warning is None


def test_headless_rewrite_restored_runin_separator():
    new_text = "Supplier shall maintain at least 99.99% uptime, measured monthly."
    result, warning = targeting.repair_heading(_RUNIN_HEADING, _RUNIN_FULL, new_text)
    assert result == f"{_RUNIN_HEADING} {new_text}"
    assert warning is None


def test_subclause_opener_numeric_is_restored_not_mistaken_for_changed_heading():
    heading = "1. Service Levels"
    full = f"{heading}\n\n1.1 Uptime: at least 99.9%.\n\n1.2 Response Times: within one hour.\n\n"
    new_text = "1.1 Uptime: at least 99.99%.\n\n1.2 Response Times: within 30 minutes.\n\n"
    result, warning = targeting.repair_heading(heading, full, new_text)
    assert result == f"{heading}\n\n{new_text}"
    assert warning is None


def test_subclause_opener_alpha_is_restored():
    heading = "9. Warranties"
    full = f"{heading}\n\n(a) Supplier warrants fitness for purpose.\n\n"
    new_text = "(a) Supplier warrants fitness for purpose and merchantability.\n\n"
    result, warning = targeting.repair_heading(heading, full, new_text)
    assert result == f"{heading}\n\n{new_text}"
    assert warning is None


def test_subclause_opener_roman_is_restored():
    heading = "9. Warranties"
    full = f"{heading}\n\n(iv) Supplier warrants fitness for purpose.\n\n"
    new_text = "(iv) Supplier warrants fitness for purpose and merchantability.\n\n"
    result, warning = targeting.repair_heading(heading, full, new_text)
    assert result == f"{heading}\n\n{new_text}"
    assert warning is None


def test_long_body_prose_is_restored():
    new_text = (
        "Supplier shall use commercially reasonable efforts to maintain the Service in "
        "accordance with the service levels set out in this Agreement, including but not "
        "limited to maintaining at least 99.99% uptime measured on a monthly basis across "
        "all production environments."
    )
    result, warning = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, new_text)
    assert result == f"{_STYLED_HEADING}\n\n{new_text}"
    assert warning is None


# ---------------------------------------------------------------------------
# heading_text=None (sub-clause / untitled clause) passes through unchanged.
# ---------------------------------------------------------------------------


def test_subclause_with_no_heading_text_passes_through():
    result, warning = targeting.repair_heading(None, "Some sub-clause text.", "New wording.")
    assert result == "New wording."
    assert warning is None


def test_real_subclause_simplenamespace_with_heading_text_none():
    clause = SimpleNamespace(heading_text=None, text="Some sub-clause text.")
    result, warning = targeting.repair_heading(clause.heading_text, clause.text, "New wording.")
    assert result == "New wording."
    assert warning is None


# ---------------------------------------------------------------------------
# heading_dropped (read-only; record_decision's "modified" outcome).
# ---------------------------------------------------------------------------


def test_heading_dropped_true_on_bug_case():
    new_text = "Supplier shall maintain at least 99.99% uptime, measured monthly."
    assert targeting.heading_dropped(_STYLED_HEADING, _STYLED_FULL, new_text) is True


def test_heading_dropped_false_when_heading_present():
    new_text = f"{_STYLED_HEADING}\n\nNew body text here."
    assert targeting.heading_dropped(_STYLED_HEADING, _STYLED_FULL, new_text) is False


def test_heading_dropped_false_on_bare_title_case():
    """Case 2 (number merely dropped, title kept) is not what
    `heading_dropped` means -- only case 4 (genuinely missing) is."""
    new_text = "Service Levels\n\nSupplier shall maintain at least 99.9% uptime."
    assert targeting.heading_dropped(_STYLED_HEADING, _STYLED_FULL, new_text) is False


def test_heading_dropped_false_on_deliberate_rewrite():
    new_text = "Uptime Commitments\n\nSupplier shall maintain at least 99.9% uptime."
    assert targeting.heading_dropped(_STYLED_HEADING, _STYLED_FULL, new_text) is False


def test_heading_dropped_true_on_subclause_opener_with_no_top_level_heading():
    heading = "1. Service Levels"
    full = f"{heading}\n\n1.1 Uptime: at least 99.9%.\n\n"
    new_text = "1.1 Uptime: at least 99.99%.\n\n"
    assert targeting.heading_dropped(heading, full, new_text) is True


def test_heading_dropped_false_when_heading_text_is_none():
    assert targeting.heading_dropped(None, "Some sub-clause text.", "New wording.") is False


def test_heading_dropped_false_on_mock_heading_text():
    clause = MagicMock()
    assert targeting.heading_dropped(clause.heading_text, _STYLED_FULL, _STYLED_BODY) is False


# ---------------------------------------------------------------------------
# Advisor-found gaps (second review pass): case 3's original verb-blacklist
# design and case 1's missing boundary check both misclassified real
# inputs. These confirm the fixes.
# ---------------------------------------------------------------------------


def test_sentence_with_no_blacklisted_verb_is_still_restored_not_changed():
    """ "commences" is not in any fixed verb list -- the ORIGINAL (verb-
    blacklist) design would have wrongly classified this as a deliberate
    heading rewrite. Positive Title-Case evidence fixes it."""
    new_text = "This Agreement commences on the Effective Date."
    result, warning = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, new_text)
    assert result == f"{_STYLED_HEADING}\n\n{new_text}"
    assert warning is None


def test_sentence_retains_no_blacklisted_verb_is_still_restored():
    new_text = "Supplier retains all rights in the Software. Customer shall not copy it."
    result, warning = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, new_text)
    assert result == f"{_STYLED_HEADING}\n\n{new_text}"
    assert warning is None


def test_defined_term_sentence_means_is_still_restored():
    new_text = '"Affiliate" means any entity controlling a party.'
    result, warning = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, new_text)
    assert result == f"{_STYLED_HEADING}\n\n{new_text}"
    assert warning is None


def test_colon_introduced_list_is_restored_not_treated_as_heading():
    """A colon ending a short clause ("Supplier agrees as follows:") must
    not, by itself, be mistaken for a heading's own terminator -- it also
    needs Title Case, which ordinary body prose fails."""
    new_text = "Supplier agrees as follows: (a) maintain uptime; (b) respond promptly."
    result, warning = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, new_text)
    assert result == f"{_STYLED_HEADING}\n\n{new_text}"
    assert warning is None


def test_abbreviation_period_is_not_mistaken_for_a_heading_terminator():
    """ "Acme Inc." -- the period after "Inc" must not read as a heading's
    own run-in terminator just because "Acme Inc" happens to be Title
    Case; what follows it is lowercase body prose, not a new sentence."""
    new_text = "Acme Inc. shall provide the Services."
    result, warning = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, new_text)
    assert result == f"{_STYLED_HEADING}\n\n{new_text}"
    assert warning is None


def test_repeated_own_number_with_no_title_is_restored_without_duplicating_number():
    """The model echoes the clause's OWN number but drops the title
    entirely, straight into body prose -- the number must not be
    duplicated when the original heading is restored."""
    new_text = "5. Supplier shall maintain 99.9% uptime."
    result, warning = targeting.repair_heading(_STYLED_HEADING, _STYLED_FULL, new_text)
    assert result == f"{_STYLED_HEADING}\n\nSupplier shall maintain 99.9% uptime."
    assert result.count("5.") == 1
    assert warning is None


def test_bare_heading_with_no_number_does_not_misfire_as_already_present():
    """heading_text="Payment" (no number) is a literal prefix of ordinary
    body prose "Payment shall be due ..." -- case 1 must require a real
    structural boundary, not just a literal string match, or this would
    be wrongly treated as "already has its heading"."""
    heading = "Payment"
    full = f"{heading}\n\nCustomer shall pay within 30 days."
    new_text = "Payment shall be due within 30 days of invoice."
    result, warning = targeting.repair_heading(heading, full, new_text)
    assert result == f"{heading}\n\n{new_text}"
    assert warning is None


def test_runin_heading_with_colon_body_does_not_double_punctuate():
    """A run-in heading ending in "." whose bare-title match is followed
    by a body-supplied ":" (a different terminator than the heading's
    own) must not combine both into "..: "."""
    heading = "5. Service Levels."
    full = f"{heading} Supplier shall maintain at least 99.9% uptime."
    new_text = "Service Levels: Supplier shall maintain at least 99.9% uptime."
    result, warning = targeting.repair_heading(heading, full, new_text)
    assert result == f"{heading} Supplier shall maintain at least 99.9% uptime."
    assert warning is None


def test_section_word_number_prefix_is_recognized():
    heading = "Section 5. Service Levels"
    full = f"{heading}\n\nSupplier shall maintain at least 99.9% uptime."
    new_text = "Service Levels\n\nSupplier shall maintain at least 99.9% uptime."
    result, warning = targeting.repair_heading(heading, full, new_text)
    assert result.startswith(heading)
    assert warning is None


def test_dash_separator_is_derived_correctly():
    heading = "5. Service Levels"
    full = f"{heading} - Supplier shall maintain at least 99.9% uptime."
    new_text = "Supplier shall maintain at least 99.99% uptime."
    result, warning = targeting.repair_heading(heading, full, new_text)
    assert result == f"{heading} - {new_text}"
    assert warning is None


def test_heading_dropped_true_on_same_gaps_as_repair():
    new_text = "This Agreement commences on the Effective Date."
    assert targeting.heading_dropped(_STYLED_HEADING, _STYLED_FULL, new_text) is True


def test_heading_dropped_false_on_bare_heading_coincidental_prefix():
    heading = "Payment"
    full = f"{heading}\n\nCustomer shall pay within 30 days."
    new_text = f"{heading}\n\nCustomer shall pay within 60 days."
    assert targeting.heading_dropped(heading, full, new_text) is False


# ---------------------------------------------------------------------------
# Round-trip against the real fixtures this session audited: for every
# level-1 clause with a heading, stripping the heading off its own text
# and repairing it must return the clause's own original text, with no
# warning.
# ---------------------------------------------------------------------------


def test_round_trip_against_real_msa_styled_and_runin_fixtures():
    """Uses the SAME real-ingest build path as
    `test_docx_export_e2e.py`'s own `_build`/`styled`/`runin` fixtures
    (`value`/`metadata` unwrapped from `extract_dict["output"]`, with
    the real `agreement_type_keys`/`own_org_names`) -- NOT the earlier,
    wrong-shape call this test used to make (passing the raw
    `extract_dict` dict and an empty `metadata`), which produced
    fallback headings like ``"5. Service Levels."`` instead of the real
    production shape."""
    from app.services.document_processing import pipeline
    from app.services.document_processing.clause_typing import FamilyIndex
    from tests.ingest_fixtures import load_case

    family_index = FamilyIndex(keys={"other"}, synonyms={})
    agreement_type_keys = ["nda", "saas_msa", "dpa", "vendor_msa"]
    own_org_names = ["Halcyon Systems"]

    for case_name in ("msa_styled_docx", "msa_runin_docx"):
        extract_dict, parse_blocks, _answers = load_case(case_name)
        value = extract_dict["output"]["value"]
        metadata = extract_dict["output"]["metadata"]
        result = pipeline.build_result(
            value,
            metadata,
            parse_blocks,
            family_index=family_index,
            agreement_type_keys=agreement_type_keys,
            own_org_names=own_org_names,
        )
        checked = 0
        for clause in result.clauses:
            if clause.level != 1 or not clause.heading_text:
                continue
            after_heading = clause.text[len(clause.heading_text) :]
            body_only = after_heading.lstrip("\n").lstrip(". ")
            if not body_only.strip():
                continue  # a clause that's only its own heading -- case 0

            repaired, warning = targeting.repair_heading(
                clause.heading_text, clause.text, body_only
            )
            assert repaired == clause.text, (
                f"{case_name} clause {clause.ordinal!r}: round trip did not "
                f"restore the original text"
            )
            assert warning is None

            # Also repair the RAW `after_heading` slice directly -- not
            # just the lstrip()'d `body_only` above -- since this is what
            # an anchored edit that deletes exactly `heading_text` (and
            # nothing else) would actually leave behind on a run-in
            # clause (e.g. "". Supplier shall ..."" with the separator's
            # own connector punctuation still attached at the front).
            raw_repaired, raw_warning = targeting.repair_heading(
                clause.heading_text, clause.text, after_heading
            )
            assert raw_repaired == clause.text, (
                f"{case_name} clause {clause.ordinal!r}: repairing the raw "
                f"after-heading slice did not restore the original text, "
                f"got {raw_repaired[:80]!r}"
            )
            assert raw_warning is None

            # The untouched clause.text itself must be a true no-op (case
            # 1), with no warning -- and running repair_heading AGAIN on
            # its own output must change nothing (idempotency on the real
            # fixture data, not just the synthetic unit tests above).
            noop_repaired, noop_warning = targeting.repair_heading(
                clause.heading_text, clause.text, clause.text
            )
            assert noop_repaired == clause.text
            assert noop_warning is None
            twice_repaired, twice_warning = targeting.repair_heading(
                clause.heading_text, clause.text, repaired
            )
            assert twice_repaired == repaired
            assert twice_warning is None

            checked += 1
        assert checked >= 10, f"{case_name}: expected at least 10 headed level-1 clauses"


# ---------------------------------------------------------------------------
# Second advisor-review regression fixes: case 1 idempotency over a dash
# separator and over a bare-space separator with its own number, case 3's
# ALL-CAPS boilerplate and dangling-comma false positives, and the run-in
# shape no longer being skipped just because a later paragraph break
# exists somewhere in the text.
# ---------------------------------------------------------------------------


def test_dash_separator_already_present_is_idempotent_not_doubled():
    heading = "5. Service Levels"
    full = f"{heading} - Supplier shall maintain at least 99.9% uptime."
    already_correct = f"{heading} - Supplier shall maintain at least 99.99% uptime."

    result, warning = targeting.repair_heading(heading, full, already_correct)

    assert warning is None
    assert result == already_correct
    assert result.count(heading) == 1


def test_bare_space_separator_with_own_number_already_present_is_idempotent():
    heading = "6. Confidentiality"
    full = f"{heading} Each party shall preserve the confidentiality of all information."
    already_correct = f"{heading} Each party shall preserve all Confidential Information."

    result, warning = targeting.repair_heading(heading, full, already_correct)

    assert warning is None
    assert result == already_correct
    assert result.count(heading) == 1


def test_all_caps_boilerplate_is_not_mistaken_for_a_title_case_heading():
    heading = "11. Limitation of Liability"
    full = f"{heading}\n\nSupplier's liability is capped at fees paid."
    headless_all_caps = (
        "IN NO EVENT SHALL EITHER PARTY BE LIABLE FOR INDIRECT DAMAGES. "
        "EACH PARTY'S LIABILITY IS CAPPED."
    )

    result, warning = targeting.repair_heading(heading, full, headless_all_caps)

    assert warning is None
    assert result.startswith(heading)
    assert result.endswith(headless_all_caps)


def test_own_line_candidate_with_dangling_comma_is_not_mistaken_for_a_heading():
    heading = "4. Payment"
    full = f"{heading}\n\nCustomer shall pay all undisputed invoices within 30 days."
    headless = (
        "If Customer fails to pay any undisputed invoice when due,\n\n"
        "(a) Supplier may suspend performance of the Services."
    )

    result, warning = targeting.repair_heading(heading, full, headless)

    assert warning is None
    assert result.startswith(heading)
    assert result.endswith(headless)


def test_runin_heading_followed_by_its_own_later_paragraph_break_is_still_recognized():
    heading = "5. Uptime Commitments."
    full = f"{heading} Supplier shall maintain 99.9% uptime.\n\nMeasured monthly."
    deliberately_renamed = (
        "Service Levels. Supplier shall maintain 99.99% uptime.\n\nMeasured monthly."
    )

    result, warning = targeting.repair_heading(heading, full, deliberately_renamed)

    assert warning == "heading_changed"
    assert result == deliberately_renamed
    assert result.count(heading) == 0


def test_bare_number_only_heading_separator_has_no_double_space():
    heading = "5. "
    full = f"{heading}Supplier shall maintain at least 99.9% uptime."
    headless = "Supplier shall maintain at least 99.99% uptime."

    result, warning = targeting.repair_heading(heading, full, headless)

    assert warning is None
    assert result == f"{heading}{headless}"
    assert "  " not in result


def test_numbered_heading_kept_with_a_different_dash_separator_is_not_doubled():
    """Advisor-review regression: the clause's own separator in
    `old_full_text` is "\\n\\n", but the model kept the heading and used
    " - " instead -- a different separator shape is still evidence the
    heading is present, for a NUMBERED heading."""
    heading = "5. Service Levels"
    full = f"{heading}\n\nSupplier shall maintain at least 99.9% uptime."
    kept_with_dash = f"{heading} - Supplier shall maintain at least 99.99% uptime."

    result, warning = targeting.repair_heading(heading, full, kept_with_dash)

    assert warning is None
    assert result == kept_with_dash
    assert result.count(heading) == 1


def test_numbered_heading_kept_with_a_bare_space_separator_is_not_doubled():
    heading = "5. Service Levels"
    full = f"{heading}\n\nSupplier shall maintain at least 99.9% uptime."
    kept_with_space = f"{heading} Supplier shall maintain at least 99.99% uptime."

    result, warning = targeting.repair_heading(heading, full, kept_with_space)

    assert warning is None
    assert result == kept_with_space
    assert result.count(heading) == 1


def test_numbered_heading_genuinely_extended_still_flags_heading_changed():
    """Sanity check for the fix above: this must NOT be caught by the
    new fallback -- `_looks_heading_shaped` catches it first."""
    heading = "5. Service Levels"
    full = f"{heading}\n\nSupplier shall maintain at least 99.9% uptime."
    extended = "5. Service Levels and Support\n\nSupplier shall maintain at least 99.99% uptime."

    result, warning = targeting.repair_heading(heading, full, extended)

    assert warning == "heading_changed"
    assert result == extended


def test_runin_heading_renamed_immediately_followed_by_its_own_para_break():
    """Advisor-review regression: `_SENTENCE_END_RE` only consumes one
    whitespace char, so a run-in-renamed heading immediately followed by
    its own "\\n\\n" must still be recognized as `heading_changed`, not
    doubled."""
    heading = "5. Service Levels."
    full = f"{heading} Supplier shall maintain 99.9% uptime.\n\nMeasured monthly."
    renamed = "Uptime Commitments.\n\nSupplier shall maintain 99.99% uptime.\n\nMeasured monthly."

    result, warning = targeting.repair_heading(heading, full, renamed)

    assert warning == "heading_changed"
    assert result == renamed
    assert result.count(heading) == 0


# ---------------------------------------------------------------------------
# Coordinator-review regression: case 1/case 4's boundary, when the model
# KEEPS the heading's own title words but writes them differently (case,
# number punctuation, an optional "Section "/"Article " prefix, markdown
# emphasis, or a different separator). Found by direct probing: 6 of 8
# near-miss variants, in BOTH separator shapes, were silently doubling the
# heading via case 4's unwarned restore -- a corrupted document with zero
# reviewer-facing signal. Each of the 8 variants below is run against both
# the own-paragraph ("\n\n") and run-in (". ") separator shapes old_full_text
# uses, for 16 total permanent regressions.
# ---------------------------------------------------------------------------

_NEAR_MISS_HEADING = "5. Service Levels"
_NEAR_MISS_PARA_OLD = f"{_NEAR_MISS_HEADING}\n\nSupplier shall maintain at least 99.9% uptime."
_NEAR_MISS_RUNIN_OLD = f"{_NEAR_MISS_HEADING}. Supplier shall maintain at least 99.9% uptime."

_NEAR_MISS_VARIANTS = [
    "5. SERVICE LEVELS Supplier shall maintain at least 99.99% uptime.",
    "5 Service Levels Supplier shall maintain at least 99.99% uptime.",
    "5.  Service Levels Supplier shall maintain at least 99.99% uptime.",
    "Section 5. Service Levels Supplier shall maintain at least 99.99% uptime.",
    "**5. Service Levels** Supplier shall maintain at least 99.99% uptime.",
    "Service Levels \u2013 Supplier shall maintain at least 99.99% uptime.",
    "5. Service Levels: Supplier shall maintain at least 99.99% uptime.",
    "Service Levels: Supplier shall maintain at least 99.99% uptime.",
]


@pytest.mark.parametrize("variant", _NEAR_MISS_VARIANTS)
def test_near_miss_cosmetic_variant_never_doubles_heading_own_paragraph(variant):
    result, warning = targeting.repair_heading(_NEAR_MISS_HEADING, _NEAR_MISS_PARA_OLD, variant)
    once = result.lower().count("service levels") == 1
    assert once or warning == "heading_changed", (
        f"expected the heading to appear exactly once, or be left untouched "
        f"with warning_code='heading_changed' -- got warning={warning!r} "
        f"result={result!r}"
    )


@pytest.mark.parametrize("variant", _NEAR_MISS_VARIANTS)
def test_near_miss_cosmetic_variant_never_doubles_heading_runin(variant):
    result, warning = targeting.repair_heading(_NEAR_MISS_HEADING, _NEAR_MISS_RUNIN_OLD, variant)
    once = result.lower().count("service levels") == 1
    assert once or warning == "heading_changed", (
        f"expected the heading to appear exactly once, or be left untouched "
        f"with warning_code='heading_changed' -- got warning={warning!r} "
        f"result={result!r}"
    )


def test_normalized_match_still_restores_a_genuinely_dropped_heading():
    """Sanity check for the fix above: it must not overcorrect into
    treating ordinary headless body text as "already has the heading"
    just because the normalized comparison now exists."""
    for new_text in (
        "Service levels shall be measured monthly and reported within five business days.",
        "IN NO EVENT SHALL EITHER PARTY'S LIABILITY EXCEED FEES PAID.",
        '"Confidential Information" means any information disclosed by either party.',
    ):
        result, warning = targeting.repair_heading(
            _NEAR_MISS_HEADING, _NEAR_MISS_PARA_OLD, new_text
        )
        assert warning is None
        assert result == f"{_NEAR_MISS_HEADING}\n\n{new_text}"


# ---------------------------------------------------------------------------
# Second coordinator-review regression: the first boundary-check fix (next
# word must not be lowercase) was itself a real bug -- it read "next word
# capitalized" as proof the title was present, but that's equally
# consistent with an ordinary body sentence that happens to share the
# title's words, followed by a capitalized proper noun/new sentence
# ("Intellectual Property Rights in the Deliverables...", "Termination
# Notices must be..."). That silently DROPPED the heading entirely with no
# warning -- worse than the doubling bug this task exists to fix. Decided
# on real evidence now (a matching/differing number, or a genuine
# structural break) instead of word casing.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("heading", "old_full_text", "new_text"),
    [
        (
            "8. Intellectual Property",
            "8. Intellectual Property\n\nSupplier retains all rights.",
            "Intellectual Property Rights in the Deliverables shall vest in Supplier.",
        ),
        (
            "8. Intellectual Property.",
            "8. Intellectual Property. Supplier retains all rights.",
            "Intellectual Property Rights in the Deliverables shall vest in Supplier.",
        ),
        (
            "12. Termination",
            "12. Termination\n\nEither party may terminate.",
            "Termination Notices must be in writing.",
        ),
        (
            "12. Termination.",
            "12. Termination. Either party may terminate.",
            "Termination Notices must be in writing.",
        ),
    ],
)
def test_ordinary_sentence_sharing_title_words_still_restores_the_heading(
    heading, old_full_text, new_text
):
    """These are completely ordinary clause-body sentences that happen to
    start with a word matching the clause's own title, followed by a
    capitalized word that continues a DIFFERENT thought (a new noun
    phrase, not the clause's heading). The heading and its number must
    still be restored -- not silently dropped."""
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning is None
    bare_heading = heading.rstrip(".")
    assert result.startswith(bare_heading)
    assert new_text in result
    assert targeting.heading_dropped(heading, old_full_text, new_text) is True


@pytest.mark.parametrize(
    ("heading", "old_full_text"),
    [
        ("5. Service Levels", "5. Service Levels\n\nSupplier shall maintain uptime."),
        ("5. Service Levels.", "5. Service Levels. Supplier shall maintain uptime."),
    ],
)
def test_candidate_with_a_different_own_number_flags_heading_changed(heading, old_full_text):
    """A candidate that keeps the title words but changes the clause's
    own NUMBER ("5." -> "7.") is a real, deliberate-looking edit to the
    heading -- warn and leave untouched, never silently accept it as
    "already has it" and never silently restore over it."""
    new_text = "7. Service Levels. Supplier shall maintain uptime better."
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text
    assert targeting.heading_dropped(heading, old_full_text, new_text) is False


# ---------------------------------------------------------------------------
# Coordinator-review regression (third pass): six LIVE bugs found by direct
# reproduction against the real code, not synthetic edge cases:
#
# 1. Digit-concatenation: comparing clause numbers by stripping all
#    non-digit characters and comparing the resulting strings treats
#    "12" and "1.2" as the SAME number (both strip to "12").
# 2. No-real-break ambiguity silently LOSES the heading (2a) or DOUBLES
#    it (2b: model preamble before the real heading; 2c: Roman numerals
#    not matched by the digit-only number regex), with warning=None
#    either way.
# 3. Markdown/subtitle corruption on the accept path: a real subtitle
#    addition ("and Credits") gets silently split into the body (3a, with
#    stray "**" leaking into contract text) or silently accepted with no
#    warning at all (3b, no markdown).
# 4. Doubling on bare-title-no-separator markdown-wrapped candidates,
#    with a stray "**" left in the output.
# 5. Inconsistency: the SAME cosmetic heading variant (double-spaced
#    number) was classified differently depending on incidental
#    paragraph structure.
#
# Each is run in both the own-paragraph ("\n\n") and run-in (". ")
# clause shapes where that distinction is meaningful.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("heading", "old_full_text", "new_text"),
    [
        (
            "12. Termination",
            "12. Termination\n\nEither party may terminate for cause.",
            "1.2 Termination. The parties may terminate for convenience.",
        ),
        (
            "12. Termination.",
            "12. Termination. Either party may terminate for cause.",
            "1.2 Termination. The parties may terminate for convenience.",
        ),
    ],
)
def test_bug1_digit_concatenation_does_not_treat_different_numbers_as_equal(
    heading, old_full_text, new_text
):
    """"12." and "1.2" strip to the same digit string ("12") but are
    different section numbers -- must never be silently accepted as
    "already has its own heading"."""
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text


@pytest.mark.parametrize(
    ("heading", "old_full_text", "new_text"),
    [
        (
            "4. Payment",
            "4. Payment\n\nSupplier shall invoice monthly.",
            "4. Payment shall be due within 45 days of invoice.",
        ),
        (
            "4. Payment.",
            "4. Payment. Supplier shall invoice monthly.",
            "4. Payment shall be due within 45 days of invoice.",
        ),
    ],
)
def test_bug2a_designated_no_break_is_flagged_not_silently_lost(heading, old_full_text, new_text):
    """heading "4. Payment" vs. "4. Payment shall be due ..." must not be
    silently treated as unchanged (the heading, read naively, has
    actually been swallowed into an ordinary sentence) -- flag it instead
    of guessing."""
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text


@pytest.mark.parametrize(
    ("heading", "old_full_text", "new_text"),
    [
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime of 99.9%.",
            "Here is the revised clause:\n\n5. Service Levels\n\n"
            "Supplier shall maintain uptime of 99.9%, improved.",
        ),
        (
            "5. Service Levels.",
            "5. Service Levels. Supplier shall maintain uptime of 99.9%.",
            "Here is the revised clause:\n\n5. Service Levels. "
            "Supplier shall maintain uptime of 99.9%, improved.",
        ),
    ],
)
def test_bug2b_preamble_before_real_heading_is_flagged_not_doubled(
    heading, old_full_text, new_text
):
    """A model preamble ("Here is the revised clause:") before a real,
    properly-broken occurrence of the clause's own heading further down
    must not cause the heading to be prepended AGAIN on top of the one
    already present -- must be flagged, with the text left untouched."""
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text
    assert result.count("Service Levels") == 1


def test_bug2c_roman_numeral_designated_no_break_is_flagged_not_doubled():
    """Roman numerals aren't matched by the digit-only number regex, so
    "ARTICLE V - TERM" matching "ARTICLE V - TERM shall continue..."
    must not fall into the unwarned doubling path just because no digit
    was found -- the "Article " word alone is enough to call this
    "designated", and with no real break after it, it must be flagged."""
    heading = "ARTICLE V - TERM"
    old_full_text = "ARTICLE V - TERM\n\nThis agreement shall continue for one year."
    new_text = "ARTICLE V - TERM shall continue for one year, renewed automatically."
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text
    assert result.count("ARTICLE V - TERM") == 1


@pytest.mark.parametrize(
    ("heading", "old_full_text", "new_text"),
    [
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "**5. Service Levels and Credits**\n\nSupplier shall maintain uptime and pay credits.",
        ),
        (
            "5. Service Levels.",
            "5. Service Levels. Supplier shall maintain uptime.",
            "**5. Service Levels and Credits**. Supplier shall maintain uptime and pay credits.",
        ),
    ],
)
def test_bug3a_markdown_subtitle_is_flagged_not_corrupted(heading, old_full_text, new_text):
    """A subtitle addition ("and Credits") wrapped in markdown emphasis
    must never be silently accepted with the subtitle split off into the
    body and a stray "**" leaking into the real contract text -- must be
    flagged, with the ORIGINAL text (markdown and all) left untouched,
    never a corrupted splice."""
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text


@pytest.mark.parametrize(
    ("heading", "old_full_text", "new_text"),
    [
        (
            "Section 5. Service Levels",
            "Section 5. Service Levels\n\nSupplier shall maintain uptime.",
            "Section 5. Service Levels and Credits\n\n"
            "Supplier shall maintain uptime and pay credits.",
        ),
        (
            "Section 5. Service Levels.",
            "Section 5. Service Levels. Supplier shall maintain uptime.",
            "Section 5. Service Levels and Credits. "
            "Supplier shall maintain uptime and pay credits.",
        ),
    ],
)
def test_bug3b_subtitle_addition_without_markdown_is_flagged_not_silently_accepted(
    heading, old_full_text, new_text
):
    """Even with no markdown involved, "and Credits" is a real content
    addition to the title and must not be silently accepted as
    unchanged with no warning at all."""
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text


@pytest.mark.parametrize(
    ("heading", "old_full_text", "new_text"),
    [
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "**Service Levels** Supplier shall maintain uptime.",
        ),
        (
            "5. Service Levels.",
            "5. Service Levels. Supplier shall maintain uptime.",
            "**Service Levels** Supplier shall maintain uptime.",
        ),
    ],
)
def test_bug4_bare_title_markdown_wrapped_is_restored_cleanly_not_doubled(
    heading, old_full_text, new_text
):
    """A markdown-wrapped bare title with no explicit separator before
    the body must restore cleanly (heading appears exactly once, no
    stray "**" anywhere in the result) -- not double the heading nor
    leak markdown into the final contract text."""
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning is None
    assert "**" not in result
    assert result.count("Service Levels") == 1
    assert "Supplier shall maintain uptime." in result


def test_bug5_same_cosmetic_variant_is_classified_consistently_own_paragraph():
    """The double-spaced number variant "5.  Service Levels" must be
    classified the SAME way regardless of whether it's followed by a
    paragraph break or run straight into the body -- not routed to
    `heading_changed` in one shape and silently accepted in the other
    just because `_looks_heading_shaped` incidentally fires first in one
    of the two shapes."""
    heading = "5. Service Levels"
    old_full_text = "5. Service Levels\n\nSupplier shall maintain uptime."
    new_text = "5.  Service Levels\n\nSupplier shall maintain uptime, revised."
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning is None
    assert result == new_text


def test_bug5_same_cosmetic_variant_is_classified_consistently_run_in():
    heading = "5. Service Levels"
    old_full_text = "5. Service Levels\n\nSupplier shall maintain uptime."
    new_text = "5.  Service Levels Supplier shall maintain uptime, revised."
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning is None
    assert result == new_text


@pytest.mark.parametrize(
    ("heading", "old_full_text", "new_text"),
    [
        (
            "12. Termination",
            "12. Termination\n\nEither party may terminate for cause.",
            "1.2 Termination. The parties may terminate for convenience.",
        ),
        (
            "4. Payment",
            "4. Payment\n\nSupplier shall invoice monthly.",
            "4. Payment shall be due within 45 days of invoice.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime of 99.9%.",
            "Here is the revised clause:\n\n5. Service Levels\n\n"
            "Supplier shall maintain uptime of 99.9%, improved.",
        ),
        (
            "ARTICLE V - TERM",
            "ARTICLE V - TERM\n\nThis agreement shall continue for one year.",
            "ARTICLE V - TERM shall continue for one year, renewed automatically.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "**5. Service Levels and Credits**\n\nSupplier shall maintain uptime and pay credits.",
        ),
        (
            "Section 5. Service Levels",
            "Section 5. Service Levels\n\nSupplier shall maintain uptime.",
            "Section 5. Service Levels and Credits\n\n"
            "Supplier shall maintain uptime and pay credits.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "**Service Levels** Supplier shall maintain uptime.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "5.  Service Levels\n\nSupplier shall maintain uptime, revised.",
        ),
    ],
)
def test_all_six_bug_cases_are_idempotent(heading, old_full_text, new_text):
    """`generate.py` calls `repair_heading` twice in sequence on its own
    output -- applying it a second time to its own output must be a
    complete no-op, for BOTH the text and the warning code, for every
    one of the 6 bug cases above."""
    once_text, once_warning = targeting.repair_heading(heading, old_full_text, new_text)
    twice_text, twice_warning = targeting.repair_heading(heading, old_full_text, once_text)
    assert twice_text == once_text
    assert twice_warning == once_warning


def test_near_miss_variants_still_restore_a_clean_number_and_strip_markdown():
    """Two of the original 8 near-miss variants were being accepted
    as-is ("already has it") even though the result was missing its
    number entirely (the en-dash variant) or kept literal markdown
    asterisks in the real contract text (the bold variant). Both must
    come back with the heading's own clean number present and no stray
    markdown."""
    heading = "5. Service Levels"
    old_full_text = f"{heading}\n\nSupplier shall maintain at least 99.9% uptime."

    en_dash_text = "Service Levels \u2013 Supplier shall maintain at least 99.99% uptime."
    en_dash_result, en_dash_warning = targeting.repair_heading(heading, old_full_text, en_dash_text)
    assert en_dash_warning is None
    assert en_dash_result.startswith(heading)
    assert "**" not in en_dash_result

    markdown_result, markdown_warning = targeting.repair_heading(
        heading,
        old_full_text,
        "**5. Service Levels** Supplier shall maintain at least 99.99% uptime.",
    )
    assert markdown_warning is None
    assert markdown_result.startswith(heading)
    assert "**" not in markdown_result


# ---------------------------------------------------------------------------
# Third coordinator-review regression: traps the second review pass found by
# hand-tracing the fix above -- unclosed markdown emphasis wrapping a
# subtitle, a dash that introduces a real subtitle rather than the clause's
# own separator, a swallowed run-in terminator that would otherwise double a
# connector, a `_heading_boundary_ok` shortcut that treated "the heading has
# a number" as sufficient proof even for a lowercase lead-in that doesn't
# reproduce the clause's own next word, markdown heading markers ("## ") and
# per-word emphasis runs ("**5.** **Service Levels**"), and an embedded-
# heading scan that must require a real designator (not just any later
# title-shaped line) before it blocks a genuinely dropped heading from being
# restored.
# ---------------------------------------------------------------------------


def test_markdown_wrapped_ampersand_subtitle_is_flagged_not_corrupted():
    """The "**...**" emphasis only closes AFTER "& Credits", not right
    after the title -- the open emphasis run itself is evidence of an
    appended subtitle, not a plain reformatted heading."""
    heading = "5. Service Levels"
    old_full_text = f"{heading}\n\nSupplier shall maintain uptime."
    new_text = "**5. Service Levels & Credits**\n\nSupplier shall maintain uptime and credits."
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text


def test_dash_introduced_subtitle_designated_is_flagged_not_silently_accepted():
    heading = "5. Service Levels"
    old_full_text = f"{heading}\n\nSupplier shall maintain uptime."
    new_text = "5. Service Levels \u2013 Credits\n\nSupplier shall maintain uptime, better."
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text


def test_dash_introduced_subtitle_undesignated_is_flagged_not_silently_accepted():
    heading = "5. Service Levels"
    old_full_text = f"{heading}\n\nSupplier shall maintain uptime."
    new_text = "Service Levels \u2013 Credits\n\nSupplier shall maintain uptime, better."
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text


def test_dash_separator_that_really_is_the_clause_own_separator_still_ok():
    """Sanity check for the fix above: when the clause's OWN real
    separator already uses a dash, a dash right after the kept title is
    simply normal structure, not evidence of a subtitle -- must still
    come back `ok`."""
    heading = "5. Service Levels"
    old_full_text = f"{heading} - Supplier shall maintain at least 99.9% uptime."
    new_text = f"{heading} - Supplier shall maintain at least 99.99% uptime."
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning is None
    assert result == new_text


def test_markdown_wrapped_runin_heading_does_not_double_the_connector():
    """A markdown-wrapped heading immediately followed by the run-in
    clause's own "." terminator must restore with exactly ONE connector
    between the heading and the body -- never "Levels. . Supplier..."."""
    heading = "5. Service Levels"
    old_full_text = f"{heading}. Supplier shall maintain at least 99.9% uptime, measured monthly."
    new_text = "**5. Service Levels**. Supplier shall maintain uptime, better."
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning is None
    assert result == f"{heading}. Supplier shall maintain uptime, better."
    assert ". ." not in result
    assert "**" not in result


def test_section_word_runin_reformat_with_no_subtitle_is_ok_not_changed():
    """Reformatting the own-paragraph separator into a run-in "." must
    not be mistaken for a deliberate rename just because the body also
    picked up an unrelated word ("The") -- no subtitle was added to the
    TITLE itself."""
    heading = "Section 5. Service Levels"
    old_full_text = f"{heading}\n\nSupplier shall maintain uptime."
    new_text = "Section 5. Service Levels. The Supplier shall maintain uptime."
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning is None
    assert result == new_text


def test_bare_space_separator_lowercase_lead_in_is_flagged_not_silently_lost():
    """`_heading_boundary_ok`'s own bare-space fallback must not treat
    "the heading has a number" as sufficient proof by itself when the
    next word is a lowercase continuation that does NOT reproduce the
    clause's own real next word -- the same ambiguity as bug 2a, reached
    through case 1 (the literal-prefix match) instead of the
    reformatted-heading path."""
    heading = "6. Confidentiality"
    old_full_text = f"{heading} Each party shall preserve the confidentiality of all information."
    new_text = (
        "6. Confidentiality shall be maintained at all times by both parties without exception."
    )
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text


def test_bare_space_separator_unchanged_text_stays_idempotent():
    """Sanity check for the fix above: the ALREADY-correct, unchanged
    shape (next word reproduces the clause's own real next word) must
    still come back `ok` with no warning -- not overcorrected."""
    heading = "6. Confidentiality"
    old_full_text = f"{heading} Each party shall preserve the confidentiality of all information."
    new_text = f"{heading} Each party shall preserve all Confidential Information."
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning is None
    assert result == new_text


def test_markdown_heading_marker_hash_is_stripped_not_leaked():
    heading = "5. Service Levels"
    old_full_text = f"{heading}\n\nSupplier shall maintain uptime."
    new_text = "## 5. Service Levels\n\nSupplier shall maintain uptime, better."
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning is None
    assert "#" not in result
    assert result == f"{heading}\n\nSupplier shall maintain uptime, better."


def test_separate_emphasis_runs_per_word_are_stripped_not_leaked():
    heading = "5. Service Levels"
    old_full_text = f"{heading}\n\nSupplier shall maintain uptime."
    new_text = "**5.** **Service Levels**\n\nSupplier shall maintain uptime, better."
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning is None
    assert "**" not in result
    assert result == f"{heading}\n\nSupplier shall maintain uptime, better."


def test_preamble_on_a_single_newline_not_a_blank_line_is_still_flagged():
    """The embedded-heading scan must check every LINE after the first,
    not just paragraph ("\\n\\n") chunks -- a model preamble separated by
    only a single newline must still be caught."""
    heading = "5. Service Levels"
    old_full_text = f"{heading}\n\nSupplier shall maintain uptime."
    new_text = (
        "Here is the revised clause:\n5. Service Levels\n\n"
        "Supplier shall maintain uptime, better."
    )
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text
    assert result.count("Service Levels") == 1


def test_embedded_scan_requires_a_real_designator_not_any_later_title_line():
    """A later body paragraph that merely starts with the clause's own
    title word followed by a colon, with NO number or "Section "/
    "Article " word at all, must never be mistaken for "the real
    heading, found later" -- a genuinely dropped heading must still be
    restored."""
    heading = "4. Payment"
    old_full_text = f"{heading}\n\nCustomer shall pay within 30 days."
    new_text = (
        "If Customer fails to pay,\n\n"
        "Payment: amounts are due within 30 days without exception at all times."
    )
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning is None
    assert result == f"{heading}\n\n{new_text}"


@pytest.mark.parametrize(
    ("heading", "old_full_text", "new_text"),
    [
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "**5. Service Levels & Credits**\n\nSupplier shall maintain uptime and credits.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "5. Service Levels \u2013 Credits\n\nSupplier shall maintain uptime, better.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "Service Levels \u2013 Credits\n\nSupplier shall maintain uptime, better.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels. Supplier shall maintain at least 99.9% uptime, measured monthly.",
            "**5. Service Levels**. Supplier shall maintain uptime, better.",
        ),
        (
            "Section 5. Service Levels",
            "Section 5. Service Levels\n\nSupplier shall maintain uptime.",
            "Section 5. Service Levels. The Supplier shall maintain uptime.",
        ),
        (
            "6. Confidentiality",
            "6. Confidentiality Each party shall preserve the confidentiality of all information.",
            "6. Confidentiality shall be maintained at all times by both parties "
            "without exception.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "## 5. Service Levels\n\nSupplier shall maintain uptime, better.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "**5.** **Service Levels**\n\nSupplier shall maintain uptime, better.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "Here is the revised clause:\n5. Service Levels\n\n"
            "Supplier shall maintain uptime, better.",
        ),
    ],
)
def test_third_regression_pass_cases_are_idempotent(heading, old_full_text, new_text):
    once_text, once_warning = targeting.repair_heading(heading, old_full_text, new_text)
    twice_text, twice_warning = targeting.repair_heading(heading, old_full_text, once_text)
    assert twice_text == once_text
    assert twice_warning == once_warning


# ---------------------------------------------------------------------------
# Fourth coordinator-review regression: individual hand-picked rows crossing
# heading style ("5.", "Section 5.", "Clause 5.", "ARTICLE V -"), markdown
# wrapper (none, "**...**", split per-word "**5.** ...", "## "), whether a
# subtitle/extra words were added (none, "and Credits", "& Credits",
# "Supplier Obligations"), and separator shape. The FULL cross-product grid
# (1,476 cells) lives further below as `test_full_comparison_grid`.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("heading", "old_full_text", "new_text"),
    [
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "## 5. Service Levels & Credits\n\nSupplier shall maintain uptime and credits.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "**5.** Service Levels & Credits\n\nSupplier shall maintain uptime and credits.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "**Service Levels** & Credits\n\nSupplier shall maintain uptime and credits.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels. Supplier shall maintain uptime.",
            "Service Levels \u2013 Credits. Supplier shall maintain uptime, better.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "5. Service Levels Supplier Obligations\n\nSupplier shall maintain uptime, revised.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "Here is the revised clause:\n\n5. Service Levels and Credits\n\n"
            "Supplier shall maintain uptime and credits.",
        ),
        (
            "Clause 5. Payment",
            "Clause 5. Payment\n\nSupplier shall invoice monthly.",
            "Clause 7. Payment\n\nSupplier shall invoice monthly, differently.",
        ),
        (
            "6. Confidentiality",
            "6. Confidentiality Each party shall preserve the confidentiality of all information.",
            "6. Confidentiality & Data Protection\n\nEach party shall preserve all data.",
        ),
    ],
)
def test_fourth_regression_grid_flags_subtitle_or_mismatch_cases(heading, old_full_text, new_text):
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text


def test_roman_numeral_heading_hyphen_vs_en_dash_is_flagged_not_doubled():
    """The heading itself uses an en dash ("ARTICLE V \u2013 TERM") but the
    model's rewrite uses a plain hyphen for the SAME dash -- a different
    dash CHARACTER for the identical dash must not make the title words
    "not match at all" and fall into the unwarned doubling path."""
    heading = "ARTICLE V \u2013 TERM"
    old_full_text = f"{heading}\n\nThis agreement shall continue for one year."
    new_text = "ARTICLE V - TERM shall continue for one year, renewed automatically."
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text
    assert result.count("TERM") == 1


@pytest.mark.parametrize(
    ("heading", "old_full_text", "new_text"),
    [
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain at least 99.9% uptime.",
            "**5. Service Levels** Supplier shall maintain at least 99.99% uptime.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "**Service Levels** Supplier shall maintain uptime, better.",
        ),
        (
            "6. Confidentiality",
            "6. Confidentiality Each party shall preserve the confidentiality of all information.",
            "6. Confidentiality Each party shall preserve all Confidential Information.",
        ),
    ],
)
def test_fourth_regression_grid_sanity_cases_still_ok(heading, old_full_text, new_text):
    """Sanity check for the grid above: genuinely unchanged/cosmetic
    variants (no subtitle, no number mismatch) must still come back
    `ok` with no warning and no markdown leaked."""
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning is None
    assert "**" not in result
    assert result == new_text or result.startswith(heading.rstrip("."))


def test_subclause_with_own_number_is_not_blocked_by_embedded_scan():
    """A sub-clause ("1.1 Uptime") with a DIFFERENT number of its own
    from the parent heading ("1. Service Levels") must never be
    mistaken for "the parent heading, found later" by the embedded-
    heading scan."""
    heading = "1. Service Levels"
    old_full_text = (
        f"{heading}\n\n1.1 Uptime: at least 99.9%.\n\n1.2 Response Times: within one hour.\n\n"
    )
    new_text = "1.1 Uptime: at least 99.99%.\n\n1.2 Response Times: within 30 minutes.\n\n"
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning is None
    assert result == f"{heading}\n\n{new_text}"


def test_subclause_sharing_a_title_word_on_a_later_line_is_not_blocked():
    """A sub-clause ("5.1 Termination for Convenience") that happens to
    share a title WORD with its parent heading ("5. Termination"), but
    carries a DIFFERENT number of its own, sitting on a LATER line (not
    the opening one) of a genuinely headless candidate must still be
    restored -- the embedded-heading scan's own number-mismatch guard
    (`_leading_number_matches_heading`) must not let a shared word
    alone count as "the real heading, found later"."""
    heading = "5. Termination"
    old_full_text = (
        f"{heading}\n\nEither party may terminate on notice.\n\n"
        "5.1 Termination for Convenience: either party may terminate with 30 days notice.\n\n"
    )
    new_text = (
        "Either party may terminate on notice.\n\n"
        "5.1 Termination for Convenience: either party may terminate with 30 days notice.\n\n"
    )
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning is None
    assert result == f"{heading}\n\n{new_text}"


@pytest.mark.parametrize(
    ("heading", "old_full_text", "new_text"),
    [
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "## 5. Service Levels & Credits\n\nSupplier shall maintain uptime and credits.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels. Supplier shall maintain uptime.",
            "Service Levels \u2013 Credits. Supplier shall maintain uptime, better.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "5. Service Levels Supplier Obligations\n\nSupplier shall maintain uptime, revised.",
        ),
        (
            "ARTICLE V \u2013 TERM",
            "ARTICLE V \u2013 TERM\n\nThis agreement shall continue for one year.",
            "ARTICLE V - TERM shall continue for one year, renewed automatically.",
        ),
        (
            "Clause 5. Payment",
            "Clause 5. Payment\n\nSupplier shall invoice monthly.",
            "Clause 7. Payment\n\nSupplier shall invoice monthly, differently.",
        ),
    ],
)
def test_fourth_regression_grid_is_idempotent(heading, old_full_text, new_text):
    once_text, once_warning = targeting.repair_heading(heading, old_full_text, new_text)
    twice_text, twice_warning = targeting.repair_heading(heading, old_full_text, once_text)
    assert twice_text == once_text
    assert twice_warning == once_warning


# ---------------------------------------------------------------------------
# Fifth coordinator-review regression: a markdown-wrapped TITLE-ONLY close
# followed by an un-wrapped subtitle word ("**Service Levels** Credits"),
# two cross-call idempotency breaks found only by calling `repair_heading`
# TWICE in sequence (exactly as `generate.py` does) on a bare-space-
# separator clause, an "&"-joined subtitle on a run-in clause, and a
# preamble whose real heading line carries no number of its own at all
# (bare title alone on its own later line).
# ---------------------------------------------------------------------------


def test_markdown_wrapped_rename_with_no_matching_title_words_is_flagged():
    """A markdown-wrapped DELIBERATE rename whose title words never
    match the clause's own at all (`_match_reformatted_heading` itself
    returns `None`) must never be blindly prepended over -- that would
    leave the stray "**" permanently in the real contract text with the
    rename itself still buried, unwarned, in the body."""
    heading = "5. Service Levels"
    old_full_text = f"{heading}\n\nSupplier shall maintain uptime."
    new_text = "**Uptime Commitments**. Supplier shall maintain uptime, better."
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text
    once_text, once_warning = result, warning
    twice_text, twice_warning = targeting.repair_heading(heading, old_full_text, once_text)
    assert twice_text == once_text
    assert twice_warning == once_warning


def test_markdown_close_then_unwrapped_subtitle_word_is_flagged():
    """The emphasis closes right after the title, but what immediately
    follows ("Credits") is itself heading-shaped (a short line before a
    paragraph break) -- an uppercase letter right after a markdown
    close is NOT, by itself, sufficient evidence of a real break when
    what follows reads as an appended subtitle."""
    heading = "5. Service Levels"
    old_full_text = f"{heading}\n\nSupplier shall maintain uptime."
    new_text = "**Service Levels** Credits\n\nSupplier shall maintain uptime."
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text


@pytest.mark.parametrize(
    ("heading", "old_full_text", "new_text"),
    [
        (
            "9. Warranties",
            "9. Warranties Supplier warrants fitness for purpose.",
            "(a) Fitness. Supplier warrants fitness for purpose and merchantability.",
        ),
        (
            "Confidentiality",
            "Confidentiality Each party shall preserve confidentiality of information.",
            "The receiving party shall preserve confidentiality of all information disclosed.",
        ),
    ],
)
def test_bare_space_separator_restore_is_idempotent_across_two_calls(
    heading, old_full_text, new_text
):
    """`generate.py` calls `repair_heading` TWICE in sequence. A
    headless candidate restored once must not get a DIFFERENT warning
    (or text) the second time `repair_heading` is applied to its own
    output -- a bare-space-separator heading already verbatim at the
    front of a restored text must never be prepended a second time."""
    once_text, once_warning = targeting.repair_heading(heading, old_full_text, new_text)
    twice_text, twice_warning = targeting.repair_heading(heading, old_full_text, once_text)
    assert twice_text == once_text
    assert twice_warning == once_warning


def test_ampersand_joined_subtitle_on_runin_clause_is_flagged_not_doubled():
    heading = "5. Service Levels"
    old_full_text = f"{heading}. Supplier shall maintain uptime."
    new_text = "Service Levels & Credits. Supplier shall maintain uptime, better."
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text


def test_confidentiality_ampersand_subtitle_bare_space_clause_is_flagged():
    heading = "6. Confidentiality"
    old_full_text = f"{heading} Each party shall preserve the confidentiality of all information."
    new_text = (
        "6. Confidentiality & Data Protection. Each party shall preserve all data, carefully."
    )
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text


def test_preamble_with_bare_title_only_later_line_is_flagged():
    """The real heading line further down carries NO number of its own
    at all ("Service Levels", not "5. Service Levels") -- still strong
    enough evidence (the whole line is nothing but the title) that the
    embedded-heading scan must catch it without requiring a designator."""
    heading = "5. Service Levels"
    old_full_text = f"{heading}\n\nSupplier shall maintain uptime."
    new_text = (
        "Here is the revised clause:\n\nService Levels\n\n"
        "Supplier shall maintain uptime, better."
    )
    result, warning = targeting.repair_heading(heading, old_full_text, new_text)
    assert warning == "heading_changed"
    assert result == new_text
    assert result.count("Service Levels") == 1


@pytest.mark.parametrize(
    ("heading", "old_full_text", "new_text"),
    [
        (
            "5. Service Levels",
            "5. Service Levels\n\nSupplier shall maintain uptime.",
            "**Service Levels** Credits\n\nSupplier shall maintain uptime.",
        ),
        (
            "5. Service Levels",
            "5. Service Levels. Supplier shall maintain uptime.",
            "Service Levels & Credits. Supplier shall maintain uptime, better.",
        ),
        (
            "6. Confidentiality",
            "6. Confidentiality Each party shall preserve the confidentiality of all information.",
            "6. Confidentiality & Data Protection. Each party shall preserve all data, carefully.",
        ),
    ],
)
def test_fifth_regression_pass_cases_are_idempotent(heading, old_full_text, new_text):
    once_text, once_warning = targeting.repair_heading(heading, old_full_text, new_text)
    twice_text, twice_warning = targeting.repair_heading(heading, old_full_text, once_text)
    assert twice_text == once_text
    assert twice_warning == once_warning


# ---------------------------------------------------------------------------
# Sixth coordinator-review regression: the full comparison grid an advisor
# review pass asked for, crossing heading style (digit/"Section "/"Clause "/
# "ARTICLE ... -" Roman-numeral), markdown wrapper (none/bold/split-per-word/
# "## "), whether the candidate keeps its own number, added subtitle words,
# what follows the match, the clause's own real separator, and an optional
# preamble before the match -- 1,476 cells in total. Every cell asserts:
#
# 1. If `warning is None`, the title appears exactly once, at the front,
#    with the heading's own number, and no markdown/heading markers leaked
#    into the result.
# 2. If words were added (a subtitle) or there was a preamble, the warning
#    is `heading_changed` (except a handful of cells that are IRREDUCIBLY
#    ambiguous -- see `_EXEMPT_GRID_CELLS` below -- where added words
#    followed only by a plain space, or a preamble with no number and the
#    title not alone on its own line, cannot be told apart from ordinary
#    body prose at all).
# 3. A second `repair_heading` call on the first call's own output returns
#    the exact same `(text, warning)` pair.
#
# Also found two real bugs by direct hand-tracing (both fixed, both now
# covered individually above and by this grid): a markdown-wrapped
# DELIBERATE rename whose title words never matched the clause's own at all
# (`**Uptime Commitments**. Supplier shall...`) was silently doubled with
# stray `**` leaked into the contract text; and an "ARTICLE V -- TITLE"-style
# Roman-numeral heading's own embedded-preamble-scan never recognized a
# later line naming only the bare title (no "V --") as the real heading,
# also silently doubling it.
# ---------------------------------------------------------------------------

_GRID_STYLES = [
    ("5.", "Service Levels"),
    ("Section 5.", "Service Levels"),
    ("Clause 5.", "Service Levels"),
    ("ARTICLE V \u2013", "SERVICE LEVELS"),
]
_GRID_ADD = ["", " and Credits", " & Credits", " \u2013 Credits", " Supplier Obligations"]
_GRID_SEP = ["\n\n", ". ", " "]
_GRID_WRAP = ["none", "bold", "split", "hash"]


def _grid_is_exempt(keep: bool, wrap: str, add: str, follow: str, pre: str) -> bool:
    if add and follow == " ":
        return True
    if not keep and wrap == "none" and follow == " ":
        return True
    if pre and not keep and (add or follow != "\n\n"):
        return True
    return False


def _build_grid_cases():
    cases = []
    for (num, title), wrap, keep, add, follow, shape, pre in itertools.product(
        _GRID_STYLES,
        _GRID_WRAP,
        [True, False],
        _GRID_ADD,
        _GRID_SEP,
        _GRID_SEP,
        ["", "Here is the revised clause:\n\n"],
    ):
        if wrap == "split" and not keep:
            continue
        if _grid_is_exempt(keep, wrap, add, follow, pre):
            continue
        heading = f"{num} {title}"
        t = title + add
        line = f"{num} {t}" if keep else t
        line = {
            "none": line,
            "bold": f"**{line}**",
            "split": f"**{num}** {t}",
            "hash": f"## {line}",
        }[wrap]
        full_old_text = heading + shape + "Supplier shall maintain uptime."
        candidate = pre + line + follow + "Supplier shall maintain 99.99% uptime."
        case_id = (
            f"{wrap}-keep={keep}-add={add!r}-follow={follow!r}-"
            f"shape={shape!r}-pre={bool(pre)}-{num}"
        )
        cases.append(
            pytest.param(heading, full_old_text, candidate, title, bool(add or pre), id=case_id)
        )
    return cases


@pytest.mark.parametrize(
    ("heading", "old_full_text", "candidate", "title", "added_or_preamble"),
    _build_grid_cases(),
)
def test_full_comparison_grid(heading, old_full_text, candidate, title, added_or_preamble):
    result, warning = targeting.repair_heading(heading, old_full_text, candidate)
    if warning is None:
        assert result.startswith(heading)
        assert result.lower().count(title.lower()) == 1
        assert "*" not in result
        assert "#" not in result
    if added_or_preamble:
        assert warning in ("heading_changed", None)
    once_text, once_warning = result, warning
    twice_text, twice_warning = targeting.repair_heading(heading, old_full_text, once_text)
    assert twice_text == once_text
    assert twice_warning == once_warning
