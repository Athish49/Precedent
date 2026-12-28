"""Unit tests for the LLM gateway, registry, and fake helper."""

from __future__ import annotations

import threading
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from pydantic import BaseModel

import app.core.llm.gateway as gw_module
from app.core.llm.errors import LLMError
from app.core.llm.registry import get_model_for_task, get_temperature_for_task
from tests.fake_llm import FakeLLMGateway

# Task 3.10 / P2-E: _build_client now caches module-level, keyed by API
# key. Every test here resets the cache first/after so one test's cached
# client (or lack of one) never leaks into the next.

# ---------------------------------------------------------------------------
# Shared Pydantic model used across tests
# ---------------------------------------------------------------------------


class _ClauseResult(BaseModel):
    clause_type: str
    risk_level: int


@pytest.fixture(autouse=True)
def _reset_client_cache():
    gw_module.reset_client_cache()
    yield
    gw_module.reset_client_cache()


# ---------------------------------------------------------------------------
# registry tests
# ---------------------------------------------------------------------------


class TestRegistry:
    def test_known_fast_task_returns_haiku(self) -> None:
        model = get_model_for_task("chunk_classify")
        assert "haiku" in model.lower()

    def test_known_smart_task_returns_sonnet(self) -> None:
        model = get_model_for_task("clause_analysis")
        assert "sonnet" in model.lower()

    def test_unknown_task_defaults_to_smart(self) -> None:
        model = get_model_for_task("totally_unknown_task")
        assert "sonnet" in model.lower()

    def test_tier_override_from_settings(self) -> None:
        settings = MagicMock()
        settings.llm_tier_override = "claude-haiku-4-5-20251001"
        model = get_model_for_task("clause_analysis", settings=settings)
        assert model == "claude-haiku-4-5-20251001"

    def test_no_override_uses_registry(self) -> None:
        settings = MagicMock()
        settings.llm_tier_override = None
        model = get_model_for_task("chunk_classify", settings=settings)
        assert "haiku" in model.lower()

    def test_temperature_zero_for_clause_analysis(self) -> None:
        assert get_temperature_for_task("clause_analysis") == 0.0

    def test_temperature_none_for_drafting(self) -> None:
        assert get_temperature_for_task("drafting_clause") is None

    def test_temperature_none_for_unknown_task(self) -> None:
        assert get_temperature_for_task("totally_unknown_task") is None


# ---------------------------------------------------------------------------
# FakeLLMGateway tests — verifies the fake itself behaves correctly
# ---------------------------------------------------------------------------


class TestFakeLLMGateway:
    def test_call_structured_returns_preset_model(self) -> None:
        expected = _ClauseResult(clause_type="indemnity", risk_level=3)
        fake = FakeLLMGateway(structured_responses={"clause_analysis": expected})

        result = fake.call_structured(
            "clause_analysis",
            [{"role": "user", "content": "Analyse this."}],
            _ClauseResult,
        )

        assert isinstance(result, _ClauseResult)
        assert result.clause_type == "indemnity"
        assert result.risk_level == 3

    def test_call_structured_logs_call(self) -> None:
        fake = FakeLLMGateway(
            default_structured=_ClauseResult(clause_type="nda", risk_level=1)
        )
        fake.call_structured("any_task", [], _ClauseResult)
        assert len(fake.calls) == 1
        assert fake.calls[0]["method"] == "call_structured"
        assert fake.calls[0]["task"] == "any_task"

    def test_call_structured_raises_when_no_response_configured(self) -> None:
        fake = FakeLLMGateway()
        with pytest.raises(ValueError, match="no structured response configured"):
            fake.call_structured("missing_task", [], _ClauseResult)

    def test_call_text_returns_preset_string(self) -> None:
        fake = FakeLLMGateway(text_responses={"summarise": "This is a summary."})
        result = fake.call_text("summarise", [{"role": "user", "content": "Summarise."}])
        assert result == "This is a summary."

    def test_call_text_returns_default_when_task_missing(self) -> None:
        fake = FakeLLMGateway(default_text="fallback")
        assert fake.call_text("unknown", []) == "fallback"

    def test_default_text_is_empty_string(self) -> None:
        fake = FakeLLMGateway()
        assert fake.call_text("unknown", []) == ""


