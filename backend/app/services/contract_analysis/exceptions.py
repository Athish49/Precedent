"""Exception reuse (opt-in) — ``contract_analysis_plan.md`` N16, task 6.4.

Behind ``settings.exception_reuse_enabled`` (default off). When a *yellow*
flag's ``rule_key`` has an approved, unexpired ``playbook_exception`` for
the same counterparty, the same matched position (rung), and the same
parameter values, the flag is annotated ``pre_approved`` with the
exception's id instead of going through a fresh approval request.

Never applied to a red flag: a ``block`` red line and any non-negotiable
deviation already resolve to ``zone="red"`` (``evaluator.py``), so
excluding red here also excludes those without a separate check. A
rejected or expired exception gives no relief — only ``status="approved"``
rows with ``expires_at`` null or in the future are ever looked up.
Keyed on ``rule_key`` (text), not a numeric rule id, so an exception
granted against one playbook version still matches after a republish.
"""

from __future__ import annotations

import uuid
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.contract import Contract
from app.db.models.exception import PlaybookException
from app.services.contract_analysis.models import AnalysisFlag


async def find_approved_exceptions(
    session: AsyncSession, counterparty_id: uuid.UUID | None, rule_keys: set[str]
) -> dict[str, list[PlaybookException]]:
    """Approved, unexpired exceptions for *counterparty_id*, grouped by ``rule_key``.

    Looks across every contract with that counterparty, not just the one
    being analysed now — an exception is a standing concession to a
    counterparty, not a per-contract one.
    """
    if counterparty_id is None or not rule_keys:
        return {}
    today = date.today()
    stmt = select(PlaybookException).where(
        PlaybookException.contract_id.in_(
            select(Contract.id).where(Contract.counterparty_id == counterparty_id)
        ),
        PlaybookException.rule_key.in_(rule_keys),
        PlaybookException.status == "approved",
        (PlaybookException.expires_at.is_(None)) | (PlaybookException.expires_at >= today),
    )
    result = await session.execute(stmt)
    by_key: dict[str, list[PlaybookException]] = {}
    for exc in result.scalars():
        if exc.rule_key is not None:
            by_key.setdefault(exc.rule_key, []).append(exc)
    return by_key


def apply_exception_reuse(
    flags: list[AnalysisFlag], exceptions_by_rule_key: dict[str, list[PlaybookException]]
) -> None:
    """Annotate matching yellow flags in place with a pre-approved exception.

    "Same rung" is the matched ``position_id`` (the rung a fallback rung
    is keyed to); "same limits" is an exact match on ``parameter_values``.
    Both must match, so a looser or different concession never silently
    covers a stricter one.
    """
    if not exceptions_by_rule_key:
        return
    for flag in flags:
        if flag.zone != "yellow" or not flag.rule_key:
            continue
        for exc in exceptions_by_rule_key.get(flag.rule_key, []):
            if exc.position_id != flag.position_id:
                continue
            if (exc.parameter_values or {}) != (flag.parameter_values or {}):
                continue
            flag.detail["pre_approved"] = True
            flag.detail["exception_id"] = str(exc.id)
            break
