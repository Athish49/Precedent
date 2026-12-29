"""Shared clause label for export's 409 blocker body and appendix rows."""

from __future__ import annotations

from app.db.models.clause import Clause


def label_for_clause(clause: Clause | None) -> str:
    if clause is not None:
        if clause.section_number and clause.title:
            return f"{clause.section_number} {clause.title}"
        if clause.title:
            return clause.title
        if clause.section_number:
            return clause.section_number
    # Never leak an internal id -- this label can reach the 409 blocker
    # body and the exported appendix alike.
    return "Unidentified clause"
