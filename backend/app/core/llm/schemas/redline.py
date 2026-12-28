"""LLM output schema for S3 redline generation (T-047)."""

from __future__ import annotations

import uuid

from pydantic import BaseModel, Field


class AlternativeProposal(BaseModel):
    """One alternative clause formulation.

    ``position_id`` and ``rung`` (task 4.6; ``playbook_plan.md`` section 5.4)
    identify which rung of the playbook's ladder this alternative stands in
    for, when it was generated from one. They are not trusted from the raw
    LLM output — ``app.services.redline.ladder.reconcile_alternatives``
    overwrites them deterministically from the rule's own ``RulePosition``
    rows after the call returns, so the model can adapt wording but can
    never invent a position that was not actually offered. Both are ``None``
    for the legacy free-form path (no playbook rule matched).

    ``zone``/``approver_role_id``/``give_get``/``summary``/``internal_note``
    (task 5.7 / N8) are the same rung metadata, read off that same
    canonical ``RulePosition`` row by ``reconcile_alternatives`` —
    deterministic, never asked of the model. ``approver_role_id`` is the FK;
    ``persist.py`` resolves it to the approver role's own string ``key``
    (a DB lookup ``ladder.py`` has no session to make) before this is
    serialised into ``redline.alternatives``. ``internal_note`` reaches only
    the persisted row / user-facing ``RedlineDTO`` — it must never be sent
    to the LLM (nothing in ``llm_call.py``'s prompt reads it) and never
    substituted into ``counterparty_comment``.
    """

    label: str
    text: str
    position_id: uuid.UUID | None = None
    rung: int | None = None
    zone: str | None = None
    approver_role_id: uuid.UUID | None = None
    approver_role_key: str | None = None
    give_get: str | None = None
    summary: str | None = None
    internal_note: str | None = None


class EditOut(BaseModel):
    """One anchored ``{find, replace}`` edit (task 5.10 / P2-A part 2).

    The model expresses a change as one or more of these against the
    EXACT text it was shown (``clause_text`` passed to
    ``llm_call.generate_redline``/``operations.refine`` — after task 5.8
    this may be a sub-clause's text rather than the full clause, and for
    refine it is the *current replacement*, not the original clause).
    ``find`` must occur exactly once in that text (``app.services.redline.
    anchors.apply_edits`` is the matcher — not this schema); ``replace`` is
    the full text to substitute in its place, which may be empty (a pure
    deletion) or longer than ``find`` (an insertion anchored on surrounding
    text).
    """

    find: str
    replace: str


class AlternativeOut(BaseModel):
    """The model-facing alternative shape (task 3.12 / P2-F): wording only.

    ``position_id``/``rung`` are never part of what the LLM is asked to
    produce — there is nothing in this schema for the model to invent or
    misassign a playbook position through. ``llm_call.generate_redline``
    requests this (via ``RedlineLLMOut``) instead of ``AlternativeProposal``,
    then runs the parsed alternatives through
    ``ladder.reconcile_alternatives`` to get the real ``AlternativeProposal``
    rows (with ``position_id``/``rung`` stamped on deterministically) that
    the rest of the codebase — persistence, toggle, refine — still works
    with. Keeping this a distinct, narrower class (rather than reusing
    ``AlternativeProposal`` with its optional fields) is what makes "the
    model schema has no position_id" an actual, checkable property of the
    JSON schema sent to the API, not just a convention nothing enforces.
    """

    label: str
    text: str


