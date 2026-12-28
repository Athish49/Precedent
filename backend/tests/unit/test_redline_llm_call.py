"""Tests for T-047 S3 main LLM call — generate_redline."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

from app.core.llm.schemas.redline import AlternativeProposal, RedlineOut
from app.schemas.analysis import FlagDTO
from app.schemas.playbook import RulePositionResponse
from app.services.redline import llm_call as llm_call_module
from app.services.redline.llm_call import generate_redline
from tests.fake_llm import FakeLLMGateway

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _flag(
    flag_type: str = "high_risk",
    severity: str = "high",
    detail: dict | None = None,
    char_start: int | None = None,
    char_end: int | None = None,
    parameter_values: dict | None = None,
) -> FlagDTO:
    return FlagDTO(
        id=uuid.uuid4(),
        contract_id=uuid.uuid4(),
        clause_id=uuid.uuid4(),
        flag_type=flag_type,
        severity=severity,
        source="llm",
        char_start=char_start,
        char_end=char_end,
        detail=(
            {"reason": "Uncapped liability creates significant exposure."}
            if detail is None
            else detail
        ),
        matched_rule_id=None,
        created_at=datetime.now(UTC),
        parameter_values=parameter_values,
    )


def _param(
    key: str,
    label: str,
    unit: str | None = None,
    green_limit: object = None,
    yellow_limit: object = None,
    preferred_value: object = None,
    allowed_values: list | None = None,
    context_overrides: list | None = None,
) -> SimpleNamespace:
    """A stand-in ``RuleParameterResponse`` — ``effective_limits``/
    ``_effective_limits_line`` only read attributes via ``getattr``/plain
    attribute access, so a duck-typed ``SimpleNamespace`` is enough; no
    need to satisfy every required field of the real pydantic model."""
    return SimpleNamespace(
        key=key,
        label=label,
        unit=unit,
        green_limit=green_limit,
        yellow_limit=yellow_limit,
        preferred_value=preferred_value,
        allowed_values=allowed_values,
        context_overrides=context_overrides,
    )


def _rule(
    position_summary: str | None = None,
    parameters: list | None = None,
) -> SimpleNamespace:
    """A stand-in ``ResolvedRule`` — same duck-typing rationale as `_param`."""
    return SimpleNamespace(position_summary=position_summary, parameters=parameters or [])


def _canned_redline(
    replacement_text: str = "Vendor's liability shall not exceed fees paid in the prior 12 months.",
) -> RedlineOut:
    return RedlineOut(
        replacement_text=replacement_text,
        alternatives=[
            AlternativeProposal(
                label="Option A — Mutual Cap",
                text="Each party's liability is capped at 12-month fees.",
            ),
            AlternativeProposal(
                label="Option B — No Cap, Mutual",
                text="Neither party shall be liable for consequential damages.",
            ),
        ],
        explanation=(
            "The original clause exposed the vendor to unlimited liability. "
            "The revision caps damages at 12-month fees."
        ),
        counterparty_comment=(
            "We propose capping liability at 12-month fees, "
            "consistent with industry standard SaaS terms."
        ),
    )


def _make_fake(redline: RedlineOut | None = None) -> FakeLLMGateway:
    return FakeLLMGateway(structured_responses={"redline_generate": redline or _canned_redline()})


def _position(
    rung: int = 1,
    label: str = "Fallback 1: 18-month cap",
    language: str = "Liability shall not exceed 18 months of Fees.",
    zone: str = "yellow",
) -> RulePositionResponse:
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    return RulePositionResponse(
        id=uuid.uuid4(),
        rule_id=uuid.uuid4(),
        kind="fallback",
        rung=rung,
        label=label,
        language=language,
        summary=None,
        zone=zone,
        approver_role_id=None,
        conditions=None,
        give_get=None,
        internal_note=None,
        created_at=now,
        updated_at=now,
    )


# ---------------------------------------------------------------------------
# Return type and basic contract
# ---------------------------------------------------------------------------


def test_generate_redline_returns_redline_out() -> None:
    fake = _make_fake()
    with patch.object(llm_call_module, "gateway", fake):
        result = generate_redline(
            clause_text="Vendor shall be liable for all damages, direct or indirect.",
            flag=_flag(),
            preferred_language="Liability shall not exceed fees paid in prior 12 months.",
            nms_context="Historical acceptance rate: 80%. Apply balanced revisions.",
            stance_mode="balanced",
        )
    assert isinstance(result, RedlineOut)


def test_generate_redline_returns_replacement_text() -> None:
    expected = "Liability is capped at 12-month fees."
    fake = _make_fake(_canned_redline(replacement_text=expected))
    with patch.object(llm_call_module, "gateway", fake):
        result = generate_redline(
            clause_text="Vendor liable for all damages.",
            flag=_flag(),
            preferred_language=None,
            nms_context="No prior history. Apply light-touch revisions.",
            stance_mode="light",
        )
    assert result.replacement_text == expected


def test_generate_redline_alternatives_are_list_of_proposals() -> None:
    fake = _make_fake()
    with patch.object(llm_call_module, "gateway", fake):
        result = generate_redline("text", _flag(), None, "no history", "firm")
    assert isinstance(result.alternatives, list)
    assert all(isinstance(a, AlternativeProposal) for a in result.alternatives)


def test_generate_redline_has_explanation_and_comment() -> None:
    fake = _make_fake()
    with patch.object(llm_call_module, "gateway", fake):
        result = generate_redline("text", _flag(), None, "no history", "balanced")
    assert isinstance(result.explanation, str) and result.explanation
    assert isinstance(result.counterparty_comment, str) and result.counterparty_comment


# ---------------------------------------------------------------------------
# Gateway call discipline
# ---------------------------------------------------------------------------


def test_generate_redline_calls_gateway_exactly_once() -> None:
    fake = _make_fake()
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(), None, "ctx", "balanced")
    assert len(fake.calls) == 1
    assert fake.calls[0]["method"] == "call_structured"


def test_generate_redline_uses_correct_task_name() -> None:
    fake = _make_fake()
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(), None, "ctx", "balanced")
    assert fake.calls[0]["task"] == "redline_generate"


def test_generate_redline_system_prompt_in_messages() -> None:
    """The system prompt must appear in messages — not silently dropped."""
    captured: list[list[dict]] = []

    class _CapturingFake(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _CapturingFake(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(), "Preferred lang.", "ctx", "firm")

    assert captured, "gateway was not called"
    messages = captured[0]
    system_msgs = [m for m in messages if m.get("role") == "system"]
    assert system_msgs, "system message must be present in messages"
    assert system_msgs[0]["content"].strip(), "system message content must not be empty"


def test_generate_redline_cache_prefix_set() -> None:
    """cache_prefix must be truthy so the gateway wraps the system block with cache_control."""
    captured_prefix: list[str | None] = []

    class _PrefixCapture(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured_prefix.append(cache_prefix)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _PrefixCapture(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(), None, "ctx", "light")

    assert captured_prefix and captured_prefix[0], "cache_prefix must be truthy"


# ---------------------------------------------------------------------------
# User message content
# ---------------------------------------------------------------------------


def test_user_message_contains_clause_text() -> None:
    clause = "The vendor shall indemnify all parties for any damages whatsoever."
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline(clause, _flag(), None, "ctx", "balanced")

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    assert any(clause in m["content"] for m in user_msgs)


def test_user_message_contains_stance_mode() -> None:
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(), None, "ctx", "firm")

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    assert any("firm" in m["content"] for m in user_msgs)


def test_user_message_contains_preferred_language() -> None:
    pref = "Liability shall not exceed fees paid in the prior twelve months."
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(), pref, "ctx", "balanced")

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    assert any(pref in m["content"] for m in user_msgs)


def test_user_message_contains_nms_context() -> None:
    ctx = "Historical acceptance rate: 60%. Maintain firm position."
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(), None, ctx, "firm")

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    assert any(ctx in m["content"] for m in user_msgs)


def test_user_message_none_preferred_language_gracefully_handled() -> None:
    """None preferred_language should not raise and should produce a coherent message."""
    fake = _make_fake()
    with patch.object(llm_call_module, "gateway", fake):
        result = generate_redline("text", _flag(), None, "ctx", "light")
    assert isinstance(result, RedlineOut)


def test_flag_detail_reason_in_user_message() -> None:
    """Task 3.6 / N1: the real key S2 writes (`detail["reason"]`), not the
    `explanation`/`detail` keys S2 never writes."""
    detail = {"reason": "Unlimited indemnification scope."}
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(detail=detail), None, "ctx", "balanced")

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    assert any("Unlimited indemnification scope." in m["content"] for m in user_msgs)


def test_no_detail_recorded_fallback_when_reason_missing() -> None:
    """When `detail` has no `reason` key (and nothing else useful), the
    message says so explicitly rather than falling back to `str(flag.detail)`
    (plan N1: never a dict dump with UUIDs)."""
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(detail={}), None, "ctx", "balanced")

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "no detail recorded" in content


def test_user_message_never_contains_raw_dict_dump_or_uuid() -> None:
    """Regression for the bug this task fixes: `str(flag.detail)` used to
    leak a Python dict repr (braces/quotes) with UUIDs straight into the
    prompt. A `detail` carrying a UUID-bearing sub-dict and no `reason` key
    must never surface that dict's textual form."""
    rule_id = uuid.uuid4()
    detail = {"matched_rule_id": str(rule_id), "nested": {"id": str(uuid.uuid4())}}
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(detail=detail), None, "ctx", "balanced")

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert str(rule_id) not in content
    assert "{" not in content and "'" not in content
    assert "no detail recorded" in content


