"""Zone-severity ranking shared across the redline pipeline's zone-clearance
and residual-tracking logic.

Distinct from ``app.services.contract_analysis.models.worse_zone``: both
treat a ``None`` zone the same way (the other side wins outright). The
real difference is normalization -- ``models.worse_zone`` fails closed to
"red" on an unrecognised zone string, while this one treats an
unrecognised zone as rank 0 ("green"). Do not swap one for the other.
"""

from __future__ import annotations

ZONE_RANK: dict[str, int] = {"green": 0, "yellow": 1, "red": 2}


def worse_zone(a: str | None, b: str | None) -> str | None:
    """The more severe of two zones, ``None`` meaning "no opinion" (the
    other side wins outright)."""
    if a is None:
        return b
    if b is None:
        return a
    return a if ZONE_RANK.get(a, 0) >= ZONE_RANK.get(b, 0) else b
