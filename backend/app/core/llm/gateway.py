"""LLM gateway — single entry point for all Anthropic API calls.

``import anthropic`` lives only in this module.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

import anthropic
from anthropic._models import TypeAdapter as _AnthropicTypeAdapter
from anthropic.lib._parse._response import parse_beta_response
from anthropic.lib._parse._transform import transform_schema

from app.core.config import get_settings

# ============================================================
# >>> TEMPORARY DEV BYPASS IMPORT <<<
# See backend/.llm_bypass_queue/README.md and app/core/llm/dev_bypass.py.
# Delete this import together with the bypass blocks below, dev_bypass.py,
# and the `llm_file_queue_bypass` setting once testing is done.
# ============================================================
from app.core.llm.dev_bypass import bypass_batch, bypass_structured, bypass_text
from app.core.llm.errors import LLMError
from app.core.llm.registry import get_model_for_task, get_temperature_for_task

logger = logging.getLogger(__name__)

# Found live during task 5.4's end-to-end verification: 4096 is too small for
# a Layer 2 content-analysis batch item covering a real multi-clause
# contract — the model's structured JSON output was cut off mid-string
# ("EOF while parsing a string"), which ``pydantic``'s ``validate_json``
# correctly raises as a validation error, surfacing as an unhandled 500 all
# the way up through ``run_pipeline``. Raised here, uniformly, for all three
# call shapes (purely a transport budget, no prompt/scoring change) rather
# than only for the one call that happened to hit it first. See
# ``playbook_verification.md`` for which contracts still truncate even at
# this higher ceiling, rather than raising it further to force a pass.
_MAX_TOKENS = 8192

# Default ceiling on how long call_batch_results/call_batch will poll a
# Message Batch before giving up (the Batches API itself can take up to 24h).
_DEFAULT_POLL_DEADLINE_SECONDS = 1800.0

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


# Task 3.10 / P2-E: a fresh anthropic.Anthropic() was built on every call,
# including every one of a redline batch's now-concurrent LLM calls
# (app/services/redline/generate.py's phase 2, up to 3 at once). Cached by
# API key — plausible only if a request ever carries a different key than
# settings', which nothing today does, but keying by it instead of a single
# slot costs nothing and avoids a wrong-key client ever being reused across
# a key rotation. A lock with a double-checked read guards the first burst
# of concurrent callers (phase 2's up-to-3-at-once) from each building and
# caching their own client before any of them sees the others' write.
_client_cache: dict[str, anthropic.Anthropic] = {}
_client_cache_lock = threading.Lock()


def _build_client() -> anthropic.Anthropic:
    settings = get_settings()
    api_key = settings.anthropic_api_key
    client = _client_cache.get(api_key)
    if client is not None:
        return client
    with _client_cache_lock:
        client = _client_cache.get(api_key)
        if client is None:
            client = anthropic.Anthropic(api_key=api_key)
            _client_cache[api_key] = client
    return client


def reset_client_cache() -> None:
    """Test-only hook: clear every cached client.

    Without this, a test that patches ``get_settings`` to return a fake API
    key, then expects ``_build_client`` to construct a real
    ``anthropic.Anthropic``, would instead get back whatever a previous
    test already cached for that same key.
    """
    with _client_cache_lock:
        _client_cache.clear()


def _split_messages(
    messages: list[dict],
    cache_prefix: str | None,
) -> tuple[list[dict] | str | None, list[dict]]:
    """Separate system-role dicts from user/assistant messages.

    The Anthropic beta ``parse()`` method accepts ``system`` as a separate
    argument (string or list of text blocks); the ``messages`` iterable must
    contain only user/assistant turns.

    If ``cache_prefix`` is set, the first system block receives
    ``cache_control={"type": "ephemeral"}`` for prompt caching.

    Returns (system, non_system_messages).
    """
    system_texts: list[str] = []
    other: list[dict] = []

    for msg in messages:
        if msg.get("role") == "system":
            content = msg.get("content", "")
            system_texts.append(content if isinstance(content, str) else str(content))
        else:
            other.append(msg)

    if not system_texts:
        return None, other

    if cache_prefix:
        # Wrap into block format so we can attach cache_control.
        system_blocks: list[dict] = []
        for i, text in enumerate(system_texts):
            block: dict = {"type": "text", "text": text}
            if i == 0:
                block["cache_control"] = {"type": "ephemeral"}
            system_blocks.append(block)
        return system_blocks, other  # type: ignore[return-value]

    # Plain string is fine when caching is not needed.
    return "\n\n".join(system_texts), other


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def call_structured[T](
    task: str,
    messages: list[dict],
    response_model: type[T],
    cache_prefix: str | None = None,
) -> T:
    """Call the LLM and return a validated *response_model* instance.

    Args:
        task: Logical task name used for model routing (see ``registry.py``).
        messages: Conversation history including optional system-role dicts.
        response_model: A Pydantic model class; the API parses JSON into it.
        cache_prefix: If set, the first system message is wrapped with
            ``cache_control={"type": "ephemeral"}`` for prompt caching.

    Returns:
        A validated instance of *response_model*.

    Raises:
        LLMError: If the model returns a refusal or the parsed output is None.
    """
    settings = get_settings()
    model = get_model_for_task(task, settings)
    temperature = get_temperature_for_task(task)
    client = _build_client()

    system, user_messages = _split_messages(messages, cache_prefix)

    # ============================================================
    # >>> TEMPORARY DEV BYPASS — START <<<
    # This block reroutes this call through a local file queue instead of
    # the real Anthropic API, so a human-run Claude Code agent can answer
    # it for free during testing. Controlled by settings.llm_file_queue_bypass
    # (default OFF). DELETE THIS ENTIRE BLOCK (and the setting) once testing
    # is done — it must never run in production.
    # ============================================================
    if settings.llm_file_queue_bypass:
        parsed_output = bypass_structured(
            task=task,
            intended_model=model,
            system=system,
            messages=user_messages,
            response_model=response_model,
        )
        # >>> TEMPORARY DEV BYPASS — END <<<
        return parsed_output
    # ============================================================
    # >>> TEMPORARY DEV BYPASS — END (real call resumes below) <<<
    # ============================================================

    kwargs: dict = {
        "model": model,
        "max_tokens": _MAX_TOKENS,
        "messages": user_messages,  # type: ignore[arg-type]
        "output_format": response_model,
    }
    if system is not None:
        kwargs["system"] = system  # type: ignore[assignment]
    if temperature is not None:
        kwargs["temperature"] = temperature

    response = client.beta.messages.parse(**kwargs)

    # Task 3.12 / P2-F: cache_creation_input_tokens/cache_read_input_tokens
    # are only present on usage objects from an API version/account that
    # actually returns them (and absent entirely from older mocks/fakes in
    # tests) -- getattr(..., 0) so logging never raises on a usage object
    # that doesn't carry them, and a cache miss (no prior cached prefix)
    # logs as 0, not a missing field.
    cache_creation_tokens = getattr(response.usage, "cache_creation_input_tokens", 0)
    cache_read_tokens = getattr(response.usage, "cache_read_input_tokens", 0)
    logger.debug(
        "LLM usage task=%s model=%s input_tokens=%d output_tokens=%d "
        "cache_creation_input_tokens=%d cache_read_input_tokens=%d",
        task,
        model,
        response.usage.input_tokens,
        response.usage.output_tokens,
        cache_creation_tokens,
        cache_read_tokens,
    )

    if response.stop_reason == "refusal" or response.parsed_output is None:
        raise LLMError(
            f"LLM returned no structured output for task={task!r} "
            f"(stop_reason={response.stop_reason!r})"
        )

    return response.parsed_output  # type: ignore[return-value]


def call_text(
    task: str,
    messages: list[dict],
    cache_prefix: str | None = None,
) -> str:
    """Call the LLM and return the plain-text response.

    Args:
        task: Logical task name used for model routing.
        messages: Conversation history including optional system-role dicts.
        cache_prefix: If set, the first system message gets prompt-caching.

    Returns:
        The text content of the first content block.

    Raises:
        LLMError: If the response contains no text content.
    """
    settings = get_settings()
    model = get_model_for_task(task, settings)
    temperature = get_temperature_for_task(task)
    client = _build_client()

    system, user_messages = _split_messages(messages, cache_prefix)

    # ============================================================
    # >>> TEMPORARY DEV BYPASS — START <<<
    # This block reroutes this call through a local file queue instead of
    # the real Anthropic API, so a human-run Claude Code agent can answer
    # it for free during testing. Controlled by settings.llm_file_queue_bypass
    # (default OFF). DELETE THIS ENTIRE BLOCK (and the setting) once testing
    # is done — it must never run in production.
    # ============================================================
    if settings.llm_file_queue_bypass:
        text_output = bypass_text(
            task=task,
            intended_model=model,
            system=system,
            messages=user_messages,
        )
        # >>> TEMPORARY DEV BYPASS — END <<<
        return text_output
    # ============================================================
    # >>> TEMPORARY DEV BYPASS — END (real call resumes below) <<<
    # ============================================================

    kwargs: dict = {
        "model": model,
        "max_tokens": _MAX_TOKENS,
        "messages": user_messages,  # type: ignore[arg-type]
    }
    if system is not None:
        kwargs["system"] = system  # type: ignore[assignment]
    if temperature is not None:
        kwargs["temperature"] = temperature

    response = client.beta.messages.parse(**kwargs)

    cache_creation_tokens = getattr(response.usage, "cache_creation_input_tokens", 0)
    cache_read_tokens = getattr(response.usage, "cache_read_input_tokens", 0)
    logger.debug(
        "LLM usage task=%s model=%s input_tokens=%d output_tokens=%d "
        "cache_creation_input_tokens=%d cache_read_input_tokens=%d",
        task,
        model,
        response.usage.input_tokens,
        response.usage.output_tokens,
        cache_creation_tokens,
        cache_read_tokens,
    )

    for block in response.content:
        if block.type == "text":
            return block.text  # type: ignore[attr-defined]

    raise LLMError(f"LLM returned no text content for task={task!r}")


@dataclass(frozen=True)
class BatchItemResult[T]:
    """One item's outcome from :func:`call_batch_results`.

    Exactly one of ``value``/``error`` is meaningful, matching ``ok`` — this
    lets a caller keep the rest of a batch's results when one item fails
    (refusal, malformed/truncated JSON, or a non-``succeeded`` result type
    such as ``errored``/``canceled``/``expired``) instead of losing the whole
    batch to a single bad item.
    """

    custom_id: str
    ok: bool
    value: T | None = None
    error: str | None = None


def call_batch_results[T](
    task: str,
    items: list[dict],
    response_model: type[T],
    cache_prefix: str | None = None,
    *,
    poll_interval: float = 2.0,
    poll_deadline_seconds: float = _DEFAULT_POLL_DEADLINE_SECONDS,
) -> dict[str, BatchItemResult[T]]:
    """Send multiple structured LLM calls as a single batch.

    Uses the Anthropic Message Batches API to submit all items in one request,
    polls until the batch completes, then returns one ``BatchItemResult`` per
    ``custom_id`` — a per-item success/error outcome, never raising for an
    individual item's failure. Use ``call_batch`` instead if you want the old
    all-or-nothing raising behavior.

    Args:
        task: Logical task name used for model routing (see ``registry.py``).
        items: List of dicts, each with:
            - ``"id"`` (str): Unique custom_id for this item.
            - ``"messages"`` (list[dict]): Conversation messages (same format as
              ``call_structured``).
        response_model: A Pydantic model class; each result is parsed into it.
        cache_prefix: If set, the first system message in each item is wrapped
            with ``cache_control={"type": "ephemeral"}`` for prompt caching.
        poll_interval: Seconds to wait between status polls (default: 2).
        poll_deadline_seconds: Give up polling and raise ``LLMError`` for the
            whole batch (not a per-item error — the batch itself never
            reached ``ended``) once this many seconds have elapsed (default:
            1800 = 30 minutes). The Batches API itself can take up to 24h, so
            this is a deliberate budget for a request-path caller, not a
            reflection of the real SLA.

    Returns:
        ``dict[custom_id, BatchItemResult]`` for every item.

    Raises:
        LLMError: Only if the batch does not reach ``ended`` within
            *poll_deadline_seconds*. Individual item failures are reported
            via each ``BatchItemResult.ok``/``error``, not raised.
    """
    settings = get_settings()
    model = get_model_for_task(task, settings)
    temperature = get_temperature_for_task(task)
    client = _build_client()

    # ============================================================
    # >>> TEMPORARY DEV BYPASS — START <<<
    # This block reroutes this call through a local file queue instead of
    # the real Anthropic API, so a human-run Claude Code agent can answer
    # it for free during testing. Controlled by settings.llm_file_queue_bypass
    # (default OFF). DELETE THIS ENTIRE BLOCK (and the setting) once testing
    # is done — it must never run in production.
    # ============================================================
    if settings.llm_file_queue_bypass:
        bypass_items: list[dict] = []
        for item in items:
            b_system, b_user_messages = _split_messages(item["messages"], cache_prefix)
            bypass_items.append(
                {"custom_id": item["id"], "system": b_system, "messages": b_user_messages}
            )
        bypassed = bypass_batch(
            task=task,
            intended_model=model,
            items=bypass_items,
            response_model=response_model,
        )
        # >>> TEMPORARY DEV BYPASS — END <<<
        return {
            custom_id: BatchItemResult(custom_id=custom_id, ok=True, value=value)
            for custom_id, value in bypassed.items()
        }
    # ============================================================
    # >>> TEMPORARY DEV BYPASS — END (real call resumes below) <<<
    # ============================================================

    # Unlike ``call_structured``/``call_text``, which go through
    # ``client.beta.messages.parse()`` (a client-side helper that itself
    # converts a Pydantic ``output_format`` class into the wire-format
    # ``output_config`` JSON schema before posting), ``batches.create()`` is
    # a raw passthrough: its ``params`` are serialized as-is
    # (``MessageCreateParamsNonStreaming``), so a bare Pydantic class under
    # ``output_format`` is not valid wire format and fails JSON
    # serialization locally. Build the same ``output_config`` shape
    # ``parse()`` builds, using the SDK's own (private) schema-transform
    # helper, so every item in the batch asks for structured output the way
    # the real API expects.
    schema = transform_schema(_AnthropicTypeAdapter(response_model).json_schema())
    output_config = {"format": {"schema": schema, "type": "json_schema"}}

    # Build per-item request params.
    requests: list[dict] = []
    for item in items:
        system, user_messages = _split_messages(item["messages"], cache_prefix)
        params: dict = {
            "model": model,
            "max_tokens": _MAX_TOKENS,
            "messages": user_messages,
            "output_config": output_config,
        }
        if system is not None:
            params["system"] = system
        if temperature is not None:
            params["temperature"] = temperature
        requests.append({"custom_id": item["id"], "params": params})

    # Structured outputs is itself a beta feature; ``parse()`` always adds
    # this beta flag when ``output_format``/``output_config`` is used, and
    # the raw batch endpoint needs it passed explicitly the same way.
    batch = client.beta.messages.batches.create(
        requests=requests, betas=["structured-outputs-2025-12-15"]
    )
    logger.debug("LLM batch created batch_id=%s task=%s items=%d", batch.id, task, len(items))

    # Poll until processing ends, or give up after poll_deadline_seconds.
    # Elapsed time is tracked as poll_count * poll_interval rather than a
    # wall-clock read so this stays deterministic under a mocked `time`
    # module (tests patch `app.core.llm.gateway.time` wholesale).
    poll_count = 0
    while batch.processing_status != "ended":
        elapsed = poll_count * poll_interval
        if elapsed >= poll_deadline_seconds:
            raise LLMError(
                f"LLM batch batch_id={batch.id!r} task={task!r} did not reach 'ended' "
                f"within {poll_deadline_seconds}s (status={batch.processing_status!r})"
            )
        time.sleep(poll_interval)
        poll_count += 1
        batch = client.beta.messages.batches.retrieve(batch.id)
        logger.debug(
            "LLM batch status batch_id=%s status=%s", batch.id, batch.processing_status
        )

    # Collect and validate results — per item, never raising here.
    results: dict[str, BatchItemResult[T]] = {}
    for result in client.beta.messages.batches.results(batch.id):
        custom_id = result.custom_id
        res = result.result

        # Covers errored/canceled/expired alike — all are "not succeeded".
        if res.type != "succeeded":
            results[custom_id] = BatchItemResult(
                custom_id=custom_id,
                ok=False,
                error=(
                    f"LLM batch item custom_id={custom_id!r} failed with result "
                    f"type={res.type!r} (task={task!r})"
                ),
            )
            continue

        # ``batches.results()`` returns a raw ``BetaMessage`` (the batch
        # endpoint never runs it through ``parse()``'s response wrapping),
        # so it has no ``parsed_output`` of its own — build the same
        # ``ParsedBetaMessage`` ``parse()`` would have returned, from the
        # ``output_config`` schema this batch asked for.
        stop_reason = res.message.stop_reason
        if stop_reason == "refusal":
            results[custom_id] = BatchItemResult(
                custom_id=custom_id,
                ok=False,
                error=(
                    f"LLM batch item custom_id={custom_id!r} returned no structured output "
                    f"(task={task!r}, stop_reason={stop_reason!r})"
                ),
            )
            continue

        # ``parse_beta_response`` validates each text block's JSON against
        # ``response_model`` and raises ``pydantic.ValidationError`` on
        # malformed/truncated output (e.g. ``stop_reason="max_tokens"``).
        # Surface that as a per-item error like every other failure mode.
        try:
            parsed_message = parse_beta_response(
                output_format=response_model, response=res.message
            )
        except ValueError as exc:  # pydantic.ValidationError subclasses ValueError
            results[custom_id] = BatchItemResult(
                custom_id=custom_id,
                ok=False,
                error=(
                    f"LLM batch item custom_id={custom_id!r} returned invalid structured "
                    f"output (task={task!r}, stop_reason={stop_reason!r}): {exc}"
                ),
            )
            continue
        parsed = parsed_message.parsed_output

        if parsed is None:
            results[custom_id] = BatchItemResult(
                custom_id=custom_id,
                ok=False,
                error=(
                    f"LLM batch item custom_id={custom_id!r} returned no structured output "
                    f"(task={task!r}, stop_reason={stop_reason!r})"
                ),
            )
            continue

        results[custom_id] = BatchItemResult(custom_id=custom_id, ok=True, value=parsed)

    return results


def call_batch[T](
    task: str,
    items: list[dict],
    response_model: type[T],
    cache_prefix: str | None = None,
    *,
    poll_interval: float = 2.0,
    poll_deadline_seconds: float = _DEFAULT_POLL_DEADLINE_SECONDS,
) -> dict[str, T]:
    """Backward-compatible wrapper over ``call_batch_results``.

    Raises ``LLMError`` on the first item failure (refusal, malformed
    output, or non-``succeeded`` result type), discarding the rest of the
    batch — the original all-or-nothing behavior existing callers expect.
    New code that wants to keep the other items' results when one item
    fails should call ``call_batch_results`` directly.

    Returns:
        ``dict[custom_id, validated_response_model_instance]`` for every item.

    Raises:
        LLMError: If any item returns a refusal, error, cancellation, expiry,
            or a ``None`` parsed output, or if the batch does not reach
            ``ended`` within *poll_deadline_seconds*.
    """
    item_results = call_batch_results(
        task,
        items,
        response_model,
        cache_prefix=cache_prefix,
        poll_interval=poll_interval,
        poll_deadline_seconds=poll_deadline_seconds,
    )
    values: dict[str, T] = {}
    for custom_id, item_result in item_results.items():
        if not item_result.ok:
            raise LLMError(item_result.error)
        values[custom_id] = item_result.value  # type: ignore[assignment]
    return values
