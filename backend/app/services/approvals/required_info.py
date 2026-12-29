"""Normalisation of ``Approver.required_info``/``playbook_exception.required_info``
shared by ``app.services.redline.operations``, ``app.workflows.gate``, and
``app.api.routes.exceptions``.

Migration 029 made ``playbook_exception.required_info`` a JSON list, but
the resolver's hard-override/position/red-line paths still return ``{}``
and the escalation matrix returns the escalation policy's own dict -- so a
dict's keys are treated as the item list, the same way
``app.services.approvals.workflow._required_info_items`` reads either
shape back (that function takes a ``PlaybookException`` row rather than a
raw value, so it is kept separate rather than merged here).
"""

from __future__ import annotations


def required_info_list(info: dict | list | None) -> list[str]:
    """Normalise ``info`` to the JSON-list shape described above."""
    if isinstance(info, dict):
        return list(info.keys())
    if isinstance(info, list):
        return list(info)
    return []