def test_reason_and_judgment_note_both_shown_when_present() -> None:
    detail = {"reason": "Cap term exceeds the yellow limit.", "judgment_note": "Escalate to legal."}
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(detail=detail), None, "ctx", "balanced")

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "Cap term exceeds the yellow limit." in content
    assert "Escalate to legal." in content


def test_rule_position_summary_in_user_message() -> None:
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    rule = _rule(position_summary="We require a mutual liability cap of 12 months' fees.")
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(), None, "ctx", "balanced", rule=rule)

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "We require a mutual liability cap of 12 months' fees." in content


def test_verified_quote_sliced_from_clause_text_via_offsets() -> None:
    """flag.char_start/char_end are contract-level offsets; clause_char_start
    rebases them back onto clause_text (task 2.1's offset rebase)."""
    clause_text = "The Cap Term shall be thirty-six (36) months from execution."
    quote = "thirty-six (36) months"
    clause_char_start = 1000
    start = clause_text.index(quote)
    flag = _flag(
        char_start=clause_char_start + start,
        char_end=clause_char_start + start + len(quote),
    )
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline(
            clause_text, flag, None, "ctx", "balanced", clause_char_start=clause_char_start
        )

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert quote in content


def test_no_verified_quote_section_when_offsets_missing() -> None:
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(), None, "ctx", "balanced")

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "Verified quote" not in content


