from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.llm import gateway
from app.workflows.version_comparison import compare_versions

_PROMPTS_DIR = Path(__file__).parent.parent / "core" / "llm" / "prompts"
_SYSTEM = (_PROMPTS_DIR / "version_semantic_summary.md").read_text()

_TASK = "version_semantic_summary"


@dataclass
class SemanticSummaryResult:
    contract_id: uuid.UUID
    v_a: uuid.UUID
    v_b: uuid.UUID
    v_a_number: int
    v_b_number: int
    summary: str
    modified_clause_types: list[str]


async def summarize_diff(
    session: AsyncSession,
    contract_id: uuid.UUID,
    v_a: uuid.UUID,
    v_b: uuid.UUID,
) -> SemanticSummaryResult:
    """LLM semantic summary of changes between two versions."""
    diff_result = await compare_versions(session, contract_id, v_a, v_b)

    # High-risk clause types (§R2 note, task 9.1): a wholly deleted clause
    # is at least as significant as an edited one -- a deleted obligation
    # or protection carries real legal weight -- so "modified" here means
    # "clauses the reviewer should look at", not strictly change == "modified".
    noteworthy = [cd for cd in diff_result.clauses if cd.change in ("modified", "deleted")]
    modified_types = sorted({(cd.new or cd.old).clause_type for cd in noteworthy})

    lines = [
        f"Contract versions: v{diff_result.v_a_number} → v{diff_result.v_b_number}",
        f"Total clauses: {len(diff_result.clauses)}",
        f"Modified clauses: {len(noteworthy)}",
        "",
    ]
    for cd in noteworthy:
        snap = cd.new or cd.old
        lines.append(f"## {snap.heading_text or snap.clause_type} (ordinal {snap.ordinal})")
        if cd.change == "deleted":
            lines.append("  [DELETED] clause removed in the new version")
        for ch in cd.changes:
            if ch["op"] != "equal":
                snippet = ch["text"][:200]
                lines.append(f"  [{ch['op'].upper()}] {snippet!r}")
        lines.append("")

    if not noteworthy:
        lines.append("(No clause-level modifications detected in the change set.)")

    user_content = "\n".join(lines)
    messages = [
        {"role": "system", "content": _SYSTEM},
        {"role": "user", "content": user_content},
    ]
    summary_text = gateway.call_text(_TASK, messages, cache_prefix=_SYSTEM)

    return SemanticSummaryResult(
        contract_id=contract_id,
        v_a=v_a,
        v_b=v_b,
        v_a_number=diff_result.v_a_number,
        v_b_number=diff_result.v_b_number,
        summary=summary_text,
        modified_clause_types=modified_types,
    )