# ---------------------------------------------------------------------------
# gateway.call_structured — integration with monkeypatched Anthropic client
# ---------------------------------------------------------------------------


def _make_parsed_response(
    parsed_obj: Any, input_tokens: int = 10, output_tokens: int = 20
) -> MagicMock:
    """Build a minimal mock that looks like ParsedBetaMessage."""
    text_block = MagicMock()
    text_block.type = "text"
    text_block.parsed_output = parsed_obj

    usage = MagicMock()
    usage.input_tokens = input_tokens
    usage.output_tokens = output_tokens

    response = MagicMock()
    response.content = [text_block]
    response.usage = usage
    response.stop_reason = "end_turn"
    response.parsed_output = parsed_obj
    return response


class TestGatewayCallStructured:
    def test_returns_validated_pydantic_instance(self) -> None:
        expected = _ClauseResult(clause_type="liability", risk_level=5)
        mock_response = _make_parsed_response(expected)

        with patch.object(gw_module, "_build_client") as mock_build:
            mock_client = MagicMock()
            mock_client.beta.messages.parse.return_value = mock_response
            mock_build.return_value = mock_client

            result = gw_module.call_structured(
                "clause_analysis",
                [{"role": "user", "content": "Analyse."}],
                _ClauseResult,
            )

        assert isinstance(result, _ClauseResult)
        assert result.clause_type == "liability"
        assert result.risk_level == 5

    def test_raises_llmerror_on_refusal(self) -> None:
        refusal_response = _make_parsed_response(None)
        refusal_response.stop_reason = "refusal"
        refusal_response.parsed_output = None

        with patch.object(gw_module, "_build_client") as mock_build:
            mock_client = MagicMock()
            mock_client.beta.messages.parse.return_value = refusal_response
            mock_build.return_value = mock_client

            with pytest.raises(LLMError, match="refusal"):
                gw_module.call_structured(
                    "clause_analysis",
                    [{"role": "user", "content": "Analyse."}],
                    _ClauseResult,
                )

    def test_raises_llmerror_when_parsed_output_is_none(self) -> None:
        none_response = _make_parsed_response(None)
        none_response.stop_reason = "end_turn"

        with patch.object(gw_module, "_build_client") as mock_build:
            mock_client = MagicMock()
            mock_client.beta.messages.parse.return_value = none_response
            mock_build.return_value = mock_client

            with pytest.raises(LLMError):
                gw_module.call_structured(
                    "clause_analysis",
                    [{"role": "user", "content": "Analyse."}],
                    _ClauseResult,
                )

    def test_system_message_passed_separately(self) -> None:
        expected = _ClauseResult(clause_type="ip", risk_level=2)
        mock_response = _make_parsed_response(expected)

        with patch.object(gw_module, "_build_client") as mock_build:
            mock_client = MagicMock()
            mock_client.beta.messages.parse.return_value = mock_response
            mock_build.return_value = mock_client

            gw_module.call_structured(
                "clause_analysis",
                [
                    {"role": "system", "content": "You are a contract analyst."},
                    {"role": "user", "content": "Analyse."},
                ],
                _ClauseResult,
            )

        call_kwargs = mock_client.beta.messages.parse.call_args.kwargs
        # System message should have been split out, not left in messages.
        for msg in call_kwargs.get("messages", []):
            assert msg.get("role") != "system"
        assert "system" in call_kwargs

    def test_cache_prefix_adds_cache_control(self) -> None:
        expected = _ClauseResult(clause_type="ip", risk_level=2)
        mock_response = _make_parsed_response(expected)

        with patch.object(gw_module, "_build_client") as mock_build:
            mock_client = MagicMock()
            mock_client.beta.messages.parse.return_value = mock_response
            mock_build.return_value = mock_client

            gw_module.call_structured(
                "clause_analysis",
                [
                    {"role": "system", "content": "You are a contract analyst."},
                    {"role": "user", "content": "Analyse."},
                ],
                _ClauseResult,
                cache_prefix="contracts-v1",
            )

        call_kwargs = mock_client.beta.messages.parse.call_args.kwargs
        system = call_kwargs.get("system")
        assert isinstance(system, list), "system should be a list of blocks when cache_prefix set"
        assert system[0].get("cache_control") == {"type": "ephemeral"}

    def test_temperature_pinned_for_classification_task(self) -> None:
        expected = _ClauseResult(clause_type="liability", risk_level=5)
        mock_response = _make_parsed_response(expected)

        with patch.object(gw_module, "_build_client") as mock_build:
            mock_client = MagicMock()
            mock_client.beta.messages.parse.return_value = mock_response
            mock_build.return_value = mock_client

            gw_module.call_structured(
                "clause_analysis",
                [{"role": "user", "content": "Analyse."}],
                _ClauseResult,
            )

        call_kwargs = mock_client.beta.messages.parse.call_args.kwargs
        assert call_kwargs.get("temperature") == 0.0

    def test_usage_log_includes_cache_token_fields(self, caplog) -> None:
        """Task 3.12 / P2-F: cache_creation_input_tokens/cache_read_input_tokens
        are logged via getattr(..., 0) -- present here with real values."""
        import logging

        expected = _ClauseResult(clause_type="liability", risk_level=5)
        mock_response = _make_parsed_response(expected)
        mock_response.usage.cache_creation_input_tokens = 123
        mock_response.usage.cache_read_input_tokens = 456

        with patch.object(gw_module, "_build_client") as mock_build:
            mock_client = MagicMock()
            mock_client.beta.messages.parse.return_value = mock_response
            mock_build.return_value = mock_client

            with caplog.at_level(logging.DEBUG, logger=gw_module.logger.name):
                gw_module.call_structured(
                    "clause_analysis",
                    [{"role": "user", "content": "Analyse."}],
                    _ClauseResult,
                )

        assert any(
            "cache_creation_input_tokens=123" in r.getMessage()
            and "cache_read_input_tokens=456" in r.getMessage()
            for r in caplog.records
        )

    def test_usage_log_defaults_cache_fields_to_zero_when_absent(self, caplog) -> None:
        """A usage object with no cache fields at all (an older mock, or an
        API response shape that doesn't carry them) must never raise --
        getattr(..., 0) logs 0 instead."""
        import logging

        expected = _ClauseResult(clause_type="liability", risk_level=5)
        mock_response = _make_parsed_response(expected)
        # _make_parsed_response's usage is a MagicMock, which would return
        # another MagicMock (not 0) for any unset attribute access -- use a
        # bare object with only input/output tokens set, so an unguarded
        # access would raise AttributeError instead of silently "working".
        usage = type("Usage", (), {})()
        usage.input_tokens = 10
        usage.output_tokens = 20
        mock_response.usage = usage

        with patch.object(gw_module, "_build_client") as mock_build:
            mock_client = MagicMock()
            mock_client.beta.messages.parse.return_value = mock_response
            mock_build.return_value = mock_client

            with caplog.at_level(logging.DEBUG, logger=gw_module.logger.name):
                gw_module.call_structured(
                    "clause_analysis",
                    [{"role": "user", "content": "Analyse."}],
                    _ClauseResult,
                )

        assert any(
            "cache_creation_input_tokens=0" in r.getMessage()
            and "cache_read_input_tokens=0" in r.getMessage()
            for r in caplog.records
        )

    def test_temperature_absent_for_creative_task(self) -> None:
        expected = _ClauseResult(clause_type="liability", risk_level=5)
        mock_response = _make_parsed_response(expected)

        with patch.object(gw_module, "_build_client") as mock_build:
            mock_client = MagicMock()
            mock_client.beta.messages.parse.return_value = mock_response
            mock_build.return_value = mock_client

            gw_module.call_structured(
                "drafting_clause",
                [{"role": "user", "content": "Draft."}],
                _ClauseResult,
            )

        call_kwargs = mock_client.beta.messages.parse.call_args.kwargs
        assert "temperature" not in call_kwargs


