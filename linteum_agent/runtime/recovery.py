"""WAL-only recovery diagnostics for context-prepare transactions.

The reducer already clears ``pending_compaction`` / ``pending_reduction`` when
a session is restored; what it cannot do is *report* the start fact that never
received a terminal.  A ``requested`` without its ``applied`` / ``failed`` is an
unclosed transaction: the view is unchanged and a new transaction is allowed,
but operators must still see the anomaly (spec §13.3 / design §4.11.3).

These helpers are intentionally pure: they scan an event sequence, never write
the WAL, never publish, and never call a provider.  The host adds its own clock
and log sink when it turns the summaries into divergence warnings.
"""

from __future__ import annotations

from typing import Iterable, Sequence

from ..bus.event import Event
from .context import (
    compaction_applied_is_v2,
    compaction_failed_is_v2,
    compaction_request_is_v2,
)

_COMPACTION_TERMINALS = frozenset(
    {"context.compaction.applied", "context.compaction.failed"}
)
_REDUCTION_TERMINALS = frozenset(
    {"context.reduction.applied", "context.reduction.failed"}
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


def _payload(event: Event) -> dict:
    return event.payload if isinstance(event.payload, dict) else {}


def _request_id(event: Event) -> str:
    """Resolve the transaction id of a start fact.

    The event id is the canonical transaction id (spec §3.3); the payload
    never carries a second copy of it in v2.
    """
    return str(getattr(event, "id", "") or "")


def _ordered(events: Iterable[Event]) -> list[Event]:
    return sorted(events, key=lambda event: int(getattr(event, "seq", 0) or 0))


def _terminal_ids(event: Event) -> set[str]:
    """Every id a terminal can use to point at its start fact."""
    ids: set[str] = set()
    payload = _payload(event)
    request_id = payload.get("request_id")
    if isinstance(request_id, str) and request_id:
        ids.add(request_id)
    cause_id = getattr(event, "cause_id", None)
    if isinstance(cause_id, str) and cause_id:
        ids.add(cause_id)
    return ids


def _requested_ids(event: Event) -> set[str]:
    """The transaction id is the event id (v2 has no payload echo)."""
    ids = {str(getattr(event, "id", "") or "")}
    ids.discard("")
    return ids


def _unclosed(
    events: Sequence[Event],
    *,
    requested_type: str,
    terminal_types: frozenset,
) -> list[tuple[Event, dict]]:
    ordered = _ordered(events)
    terminals: set[str] = set()
    for event in ordered:
        if event.type in terminal_types:
            terminals.update(_terminal_ids(event))
    unclosed: list[tuple[Event, dict]] = []
    seen: set[str] = set()
    for event in ordered:
        if event.type != requested_type:
            continue
        ids = _requested_ids(event)
        if not ids or ids & terminals:
            continue
        request_id = _request_id(event)
        if request_id in seen:
            continue
        seen.add(request_id)
        unclosed.append((event, _payload(event)))
    return unclosed


def find_unclosed_compactions(events: Sequence[Event]) -> list[dict]:
    """Return compactions whose ``requested`` has no matching terminal.

    Each summary matches the warning fields in design §4.11.3; ``detected_at``
    is deliberately absent because the reducer has no clock and the host adds
    it when logging.  Ordering follows the WAL ``seq`` so repeated scans are
    deterministic.
    """
    return [
        {
            "request_id": _request_id(event),
            "from_index": payload.get("from_index"),
            "to_index": payload.get("to_index"),
            "reason": payload.get("reason"),
            "stability": payload.get("stability"),
            "wal_seq": int(getattr(event, "seq", 0) or 0),
            "event_id": str(getattr(event, "id", "") or ""),
        }
        for event, payload in _unclosed(
            events,
            requested_type="context.compaction.requested",
            terminal_types=_COMPACTION_TERMINALS,
        )
    ]


def find_unclosed_reductions(events: Sequence[Event]) -> list[dict]:
    """Return reductions whose ``requested`` has no matching terminal."""
    return [
        {
            "request_id": _request_id(event),
            "message_index": payload.get("message_index"),
            "tool_call_id": payload.get("tool_call_id"),
            "reason": payload.get("reason"),
            "wal_seq": int(getattr(event, "seq", 0) or 0),
            "event_id": str(getattr(event, "id", "") or ""),
        }
        for event, payload in _unclosed(
            events,
            requested_type="context.reduction.requested",
            terminal_types=_REDUCTION_TERMINALS,
        )
    ]


__all__ = [
    "LegacyCompactionHistoryError",
    "assert_supported_compaction_history",
    "find_unclosed_compactions",
    "find_unclosed_reductions",
]
