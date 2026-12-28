"""S3 API -- post-redline residual risk projection (task 6.3 / N15, R7, D8).

``GET /redlines/{contract_id}/projection`` answers "what does this
contract's risk picture actually look like right now, after the redlines
that have already been accepted -- and what would it look like if the
still-proposed ones were accepted too?"

Two separate pictures, never conflated (plan §R7's own design: "show
proposed redlines as a separate 'if accepted' projection"):

- **current**: the run's own flags, with each ACCEPTED redline's own
  ``rationale.residual[rule_key]`` zone substituted in place of that
  flag's original (pre-redline) zone. A flag whose rule was never
  addressed by an accepted redline keeps its original zone untouched.
  This is "the risk this contract actually carries right now".
- **if_accepted**: the same substitution, but PROPOSED redlines are also
  applied (for any rule an accepted redline hasn't already covered) --
  "the risk picture if every open proposal were accepted too". A
  proposed redline's own residual never leaks into ``current`` -- only
  ``accepted`` ones do.

Both are read-only: this route never writes ``redline.rationale`` (that
happens once, at generation time, in ``generate.py``/``persist.py``) and
never writes S2's own persisted ``risk_score`` column -- it is a
request-time projection computed fresh from whatever is already in the
database, using ``scoring.max_zone_for_flags`` for the rollup exactly as
every other worst-zone computation in this codebase does.

``basis == "partial"`` (a rule with at least one semantic red line
``residual.py`` could not deterministically rescan) displays as the
``"green*"`` marker (plan D8's second decision) whenever the underlying
zone is green -- a caveated green, never a plain one. A flag with no
residual override at all (its rule was never addressed by any redline in
this run) reports ``basis: "original"`` -- it is the flag's own S2-
assessed zone, not a redline-informed one.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError
from app.db.base import get_session_factory
from app.db.repositories import analysis_repo, contract_repo, redline_repo
from app.services.contract_analysis import scoring

router = APIRouter(tags=["redlines"])


async def _get_session() -> AsyncIterator[AsyncSession]:
    factory = get_session_factory()
    async with factory() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(_get_session)]


class ProjectedFlag(BaseModel):
    flag_id: uuid.UUID
    rule_key: str | None = None
    clause_id: uuid.UUID | None = None
    original_zone: str | None = None
    zone: str | None = None
    display_zone: str | None = None
    basis: str = "original"
    redline_id: uuid.UUID | None = None


class ZoneProjection(BaseModel):
    flags: list[ProjectedFlag]
    worst_zone: str | None = None


class RedlineProjectionResponse(BaseModel):
    contract_id: uuid.UUID
    analysis_run_id: uuid.UUID | None = None
    current: ZoneProjection
    if_accepted: ZoneProjection


@dataclass
class _ZoneHolder:
    """The minimal shape ``scoring.max_zone_for_flags`` needs (an object
    with a ``.zone`` attribute) -- a projected zone is a plain string, not
    a real flag/rule row, so this is the cheapest way to reuse that
    helper's own worst-zone-wins/fail-closed-normalisation logic rather
    than reimplementing it here."""

    zone: str | None


def _residual_map(redlines: list, statuses: set[str]) -> dict[str, dict]:
    """Merge ``rationale.residual`` across every redline in *redlines*
    whose ``status`` is in *statuses*, keyed by rule_key. Earlier redlines
    (by ``created_at`` -- callers pass rows already ordered that way) lose
    to later ones on a key collision, matching "the most recent decision
    wins" -- in practice a contract rarely has two decided redlines for
    the same rule_key in one run at all (task 3.8's own `decided` skip
    keeps a clause from being regenerated once decided).
    """
    merged: dict[str, dict] = {}
    for redline in redlines:
        if redline.status not in statuses:
            continue
        residual = (redline.rationale or {}).get("residual")
        if not isinstance(residual, dict):
            continue
        for rule_key, entry in residual.items():
            if rule_key and isinstance(entry, dict):
                merged[rule_key] = entry
    return merged


def _display_zone(zone: str | None, basis: str) -> str | None:
    if zone == "green" and basis == "partial":
        return "green*"
    return zone


def _project(flags: list, accepted: dict[str, dict], proposed: dict[str, dict]) -> ZoneProjection:
    projected: list[ProjectedFlag] = []
    for flag in flags:
        entry = accepted.get(flag.rule_key) if flag.rule_key else None
        if entry is not None:
            zone = entry.get("zone")
            basis = entry.get("basis", "full")
        else:
            entry = proposed.get(flag.rule_key) if flag.rule_key else None
            if entry is not None:
                zone = entry.get("zone")
                basis = entry.get("basis", "full")
            else:
                zone = flag.zone
                basis = "original"
        projected.append(
            ProjectedFlag(
                flag_id=flag.id,
                rule_key=flag.rule_key,
                clause_id=flag.clause_id,
                original_zone=flag.zone,
                zone=zone,
                display_zone=_display_zone(zone, basis),
                basis=basis,
            )
        )
    worst = scoring.max_zone_for_flags(_ZoneHolder(zone=f.zone) for f in projected)
    return ZoneProjection(flags=projected, worst_zone=worst)


@router.get(
    "/redlines/{contract_id}/projection",
    response_model=RedlineProjectionResponse,
    status_code=200,
)
async def get_redline_projection(
    contract_id: uuid.UUID,
    session: SessionDep,
) -> RedlineProjectionResponse:
    """Read-only residual-risk projection for the contract's current
    analysis run. Never mutates anything -- no ``risk_score`` write, no
    ``rationale`` write, no commit.
    """
    contract = await contract_repo.get_contract(session, contract_id)
    if contract is None:
        raise AppError(404, "not_found", f"Contract {contract_id} not found")

    current_run = await analysis_repo.get_current_run(session, contract_id)
    analysis_run_id = current_run.id if current_run is not None else None

    flags = await analysis_repo.get_flags_for_contract(session, contract_id, run_id=analysis_run_id)
    redlines = await redline_repo.get_redlines_for_run(session, contract_id, analysis_run_id)

    accepted_residuals = _residual_map(redlines, {"accepted"})
    proposed_residuals = _residual_map(redlines, {"proposed"})

    current_projection = _project(flags, accepted_residuals, {})
    if_accepted_projection = _project(flags, accepted_residuals, proposed_residuals)

    # redline_id is informational only, filled in after the fact so
    # `_project` itself stays a pure flag -> zone function; a flag's own
    # redline (when one exists in this run, addressed-or-not) is whichever
    # row names it first in `flag_id` or lists it in
    # `rationale.addressed_flag_ids` -- the same "this flag's own redline"
    # relationship the rest of the S3 API already exposes via
    # `redline.flag_id`.
    redline_by_flag_id: dict[uuid.UUID, uuid.UUID] = {}
    for redline in redlines:
        addressed = (redline.rationale or {}).get("addressed_flag_ids") or []
        for raw_id in addressed:
            try:
                redline_by_flag_id.setdefault(uuid.UUID(str(raw_id)), redline.id)
            except (ValueError, TypeError):
                continue
        if redline.flag_id is not None:
            redline_by_flag_id.setdefault(redline.flag_id, redline.id)
    for projection in (current_projection, if_accepted_projection):
        for projected_flag in projection.flags:
            projected_flag.redline_id = redline_by_flag_id.get(projected_flag.flag_id)

    return RedlineProjectionResponse(
        contract_id=contract_id,
        analysis_run_id=analysis_run_id,
        current=current_projection,
        if_accepted=if_accepted_projection,
    )