class RedlineLLMOut(BaseModel):
    """The schema actually requested from the LLM (task 3.12 / P2-F).

    Identical to ``RedlineOut`` except ``alternatives`` is
    ``list[AlternativeOut]`` instead of ``list[AlternativeProposal]`` — no
    ``position_id``/``rung`` anywhere in what gets sent as
    ``output_format``/``output_config`` to the Anthropic API.
    ``llm_call.generate_redline`` is the only caller; it converts this into
    a full ``RedlineOut`` after ``ladder.reconcile_alternatives`` assigns
    the canonical ``position_id``/``rung`` for each alternative. Every
    other producer of ``RedlineOut`` (``red_line_path.py``'s deterministic
    path, ``operations.py``'s refine/toggle paths) builds the real
    ``RedlineOut``/``AlternativeProposal`` directly and never goes through
    this class at all.
    """

    replacement_text: str
    # Task 5.10 / P2-A part 2: the preferred way for the model to express its
    # change -- one or more anchored ``{find, replace}`` edits against the
    # exact text it was shown, rather than retyping the whole clause.
    # ``llm_call.generate_redline`` applies these with
    # ``app.services.redline.anchors.apply_edits`` and uses the result as
    # ``RedlineOut.replacement_text`` when ``edits`` is non-empty; the
    # legacy flat ``replacement_text`` above is still here and still read as
    # a fallback (per the plan's "instead of (or alongside)") when ``edits``
    # is empty -- it is NOT removed, since every pre-5.10 test/caller that
    # constructs this schema with only ``replacement_text`` set must keep
    # working unchanged.
    edits: list[EditOut] = Field(default_factory=list)
    alternatives: list[AlternativeOut] = Field(default_factory=list)
    explanation: str | None = None
    counterparty_comment: str

    # Task 5.7 / N7: ``explanation`` is optional here because the model is
    # only asked to actually fill it on the free-form (no rule matched)
    # path (see ``redline_generate.md``'s own instruction). When a rule
    # matched, whatever the model returns here is ignored —
    # ``llm_call.generate_redline`` never asked for a schema without the
    # field at all (the smaller of the two changes this task's own notes
    # allow), but ``persist.py`` always overwrites ``explanation`` with
    # ``ladder.deterministic_explanation`` on that path, so this value
    # never reaches a persisted redline.


class RedlineOut(BaseModel):
    """Bundled LLM output for a single clause redline.

    The LLM produces the preferred replacement text plus alternatives, a
    plain-language explanation, and a counterparty-ready negotiation
    comment. Tracked changes are computed deterministically in T-048 from
    replacement_text; they are not produced by the LLM.

    ``alternatives`` no longer has a fixed 2-3 length (task 4.6): when a
    playbook rule matched, its count is dictated by however many fallback
    rungs ``conditions`` leaves available for this contract's context — that
    can be zero, one, or several. The free-form path (no rule matched)
    still typically asks the model for 2-3, but that is a prompt
    instruction now, not a schema constraint.
    """

    replacement_text: str
    # Task 5.10 / P2-A part 2: present here too, purely for
    # ``operations.refine``'s reuse of this same class as its gateway
    # ``response_model`` -- when the model returns edits instead of a flat
    # ``replacement_text``, ``operations.refine`` resolves them with
    # ``llm_call.resolve_edits`` exactly as the generate path does, before
    # ``replacement_text`` is written onto the redline row. A caller that
    # builds a ``RedlineOut`` directly in code (``red_line_path.py``,
    # ``llm_call.generate_redline``'s own return value) always leaves this
    # ``[]`` -- it carries no meaning once ``replacement_text`` has already
    # been resolved.
    edits: list[EditOut] = Field(default_factory=list)
    alternatives: list[AlternativeProposal] = Field(default_factory=list)
    explanation: str
    counterparty_comment: str
    # Task 5.10: code-only bookkeeping, never asked of the model explicitly
    # (the generate/refine prompts never mention these two fields) -- present
    # on this schema only because ``operations.refine`` requests
    # ``RedlineOut`` directly as its gateway response_model and this class
    # is also ``llm_call.generate_redline``'s own return type. Harmless
    # defaults either way: a model that ignores them (expected) gets the
    # defaults below; code that constructs this class fills them in after
    # the fact.
    anchor_warnings: list[dict] = Field(default_factory=list)
    full_rewrite: bool = False