def test_effective_limits_line_in_user_message() -> None:
    """The effective-limits line (plan N1's example): counterparty value,
    preferred value, and the green/yellow thresholds, all for the extracted
    parameter -- from `evaluator.effective_limits`, not reimplemented."""
    param = _param(
        key="cap_term_months",
        label="Cap term",
        unit="months",
        green_limit=12,
        yellow_limit=24,
        preferred_value=12,
    )
    rule = _rule(parameters=[param])
    flag = _flag(parameter_values={"cap_term_months": 36})
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", flag, None, "ctx", "balanced", rule=rule, context={})

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "counterparty 36 months" in content
    assert "preferred 12" in content
    assert "green" in content and "12" in content
    assert "yellow" in content and "24" in content


def test_effective_limits_line_applies_context_override() -> None:
    """A context_overrides entry whose `when` matches *context* changes the
    limits shown — proves `evaluator.effective_limits` (U5/8.1's public
    alias) is actually being called, not the base parameter fields."""
    param = _param(
        key="cap_term_months",
        label="Cap term",
        unit="months",
        green_limit=12,
        yellow_limit=24,
        preferred_value=12,
        context_overrides=[
            {"when": {"deal_size": "enterprise"}, "green_limit": 18, "yellow_limit": 36}
        ],
    )
    rule = _rule(parameters=[param])
    flag = _flag(parameter_values={"cap_term_months": 36})
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline(
            "text", flag, None, "ctx", "balanced", rule=rule, context={"deal_size": "enterprise"}
        )

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "green ≤ 18" in content
    assert "yellow ≤ 36" in content