# ---------------------------------------------------------------------------
# gateway.call_text
# ---------------------------------------------------------------------------


class TestGatewayCallText:
    def _make_text_response(self, text: str) -> MagicMock:
        block = MagicMock()
        block.type = "text"
        block.text = text

        usage = MagicMock()
        usage.input_tokens = 5
        usage.output_tokens = 15

        response = MagicMock()
        response.content = [block]
        response.usage = usage
        response.stop_reason = "end_turn"
        return response

    def test_returns_text_content(self) -> None:
        mock_response = self._make_text_response("Summary here.")

        with patch.object(gw_module, "_build_client") as mock_build:
            mock_client = MagicMock()
            mock_client.beta.messages.parse.return_value = mock_response
            mock_build.return_value = mock_client

            result = gw_module.call_text(
                "contract_summary",
                [{"role": "user", "content": "Summarise."}],
            )

        assert result == "Summary here."

    def test_raises_llmerror_when_no_text_block(self) -> None:
        non_text_block = MagicMock()
        non_text_block.type = "tool_use"

        usage = MagicMock()
        usage.input_tokens = 5
        usage.output_tokens = 5

        response = MagicMock()
        response.content = [non_text_block]
        response.usage = usage
        response.stop_reason = "end_turn"

        with patch.object(gw_module, "_build_client") as mock_build:
            mock_client = MagicMock()
            mock_client.beta.messages.parse.return_value = response
            mock_build.return_value = mock_client

            with pytest.raises(LLMError, match="no text content"):
                gw_module.call_text(
                    "contract_summary",
                    [{"role": "user", "content": "Summarise."}],
                )


