from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.core.config import Settings

# ---------------------------------------------------------------------------
# Tier definitions
# ---------------------------------------------------------------------------

_FAST_MODEL = "claude-haiku-4-5-20251001"
_SMART_MODEL = "claude-sonnet-4-6"
_POWERFUL_MODEL = "claude-opus-4-8"

_TIER: dict[str, str] = {
    "fast": _FAST_MODEL,
    "smart": _SMART_MODEL,
    "powerful": _POWERFUL_MODEL,
}

# ---------------------------------------------------------------------------
# Task → tier mapping
#
# Tasks not listed here default to the "smart" tier.
# ---------------------------------------------------------------------------

_TASK_TIER: dict[str, str] = {
    # Fast / cheap tasks
    "chunk_classify": "fast",
    "entity_extract_simple": "fast",
    "section_label": "fast",
    "search.nl_to_filter": "fast",
    # Smart / complex tasks
    "clause_analysis": "smart",
    "playbook.rule_test": "smart",
    "redline_generate": "smart",
    "risk_score": "smart",
    "contract_summary": "smart",
    "obligation_extract": "smart",
    "negotiation_suggest": "smart",
    # Drafting tasks
    "drafting_clause": "smart",
    "drafting_document_polish": "smart",
    "drafting_precedent": "smart",
    "drafting_memo": "smart",
    # Summarization tasks
    "summarize_contract": "smart",
    "summarize_redlines": "smart",
    # Powerful / batch tasks
    "playbook.bootstrap": "powerful",
    # Renewal + compliance tasks
    "renewal_compliance": "smart",
    # Q&A tasks
    "qa_answer": "smart",
    # Intelligence tasks
    "easy_prompt": "smart",
    "research_synthesize": "smart",
    # Version tasks
    "version_semantic_summary": "smart",
}


def get_model_for_task(task: str, settings: Settings | None = None) -> str:
    """Return the Anthropic model ID to use for *task*.

    Resolution order:
    1. ``settings.llm_tier_override`` if set — forces all tasks to one model.
    2. Task registry lookup (falls back to "smart" tier for unknown tasks).
    """
    if settings is not None and settings.llm_tier_override:
        return settings.llm_tier_override

    tier = _TASK_TIER.get(task, "smart")
    return _TIER[tier]


# ---------------------------------------------------------------------------
# Task → sampling temperature
#
# Classification/extraction tasks are pinned to 0 so the same input can't
# flip a zone or an extracted field between reruns. Creative tasks (drafting,
# redline text, summaries, Q&A) are deliberately left out so they keep the
# API default.
# ---------------------------------------------------------------------------

_TASK_TEMPERATURE: dict[str, float] = {
    "clause_analysis": 0.0,
    "playbook.rule_test": 0.0,
    "chunk_classify": 0.0,
    "entity_extract_simple": 0.0,
    "section_label": 0.0,
    "search.nl_to_filter": 0.0,
    "obligation_extract": 0.0,
}


def get_temperature_for_task(task: str) -> float | None:
    """Return the sampling temperature to pin for *task*, or ``None`` to leave
    the API default untouched (used for tasks not listed in
    ``_TASK_TEMPERATURE``, i.e. creative generation tasks).
    """
    return _TASK_TEMPERATURE.get(task)