def test_no_effective_limits_line_when_no_parameter_values() -> None:
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    rule = _rule(parameters=[_param(key="cap_term_months", label="Cap term")])
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(), None, "ctx", "balanced", rule=rule)

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "Effective limits" not in content


# ---------------------------------------------------------------------------
# fallback_positions (task 4.6 item 1): alternatives come from the
# playbook's own fallback rungs, in rung order, never invented.
# ---------------------------------------------------------------------------


def test_fallback_positions_listed_in_prompt_in_rung_order() -> None:
    f1 = _position(rung=1, label="Fallback 1: 18-month cap")
    f2 = _position(rung=2, label="Fallback 2: 24-month cap")
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(
        structured_responses={
            "redline_generate": RedlineOut(
                replacement_text="Preferred text.",
                alternatives=[
                    AlternativeProposal(label="A", text="18-month version."),
                    AlternativeProposal(label="B", text="24-month version."),
                ],
                explanation="Explanation.",
                counterparty_comment="Comment.",
            )
        }
    )
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(), "Preferred lang.", "ctx", "firm", [f1, f2])

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "Fallback 1: 18-month cap" in content
    assert "Fallback 2: 24-month cap" in content
    # Rung order preserved in the prompt text.
    assert content.index("Fallback 1") < content.index("Fallback 2")


def test_fallback_positions_reconciled_onto_returned_alternatives() -> None:
    f1 = _position(rung=1, label="Fallback 1")
    f2 = _position(rung=2, label="Fallback 2")

    fake = _make_fake(
        RedlineOut(
            replacement_text="Preferred text.",
            alternatives=[
                AlternativeProposal(label="A", text="Model wording for rung 1."),
                AlternativeProposal(label="B", text="Model wording for rung 2."),
            ],
            explanation="Explanation.",
            counterparty_comment="Comment.",
        )
    )
    with patch.object(llm_call_module, "gateway", fake):
        result = generate_redline("text", _flag(), None, "ctx", "balanced", [f1, f2])

    assert [a.position_id for a in result.alternatives] == [f1.id, f2.id]
    assert [a.rung for a in result.alternatives] == [1, 2]
    assert result.alternatives[0].text == "Model wording for rung 1."


def test_no_fallback_positions_alternatives_get_sequential_rungs() -> None:
    """Free-form path (no rule matched): alternatives still get a rung
    number (so toggle_fallback has something to step through), but no
    position_id since no real playbook position backs them."""
    fake = _make_fake()
    with patch.object(llm_call_module, "gateway", fake):
        result = generate_redline("text", _flag(), None, "ctx", "balanced")

    assert [a.rung for a in result.alternatives] == [1, 2]
    assert all(a.position_id is None for a in result.alternatives)


# ---------------------------------------------------------------------------
# hold_reason (plan §B2 C1): hold the preferred position, produce no
# alternatives — distinct from the free-form "no rule matched" path above.
# ---------------------------------------------------------------------------


def test_hold_reason_result_has_no_alternatives_even_if_model_invents_some() -> None:
    """The model is instructed not to invent alternatives, but even if the
    fake gateway hands back some anyway, hold_reason forces an empty list."""
    fake = _make_fake(_canned_redline())  # _canned_redline() has 2 alternatives
    with patch.object(llm_call_module, "gateway", fake):
        result = generate_redline(
            "text", _flag(), "Preferred lang.", "ctx", "firm", hold_reason="non_negotiable"
        )
    assert result.alternatives == []


def test_hold_reason_user_message_has_hold_section_not_fallback_section() -> None:
    f1 = _position(rung=1, label="Fallback 1")
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        # fallback_positions is passed but must be ignored once hold_reason is set.
        generate_redline(
            "text",
            _flag(),
            "Preferred lang.",
            "ctx",
            "firm",
            [f1],
            hold_reason="no_offerable_rung",
        )

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "Hold the preferred position" in content
    assert "Allowed fallback positions" not in content


def test_hold_reason_no_offerable_rung_text_in_user_message() -> None:
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline(
            "text", _flag(), "Preferred lang.", "ctx", "firm", hold_reason="no_offerable_rung"
        )

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "no further concession is available" in content


