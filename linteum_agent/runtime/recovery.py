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

_COMPACTION_TERMINALS = frozenset(
    {"context.compaction.applied", "context.compaction.failed"}
)
_REDUCTION_TERMINALS = frozenset(
    {"context.reduction.applied", "context.reduction.failed"}
)


def _payload(event: Event) -> dict:
    return event.payload if isinstance(event.payload, dict) else {}


def _request_id(event: Event) -> str:
    """Resolve the transaction id of a start fact.

    The event id is the canonical transaction id (spec §3.3); a payload echo is
    accepted for compatibility with hand-written/legacy WAL entries.
    """
    payload = _payload(event)
    request_id = payload.get("request_id")
    if isinstance(request_id, str) and request_id:
        return request_id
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
    """The transaction id is the event id; tolerate a payload echo too."""
    ids = {str(getattr(event, "id", "") or "")}
    payload = _payload(event)
    request_id = payload.get("request_id")
    if isinstance(request_id, str) and request_id:
        ids.add(request_id)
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


__all__ = ["find_unclosed_compactions", "find_unclosed_reductions"]
