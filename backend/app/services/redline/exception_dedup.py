"""The ``playbook_exception`` dedup-key derivation shared by
``operations._suspend_exception_for_acceptance`` and
``response_runner._suspended_exception_for_redline`` -- both must compute
exactly the same key for the same redline, or one would never find the
open exception row the other opened/suspended.
"""

from __future__ import annotations

import uuid

from app.db.models.analysis import Flag
from app.db.models.redline import Redline
from app.services.approvals import resolver


def dedup_key_for_redline(
    redline: Redline, flag: Flag | None, fallback_rule_key: str | None
) -> str:
    """The ``playbook_exception`` dedup key for *redline*'s own deviation.

    *flag*'s own ``rule_key`` is preferred when present; *fallback_rule_key*
    (the redline's resolved rule, however the caller obtained it) is used
    only when the flag has none.
    """
    rule_key = None
    if flag is not None and flag.rule_key:
        rule_key = flag.rule_key
    elif fallback_rule_key:
        rule_key = fallback_rule_key

    red_line_id = flag.red_line_id if flag is not None else None
    return resolver.dedup_key(
        exception_id=uuid.uuid4(),
        rule_key=rule_key,
        red_line_id=red_line_id,
        flag_id=redline.flag_id,
        clause_key=redline.clause_key,
    )