def test_no_hold_reason_regression_still_free_form_when_no_fallbacks() -> None:
    """Regression: with hold_reason omitted (default None) and no fallback
    positions, the free-form path is unaffected — no hold section appears."""
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        result = generate_redline("text", _flag(), None, "ctx", "balanced")

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "Hold the preferred position" not in content
    assert [a.rung for a in result.alternatives] == [1, 2]


# ---------------------------------------------------------------------------
# Task 3.12 / P2-F: the model is asked for RedlineLLMOut, whose alternatives
# are AlternativeOut (label/text only) -- never AlternativeProposal, which
# carries position_id/rung. reconcile_alternatives (unit-tested separately
# in test_ladder.py) is what stamps those back on afterwards.
# ---------------------------------------------------------------------------


def test_generate_redline_requests_the_model_facing_schema() -> None:
    """The gateway is called with ``RedlineLLMOut`` as ``response_model``,
    not the internal ``RedlineOut`` -- this is the schema that actually
    gets turned into the Anthropic API's ``output_format``/JSON schema."""
    from app.core.llm.schemas.redline import RedlineLLMOut

    fake = _make_fake()
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(), None, "ctx", "balanced")

    assert len(fake.calls) == 1
    # FakeLLMGateway doesn't record response_model on its call log, so
    # patch call_structured directly to capture the positional argument.
    captured_model: list[type] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured_model.append(response_model)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake2 = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake2):
        generate_redline("text", _flag(), None, "ctx", "balanced")

    assert captured_model == [RedlineLLMOut]


def test_model_facing_schema_has_no_position_id_or_rung() -> None:
    """The JSON schema sent to the LLM for the alternatives list must not
    expose ``position_id``/``rung`` anywhere -- there is nothing in the
    wire schema for the model to invent or misassign a playbook position
    through."""
    from app.core.llm.schemas.redline import RedlineLLMOut

    schema = RedlineLLMOut.model_json_schema()
    alt_schema = schema["$defs"]["AlternativeOut"]["properties"]
    assert set(alt_schema) == {"label", "text"}
    assert "position_id" not in alt_schema
    assert "rung" not in alt_schema


def test_generate_redline_returned_alternatives_are_still_alternativeproposal() -> None:
    """Even though the model is asked for AlternativeOut, generate_redline's
    own return value keeps the internal AlternativeProposal type (with
    position_id/rung) -- callers (persist.py, ladder reconciliation
    elsewhere) are unaffected by the model-facing schema split."""
    f1 = _position(rung=1, label="Fallback 1")
    fake = _make_fake(
        RedlineOut(
            replacement_text="Preferred text.",
            alternatives=[AlternativeProposal(label="A", text="Wording for rung 1.")],
            explanation="Explanation.",
            counterparty_comment="Comment.",
        )
    )
    with patch.object(llm_call_module, "gateway", fake):
        result = generate_redline("text", _flag(), None, "ctx", "balanced", [f1])

    assert all(isinstance(a, AlternativeProposal) for a in result.alternatives)
    assert result.alternatives[0].position_id == f1.id
    assert result.alternatives[0].rung == 1


# ---------------------------------------------------------------------------
# Task 5.3 / N2 (sending terms) + N3: defined terms and the party role
# mapping are sent to the model in the prompt -- never substituted in code.
# ---------------------------------------------------------------------------


def test_defined_terms_in_user_message() -> None:
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline(
            "text", _flag(), None, "ctx", "balanced", defined_terms=["Confidential Information"]
        )

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "Confidential Information" in content
    assert "Defined terms" in content


def test_no_defined_terms_section_when_none_given() -> None:
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(), None, "ctx", "balanced")

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "Defined terms" not in content


def test_party_role_mapping_lines_in_user_message() -> None:
    """Plan's own example shape: "<playbook word> (playbook) = <this
    contract's label> (this contract)" for both sides."""
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline(
            "text",
            _flag(),
            None,
            "ctx",
            "balanced",
            party_role="customer",
            own_role_label="Business Associate",
            counterparty_role_label="Covered Entity",
        )

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "Customer (playbook) = Business Associate (this contract)" in content
    assert "Vendor (playbook) = Covered Entity (this contract)" in content