# ---------------------------------------------------------------------------
# Task 3.10 / P2-E: _build_client caches module-level, keyed by API key.
# ---------------------------------------------------------------------------


class TestBuildClientCaching:
    def test_client_built_once_across_multiple_calls(self) -> None:
        settings = MagicMock(anthropic_api_key="sk-test-key-1")
        with (
            patch.object(gw_module, "get_settings", return_value=settings),
            patch.object(gw_module, "anthropic") as mock_anthropic_module,
        ):
            mock_anthropic_module.Anthropic.return_value = MagicMock(name="client")

            client1 = gw_module._build_client()
            client2 = gw_module._build_client()
            client3 = gw_module._build_client()

        assert client1 is client2 is client3
        mock_anthropic_module.Anthropic.assert_called_once_with(api_key="sk-test-key-1")

    def test_different_api_keys_get_different_clients(self) -> None:
        with patch.object(gw_module, "anthropic") as mock_anthropic_module:
            mock_anthropic_module.Anthropic.side_effect = lambda api_key: MagicMock(
                name=f"client-{api_key}"
            )

            with patch.object(
                gw_module, "get_settings", return_value=MagicMock(anthropic_api_key="key-a")
            ):
                client_a = gw_module._build_client()
            with patch.object(
                gw_module, "get_settings", return_value=MagicMock(anthropic_api_key="key-b")
            ):
                client_b = gw_module._build_client()

        assert client_a is not client_b
        assert mock_anthropic_module.Anthropic.call_count == 2

    def test_reset_client_cache_forces_rebuild(self) -> None:
        settings = MagicMock(anthropic_api_key="sk-test-key-2")
        with (
            patch.object(gw_module, "get_settings", return_value=settings),
            patch.object(gw_module, "anthropic") as mock_anthropic_module,
        ):
            mock_anthropic_module.Anthropic.side_effect = lambda api_key: MagicMock()

            gw_module._build_client()
            gw_module.reset_client_cache()
            gw_module._build_client()

        assert mock_anthropic_module.Anthropic.call_count == 2

    def test_concurrent_callers_still_build_only_once(self) -> None:
        """Phase 2 of generate_for_flags can call _build_client from up to
        3 threads on the very first burst, before anything has populated
        the cache. The lock + double-checked read must still converge on
        one client, not one per racing thread. A small sleep inside the
        (lock-held) construction widens the race window so a missing lock
        would show up as call_count > 1, not pass by accident."""
        import time

        settings = MagicMock(anthropic_api_key="sk-test-key-3")

        def _slow_construct(api_key: str) -> MagicMock:
            time.sleep(0.05)
            return MagicMock()

        with (
            patch.object(gw_module, "get_settings", return_value=settings),
            patch.object(gw_module, "anthropic") as mock_anthropic_module,
        ):
            mock_anthropic_module.Anthropic.side_effect = _slow_construct

            results: list[Any] = [None, None, None]

            def _call(i: int) -> None:
                results[i] = gw_module._build_client()

            threads = [threading.Thread(target=_call, args=(i,)) for i in range(3)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        assert mock_anthropic_module.Anthropic.call_count == 1
        assert results[0] is results[1] is results[2]
