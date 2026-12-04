"""Unit tests for call_batch — both the FakeLLMGateway implementation and the
real gateway wired to a mocked Anthropic client."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from anthropic._models import construct_type_unchecked
from anthropic.types.beta.messages import BetaMessageBatchIndividualResponse
from pydantic import BaseModel

import app.core.llm.gateway as gw_module
from app.core.llm.errors import LLMError
from tests.fake_llm import FakeLLMGateway

# ---------------------------------------------------------------------------
# Shared Pydantic model
# ---------------------------------------------------------------------------


class _RiskResult(BaseModel):
    clause_type: str
    risk_level: int


# ---------------------------------------------------------------------------
# FakeLLMGateway.call_batch tests
# ---------------------------------------------------------------------------


class TestFakeCallBatch:
    def test_returns_dict_keyed_by_item_ids(self) -> None:
        preset = _RiskResult(clause_type="indemnity", risk_level=4)
        fake = FakeLLMGateway(structured_responses={"clause_analysis": preset})

        items = [
            {"id": "item-1", "messages": [{"role": "user", "content": "Clause 1"}]},
            {"id": "item-2", "messages": [{"role": "user", "content": "Clause 2"}]},
        ]
        result = fake.call_batch("clause_analysis", items, _RiskResult)

        assert set(result.keys()) == {"item-1", "item-2"}

    def test_each_value_is_preset_model_instance(self) -> None:
        preset = _RiskResult(clause_type="liability", risk_level=2)
        fake = FakeLLMGateway(structured_responses={"clause_analysis": preset})

        items = [
            {"id": "a", "messages": [{"role": "user", "content": "A"}]},
            {"id": "b", "messages": [{"role": "user", "content": "B"}]},
        ]
        result = fake.call_batch("clause_analysis", items, _RiskResult)

        for value in result.values():
            assert isinstance(value, _RiskResult)
            assert value.clause_type == "liability"
            assert value.risk_level == 2

    def test_uses_default_structured_when_task_not_in_responses(self) -> None:
        default = _RiskResult(clause_type="default", risk_level=0)
        fake = FakeLLMGateway(default_structured=default)

        items = [{"id": "x", "messages": []}]
        result = fake.call_batch("unknown_task", items, _RiskResult)

        assert result["x"].clause_type == "default"

    def test_raises_when_no_response_configured(self) -> None:
        fake = FakeLLMGateway()
        items = [{"id": "z", "messages": []}]
        with pytest.raises(ValueError, match="no structured response configured"):
            fake.call_batch("missing_task", items, _RiskResult)

    def test_logs_call_in_calls_list(self) -> None:
        fake = FakeLLMGateway(
            default_structured=_RiskResult(clause_type="test", risk_level=1)
        )
        items = [{"id": "i1", "messages": []}, {"id": "i2", "messages": []}]
        fake.call_batch("my_task", items, _RiskResult)

        assert len(fake.calls) == 1
        call = fake.calls[0]
        assert call["method"] == "call_batch"
        assert call["task"] == "my_task"
        assert call["items"] is items

    def test_empty_items_returns_empty_dict(self) -> None:
        fake = FakeLLMGateway(
            default_structured=_RiskResult(clause_type="x", risk_level=0)
        )
        result = fake.call_batch("any_task", [], _RiskResult)
        assert result == {}


# ---------------------------------------------------------------------------
# gateway.call_batch — integration with mocked Anthropic client
# ---------------------------------------------------------------------------


def _decode_batch_line(line: dict[str, Any]) -> BetaMessageBatchIndividualResponse:
    """Build a result exactly the way the real SDK does.

    ``client.beta.messages.batches.results()`` returns a ``JSONLDecoder`` that
    turns each JSONL line into a ``BetaMessageBatchIndividualResponse`` via
    ``construct_type_unchecked``. A succeeded result's ``.message`` is a raw
    ``BetaMessage``: it has **no** ``parsed_output``, so ``call_batch`` has to
    parse the text block JSON against ``response_model`` itself.
    """
    return construct_type_unchecked(value=line, type_=BetaMessageBatchIndividualResponse)


def _make_batch_result(
    custom_id: str,
    payload: BaseModel | str | None,
    *,
    stop_reason: str = "end_turn",
) -> BetaMessageBatchIndividualResponse:
    """Build a real succeeded ``BetaMessageBatchIndividualResponse``.

    ``payload`` is the model's text output: a Pydantic instance (serialized to
    JSON, as structured outputs would return), a raw string, or ``None`` for a
    message with no text content block at all.
    """
    if isinstance(payload, BaseModel):
        content: list[dict[str, Any]] = [{"type": "text", "text": payload.model_dump_json()}]
    elif isinstance(payload, str):
        content = [{"type": "text", "text": payload}]
    else:
        content = []

    return _decode_batch_line(
        {
            "custom_id": custom_id,
            "result": {
                "type": "succeeded",
                "message": {
                    "id": f"msg_{custom_id}",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-test",
                    "content": content,
                    "stop_reason": stop_reason,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            },
        }
    )


def _make_errored_result(custom_id: str) -> BetaMessageBatchIndividualResponse:
    return _decode_batch_line(
        {
            "custom_id": custom_id,
            "result": {
                "type": "errored",
                "error": {
                    "type": "error",
                    "error": {"type": "overloaded_error", "message": "Overloaded"},
                },
            },
        }
    )


def _make_result_of_type(custom_id: str, result_type: str) -> BetaMessageBatchIndividualResponse:
    """Build a result with an arbitrary top-level ``result.type`` (e.g.
    ``expired``/``canceled``) — these carry no ``message`` at all."""
    return _decode_batch_line({"custom_id": custom_id, "result": {"type": result_type}})


class TestGatewayCallBatch:
    def _make_mock_client(
        self, batch_results: list[Any], poll_status: str = "ended"
    ) -> MagicMock:
        """Return a mock Anthropic client whose batches API behaves predictably."""
        batch_obj = MagicMock()
        batch_obj.id = "msgbatch_test123"
        batch_obj.processing_status = poll_status

        mock_batches = MagicMock()
        mock_batches.create.return_value = batch_obj
        mock_batches.retrieve.return_value = batch_obj
        mock_batches.results.return_value = iter(batch_results)

        mock_client = MagicMock()
        mock_client.beta.messages.batches = mock_batches
        return mock_client

    def test_returns_dict_keyed_by_custom_ids(self) -> None:
        obj_a = _RiskResult(clause_type="nda", risk_level=1)
        obj_b = _RiskResult(clause_type="ip", risk_level=3)
        batch_results = [
            _make_batch_result("item-a", obj_a),
            _make_batch_result("item-b", obj_b),
        ]
        mock_client = self._make_mock_client(batch_results)

        with patch.object(gw_module, "_build_client", return_value=mock_client):
            result = gw_module.call_batch(
                "clause_analysis",
                [
                    {"id": "item-a", "messages": [{"role": "user", "content": "A"}]},
                    {"id": "item-b", "messages": [{"role": "user", "content": "B"}]},
                ],
                _RiskResult,
            )

        assert set(result.keys()) == {"item-a", "item-b"}
        assert result["item-a"].clause_type == "nda"
        assert result["item-b"].clause_type == "ip"

    def test_batch_create_called_once(self) -> None:
        parsed = _RiskResult(clause_type="liability", risk_level=5)
        batch_results = [_make_batch_result("only", parsed)]
        mock_client = self._make_mock_client(batch_results)

        with patch.object(gw_module, "_build_client", return_value=mock_client):
            gw_module.call_batch(
                "clause_analysis",
                [{"id": "only", "messages": [{"role": "user", "content": "Hi"}]}],
                _RiskResult,
            )

        mock_client.beta.messages.batches.create.assert_called_once()

    def test_raises_llmerror_on_non_succeeded_result(self) -> None:
        mock_client = self._make_mock_client([_make_errored_result("bad-item")])

        with patch.object(gw_module, "_build_client", return_value=mock_client):
            with pytest.raises(LLMError, match="bad-item"):
                gw_module.call_batch(
                    "clause_analysis",
                    [{"id": "bad-item", "messages": [{"role": "user", "content": "Hi"}]}],
                    _RiskResult,
                )

    def test_raises_llmerror_when_parsed_output_is_none(self) -> None:
        # No text content block -> parse_beta_response yields parsed_output None.
        item = _make_batch_result("null-item", None)
        mock_client = self._make_mock_client([item])

        with patch.object(gw_module, "_build_client", return_value=mock_client):
            with pytest.raises(LLMError, match="null-item"):
                gw_module.call_batch(
                    "clause_analysis",
                    [{"id": "null-item", "messages": [{"role": "user", "content": "Hi"}]}],
                    _RiskResult,
                )

    def test_results_are_validated_model_instances(self) -> None:
        """The raw BetaMessage text is parsed into ``response_model`` instances."""
        obj = _RiskResult(clause_type="indemnity", risk_level=4)
        raw = _make_batch_result("typed", obj)
        # Sanity: the real SDK shape carries no pre-parsed output.
        assert not hasattr(raw.result.message, "parsed_output")

        mock_client = self._make_mock_client([raw])
        with patch.object(gw_module, "_build_client", return_value=mock_client):
            result = gw_module.call_batch(
                "clause_analysis",
                [{"id": "typed", "messages": [{"role": "user", "content": "Hi"}]}],
                _RiskResult,
            )

        assert isinstance(result["typed"], _RiskResult)
        assert result["typed"] == obj

    def test_raises_llmerror_on_refusal(self) -> None:
        item = _make_batch_result(
            "refused", "I can't help with that.", stop_reason="refusal"
        )
        mock_client = self._make_mock_client([item])

        with patch.object(gw_module, "_build_client", return_value=mock_client):
            with pytest.raises(LLMError, match="refusal"):
                gw_module.call_batch(
                    "clause_analysis",
                    [{"id": "refused", "messages": [{"role": "user", "content": "Hi"}]}],
                    _RiskResult,
                )

    def test_raises_llmerror_on_truncated_json(self) -> None:
        """max_tokens truncation yields invalid JSON -> LLMError, not ValidationError."""
        item = _make_batch_result(
            "cut", '{"clause_type": "nda", "risk_lev', stop_reason="max_tokens"
        )
        mock_client = self._make_mock_client([item])

        with patch.object(gw_module, "_build_client", return_value=mock_client):
            with pytest.raises(LLMError, match="cut"):
                gw_module.call_batch(
                    "clause_analysis",
                    [{"id": "cut", "messages": [{"role": "user", "content": "Hi"}]}],
                    _RiskResult,
                )

    def test_raises_llmerror_on_schema_mismatch(self) -> None:
        item = _make_batch_result("bad-schema", '{"clause_type": "nda"}')
        mock_client = self._make_mock_client([item])

        with patch.object(gw_module, "_build_client", return_value=mock_client):
            with pytest.raises(LLMError, match="bad-schema"):
                gw_module.call_batch(
                    "clause_analysis",
                    [{"id": "bad-schema", "messages": [{"role": "user", "content": "Hi"}]}],
                    _RiskResult,
                )

    def test_system_messages_split_into_params(self) -> None:
        parsed = _RiskResult(clause_type="test", risk_level=0)
        batch_results = [_make_batch_result("sys-item", parsed)]
        mock_client = self._make_mock_client(batch_results)

        with patch.object(gw_module, "_build_client", return_value=mock_client):
            gw_module.call_batch(
                "clause_analysis",
                [
                    {
                        "id": "sys-item",
                        "messages": [
                            {"role": "system", "content": "You are an analyst."},
                            {"role": "user", "content": "Analyse."},
                        ],
                    }
                ],
                _RiskResult,
            )

        create_call = mock_client.beta.messages.batches.create.call_args
        requests = create_call.kwargs["requests"]
        assert len(requests) == 1
        params = requests[0]["params"]
        # System message should have been extracted out of messages.
        for msg in params["messages"]:
            assert msg.get("role") != "system"
        assert "system" in params

    def test_polls_until_ended(self) -> None:
        """Verify retrieve is called when batch is not immediately done."""
        parsed = _RiskResult(clause_type="poll", risk_level=0)
        batch_results = [_make_batch_result("p", parsed)]

        # First retrieve returns "processing", second returns "ended".
        processing_batch = MagicMock()
        processing_batch.id = "msgbatch_poll"
        processing_batch.processing_status = "processing"

        ended_batch = MagicMock()
        ended_batch.id = "msgbatch_poll"
        ended_batch.processing_status = "ended"

        create_batch = MagicMock()
        create_batch.id = "msgbatch_poll"
        create_batch.processing_status = "processing"

        mock_batches = MagicMock()
        mock_batches.create.return_value = create_batch
        mock_batches.retrieve.side_effect = [processing_batch, ended_batch]
        mock_batches.results.return_value = iter(batch_results)

        mock_client = MagicMock()
        mock_client.beta.messages.batches = mock_batches

        with (
            patch.object(gw_module, "_build_client", return_value=mock_client),
            patch("app.core.llm.gateway.time") as mock_time,
        ):
            gw_module.call_batch(
                "clause_analysis",
                [{"id": "p", "messages": [{"role": "user", "content": "Poll me"}]}],
                _RiskResult,
                poll_interval=0.0,
            )

        # retrieve should have been called twice (processing → processing → ended).
        assert mock_batches.retrieve.call_count == 2
        # sleep should have been called for each non-ended poll.
        assert mock_time.sleep.call_count == 2

    def test_temperature_passed_for_classification_task(self) -> None:
        parsed = _RiskResult(clause_type="temp", risk_level=0)
        batch_results = [_make_batch_result("t", parsed)]
        mock_client = self._make_mock_client(batch_results)

        with patch.object(gw_module, "_build_client", return_value=mock_client):
            gw_module.call_batch(
                "clause_analysis",
                [{"id": "t", "messages": [{"role": "user", "content": "Hi"}]}],
                _RiskResult,
            )

        params = mock_client.beta.messages.batches.create.call_args.kwargs["requests"][0][
            "params"
        ]
        assert params["temperature"] == 0.0


# ---------------------------------------------------------------------------
# gateway.call_batch_results — per-item errors, never raises for one bad item
# ---------------------------------------------------------------------------


class TestGatewayCallBatchResults:
    def _make_mock_client(
        self, batch_results: list[Any], poll_status: str = "ended"
    ) -> MagicMock:
        batch_obj = MagicMock()
        batch_obj.id = "msgbatch_test123"
        batch_obj.processing_status = poll_status

        mock_batches = MagicMock()
        mock_batches.create.return_value = batch_obj
        mock_batches.retrieve.return_value = batch_obj
        mock_batches.results.return_value = iter(batch_results)

        mock_client = MagicMock()
        mock_client.beta.messages.batches = mock_batches
        return mock_client

    def test_one_bad_item_does_not_lose_the_others(self) -> None:
        good = _RiskResult(clause_type="nda", risk_level=1)
        batch_results = [
            _make_batch_result("good", good),
            _make_errored_result("bad"),
        ]
        mock_client = self._make_mock_client(batch_results)

        with patch.object(gw_module, "_build_client", return_value=mock_client):
            results = gw_module.call_batch_results(
                "clause_analysis",
                [
                    {"id": "good", "messages": [{"role": "user", "content": "A"}]},
                    {"id": "bad", "messages": [{"role": "user", "content": "B"}]},
                ],
                _RiskResult,
            )

        assert results["good"].ok is True
        assert results["good"].value == good
        assert results["bad"].ok is False
        assert "bad" in results["bad"].error

    def test_expired_item_is_a_per_item_error(self) -> None:
        batch_results = [_make_result_of_type("exp", "expired")]
        mock_client = self._make_mock_client(batch_results)

        with patch.object(gw_module, "_build_client", return_value=mock_client):
            results = gw_module.call_batch_results(
                "clause_analysis",
                [{"id": "exp", "messages": [{"role": "user", "content": "Hi"}]}],
                _RiskResult,
            )

        assert results["exp"].ok is False
        assert "expired" in results["exp"].error

    def test_canceled_item_is_a_per_item_error(self) -> None:
        batch_results = [_make_result_of_type("can", "canceled")]
        mock_client = self._make_mock_client(batch_results)

        with patch.object(gw_module, "_build_client", return_value=mock_client):
            results = gw_module.call_batch_results(
                "clause_analysis",
                [{"id": "can", "messages": [{"role": "user", "content": "Hi"}]}],
                _RiskResult,
            )

        assert results["can"].ok is False
        assert "canceled" in results["can"].error

    def test_deadline_reached_raises(self) -> None:
        """If the batch never reaches 'ended' within the deadline, raise —
        this is a whole-batch failure, not a per-item one."""
        stuck_batch = MagicMock()
        stuck_batch.id = "msgbatch_stuck"
        stuck_batch.processing_status = "in_progress"

        mock_batches = MagicMock()
        mock_batches.create.return_value = stuck_batch
        mock_batches.retrieve.return_value = stuck_batch

        mock_client = MagicMock()
        mock_client.beta.messages.batches = mock_batches

        with (
            patch.object(gw_module, "_build_client", return_value=mock_client),
            patch("app.core.llm.gateway.time"),
        ):
            with pytest.raises(LLMError, match="did not reach 'ended'"):
                gw_module.call_batch_results(
                    "clause_analysis",
                    [{"id": "x", "messages": [{"role": "user", "content": "Hi"}]}],
                    _RiskResult,
                    poll_interval=1.0,
                    poll_deadline_seconds=2.0,
                )

    def test_call_batch_wrapper_still_raises_on_bad_item(self) -> None:
        """call_batch (the old name) keeps all-or-nothing raising behavior."""
        batch_results = [_make_errored_result("bad-item")]
        mock_client = self._make_mock_client(batch_results)

        with patch.object(gw_module, "_build_client", return_value=mock_client):
            with pytest.raises(LLMError, match="bad-item"):
                gw_module.call_batch(
                    "clause_analysis",
                    [{"id": "bad-item", "messages": [{"role": "user", "content": "Hi"}]}],
                    _RiskResult,
                )