def test_no_role_mapping_section_when_party_role_is_mutual() -> None:
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline(
            "text",
            _flag(),
            None,
            "ctx",
            "balanced",
            party_role="mutual",
            own_role_label="Party A",
            counterparty_role_label="Party B",
        )

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "Party role mapping" not in content


def test_no_role_mapping_section_when_labels_missing() -> None:
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(), None, "ctx", "balanced", party_role="vendor")

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "Party role mapping" not in content


# ---------------------------------------------------------------------------
# Task 5.6 / P2-C + C2: secondary issues reach the prompt as additional
# anchored issues.
# ---------------------------------------------------------------------------


def test_secondary_issue_appears_in_prompt_with_quote_and_reason() -> None:
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    clause_text = "Vendor shall indemnify Customer for all third-party claims."
    secondary = _flag(
        flag_type="dependency",
        severity="medium",
        detail={"reason": "indemnification requires a carve-out that is missing"},
        char_start=0,
        char_end=6,  # "Vendor"
    )
    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline(
            clause_text,
            _flag(),
            None,
            "ctx",
            "balanced",
            clause_char_start=0,
            secondary_issues=[secondary],
        )

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "## Other issues on this clause" in content
    assert "indemnification requires a carve-out that is missing" in content
    assert '"Vendor"' in content
    assert "dependency" in content


def test_no_secondary_issues_section_when_none_given() -> None:
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(), None, "ctx", "balanced")

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "Other issues on this clause" not in content


def test_secondary_issue_with_no_anchor_still_sends_reason() -> None:
    """A dependency flag carries no char_start/char_end at all -- it still
    reaches the prompt via its reason, just with no quote."""
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    unanchored = _flag(
        flag_type="dependency",
        severity="medium",
        detail={"reason": "liability_cap requires insurance_minimum, which is missing"},
        char_start=None,
        char_end=None,
    )
    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(), None, "ctx", "balanced", secondary_issues=[unanchored])

    user_msgs = [m for m in captured[0] if m.get("role") == "user"]
    content = "\n".join(m["content"] for m in user_msgs)
    assert "liability_cap requires insurance_minimum, which is missing" in content
    assert "## Other issues on this clause" in content


# ---------------------------------------------------------------------------
# Task 5.7 / N7 + N8: explanation optional on the model-facing schema, and
# internal_note never reaching the prompt.
# ---------------------------------------------------------------------------


def test_redline_llm_out_explanation_is_optional() -> None:
    """RedlineLLMOut.explanation (task 5.7 / N7) no longer requires the
    model to supply it -- persist.py ignores it outright on the
    rule-matched path, and llm_call.generate_redline must not raise just
    because the model omitted it."""
    from app.core.llm.schemas.redline import RedlineLLMOut

    out = RedlineLLMOut(replacement_text="Text.", counterparty_comment="Comment.")
    assert out.explanation is None


def test_generate_redline_tolerates_missing_explanation_from_model() -> None:
    """When the model-facing object has no explanation at all (None), the
    returned RedlineOut still has a plain string (never None) -- persist.py
    overwrites it deterministically on the rule-matched path anyway, but
    generate_redline's own return type contract (`explanation: str`) must
    never be violated."""
    from app.core.llm.schemas.redline import RedlineLLMOut

    fake = FakeLLMGateway(
        structured_responses={
            "redline_generate": RedlineLLMOut(
                replacement_text="Replacement.",
                alternatives=[],
                explanation=None,
                counterparty_comment="Comment.",
            )
        }
    )
    with patch.object(llm_call_module, "gateway", fake):
        result = generate_redline("text", _flag(), None, "ctx", "balanced")

    assert result.explanation == ""


def test_internal_note_never_appears_in_user_message() -> None:
    """N8: internal_note must never leak into the LLM prompt, even when a
    fallback position carries one."""
    f1 = _position(rung=1, label="Fallback 1")
    f1.internal_note = "SECRET_INTERNAL_MARKER_do_not_send_to_model"
    captured: list[list[dict]] = []

    class _Cap(FakeLLMGateway):
        def call_structured(self, task, messages, response_model, cache_prefix=None):
            captured.append(messages)
            return super().call_structured(task, messages, response_model, cache_prefix)

    fake = _Cap(structured_responses={"redline_generate": _canned_redline()})
    with patch.object(llm_call_module, "gateway", fake):
        generate_redline("text", _flag(), "Preferred lang.", "ctx", "firm", [f1])

    all_content = "\n".join(m["content"] for m in captured[0])
    assert "SECRET_INTERNAL_MARKER_do_not_send_to_model" not in all_content


