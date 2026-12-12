"""WAL support checks for context-compaction history (P1)."""

from __future__ import annotations

from typing import Iterable

from ...bus.event import Event
from .policy import (
    compaction_applied_is_v2,
    compaction_failed_is_v2,
    compaction_request_is_v2,
)


class LegacyCompactionHistoryError(ValueError):
    """The WAL carries a pre-v1 / early-v1 compaction event."""

    def __init__(self, session_id: str, event):
        self.session_id = session_id
        self.event_id = getattr(event, "id", "")
        self.seq = getattr(event, "seq", 0)
        self.event_type = getattr(event, "type", "")
        super().__init__(
            "session WAL contains pre-v1 context-compaction history "
            f"({self.event_type} seq={self.seq}); "
            "start a new session or delete this session"
        )


def assert_supported_compaction_history(
    events: Iterable[Event], *, session_id: str,
) -> None:
    """Reject a session whose WAL has non-v2 compaction facts.

    Shape-only scan: full commit validation stays in the reducer.  A ``failed``
    terminal is allowed to carry an unknown (``-1``) range because a hydrate
    failure has no range; it still needs request correlation and stage/code.
    """
    for event in events:
        if event.type == "context.compaction.requested":
            if not compaction_request_is_v2(event.payload):
                raise LegacyCompactionHistoryError(session_id, event)
        elif event.type == "context.compaction.applied":
            if not compaction_applied_is_v2(event.payload):
                raise LegacyCompactionHistoryError(session_id, event)
        elif event.type == "context.compaction.failed":
            if not compaction_failed_is_v2(event.payload):
                raise LegacyCompactionHistoryError(session_id, event)


__all__ = [
    "LegacyCompactionHistoryError",
    "assert_supported_compaction_history",
]