# ---------------------------------------------------------------------------
# Task 5.10 / P2-A part 2: anchored edits
# ---------------------------------------------------------------------------


def _edits_redline(
    edits: list[dict],
    replacement_text: str = "",
    counterparty_comment: str = "Comment.",
) -> RedlineOut:
    """A ``RedlineOut`` standing in for the model's raw ``RedlineLLMOut``
    response (the fake gateway returns whatever is configured regardless
    of the requested response_model) -- ``edits`` non-empty routes
    ``llm_call.resolve_edits`` through the anchor-application path instead
    of the legacy flat ``replacement_text``.
    """
    from app.core.llm.schemas.redline import EditOut

    return RedlineOut(
        replacement_text=replacement_text,
        edits=[EditOut(**e) for e in edits],
        alternatives=[],
        explanation="Explanation.",
        counterparty_comment=counterparty_comment,
    )


class _SequencedGateway(FakeLLMGateway):
    """Returns each entry of *responses* in order, one per call_structured
    call -- the plain ``FakeLLMGateway`` only ever returns one fixed preset,
    which can't exercise a retry (the two calls must return different
    bodies for the test to tell "retry happened" from "same call twice")."""

    def __init__(self, responses: list) -> None:
        super().__init__()
        self._responses = list(responses)

    def call_structured(self, task, messages, response_model, cache_prefix=None):
        self.calls.append({"method": "call_structured", "task": task, "messages": messages})
        return self._responses.pop(0)


def test_anchor_find_not_found_after_retry_records_warning_and_still_succeeds() -> None:
    """An edit whose `find` never matches, on both the first call and the
    one retry, must not raise -- `generate_redline` still returns a usable
    `RedlineOut`, with the failure recorded in `anchor_warnings`."""
    bad = _edits_redline([{"find": "nonexistent phrase", "replace": "new text"}])
    gw = _SequencedGateway([bad, bad])

    with patch.object(llm_call_module, "gateway", gw):
        result = generate_redline(
            clause_text="Vendor shall be liable for all damages.",
            flag=_flag(),
            preferred_language=None,  # no rung-0 fallback available
            nms_context="ctx",
            stance_mode="balanced",
        )

    assert len(gw.calls) == 2  # exactly one retry, not an open-ended loop
    assert result.anchor_warnings
    assert all(w["code"] == "anchor_edit_failed" for w in result.anchor_warnings)
    assert result.anchor_warnings[0]["find"] == "nonexistent phrase"
    # Nothing to apply the edit to -- the unresolved text is left unchanged,
    # never raised as an exception.
    assert result.replacement_text == "Vendor shall be liable for all damages."
    assert result.full_rewrite is False


def test_anchor_edit_resolved_on_retry_clears_warning() -> None:
    """The first call's edit can't be resolved; the retry's edit can --
    exactly one retry happens, and the final result carries no warning."""
    bad = _edits_redline([{"find": "nonexistent phrase", "replace": "new text"}])
    good = _edits_redline([{"find": "all damages", "replace": "direct damages only"}])
    gw = _SequencedGateway([bad, good])

    with patch.object(llm_call_module, "gateway", gw):
        result = generate_redline(
            clause_text="Vendor shall be liable for all damages.",
            flag=_flag(),
            preferred_language=None,
            nms_context="ctx",
            stance_mode="balanced",
        )

    assert len(gw.calls) == 2
    assert result.anchor_warnings == []
    assert result.replacement_text == "Vendor shall be liable for direct damages only."
    assert result.full_rewrite is False


def test_unresolved_anchor_with_preferred_language_falls_back_to_full_rewrite() -> None:
    """Task 5.10 step 3: when anchored edits are still unresolved after the
    retry AND a playbook rung-0 preferred language is available, the whole
    target span is replaced wholesale with that language, and
    `full_rewrite` is set -- the anchor failure is still recorded, not
    silently dropped."""
    bad = _edits_redline([{"find": "nonexistent phrase", "replace": "new text"}])
    gw = _SequencedGateway([bad, bad])
    preferred = "Liability shall not exceed fees paid in the prior 12 months."

    with patch.object(llm_call_module, "gateway", gw):
        result = generate_redline(
            clause_text="Vendor shall be liable for all damages.",
            flag=_flag(),
            preferred_language=preferred,
            nms_context="ctx",
            stance_mode="balanced",
        )

    assert result.full_rewrite is True
    assert result.replacement_text == preferred
    assert result.anchor_warnings  # the failure reason survives the fallback


def test_anchor_edits_applied_without_retry_when_first_call_succeeds() -> None:
    """No retry at all when the first call's edits resolve cleanly."""
    good = _edits_redline([{"find": "all damages", "replace": "direct damages only"}])
    gw = _SequencedGateway([good])

    with patch.object(llm_call_module, "gateway", gw):
        result = generate_redline(
            clause_text="Vendor shall be liable for all damages.",
            flag=_flag(),
            preferred_language=None,
            nms_context="ctx",
            stance_mode="balanced",
        )

    assert len(gw.calls) == 1
    assert result.replacement_text == "Vendor shall be liable for direct damages only."
    assert result.anchor_warnings == []


# ---------------------------------------------------------------------------
# generate_alternative_for_position (task 6.4 / N16 part 2)
# ---------------------------------------------------------------------------


def test_generate_alternative_for_position_scopes_to_one_rung() -> None:
    """A dedicated, single-rung call: `generate_redline` is reused with
    `fallback_positions=[position]`, so the model's single alternative --
    not the primary `replacement_text` -- is what's returned."""
    from app.services.redline.llm_call import generate_alternative_for_position

    position = _position(rung=2, label="Fallback 2: 24-month cap", language="Liability capped at 24 months.")
    canned = RedlineOut(
        replacement_text="(unused -- only the alternative matters here)",
        alternatives=[AlternativeProposal(label="model's own wording", text="Capped at two years.")],
        explanation="",
        counterparty_comment="ok",
    )
    fake = _make_fake(canned)

    with patch.object(llm_call_module, "gateway", fake):
        result = generate_alternative_for_position(
            clause_text="Vendor shall be liable for all damages.",
            flag=_flag(),
            preferred_language="Liability capped at 12 months.",
            nms_context="ctx",
            stance_mode="balanced",
            position=position,
        )

    assert isinstance(result, AlternativeProposal)
    assert result.position_id == position.id
    assert result.rung == 2
    assert result.text == "Capped at two years."
    # Only one rung was ever sent as an "allowed fallback position".
    sent_positions = fake.calls[0]["messages"][1]["content"]
    assert "Fallback 2: 24-month cap" in sent_positions


def test_generate_alternative_for_position_fails_safe_with_no_model_alternative() -> None:
    """When the model returns no alternative at all,
    `ladder.reconcile_alternatives` fills in the position's own canonical
    language rather than this function raising or returning nothing."""
    from app.services.redline.llm_call import generate_alternative_for_position

    position = _position(rung=1, label="Fallback 1", language="Liability capped at 18 months.")
    canned = RedlineOut(
        replacement_text="(unused)",
        alternatives=[],
        explanation="",
        counterparty_comment="ok",
    )
    fake = _make_fake(canned)

    with patch.object(llm_call_module, "gateway", fake):
        result = generate_alternative_for_position(
            clause_text="Vendor shall be liable for all damages.",
            flag=_flag(),
            preferred_language="Liability capped at 12 months.",
            nms_context="ctx",
            stance_mode="balanced",
            position=position,
        )

    assert result.text == "Liability capped at 18 months."
    assert result.position_id == position.id


def test_redline_prompt_version_is_12_hex_chars_of_system_prompt_sha256() -> None:
    """``REDLINE_PROMPT_VERSION`` is the first 12 hex chars of the system
    prompt file's own sha256 -- deterministic, and changes whenever the
    prompt text changes."""
    import hashlib

    expected = hashlib.sha256(llm_call_module._SYSTEM.encode("utf-8")).hexdigest()[:12]
    assert llm_call_module.REDLINE_PROMPT_VERSION == expected
    assert len(llm_call_module.REDLINE_PROMPT_VERSION) == 12
