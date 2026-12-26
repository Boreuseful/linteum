"""ResultStore: event-scoped idempotency for tool execution (§12, §24).

The bus is at-least-once, so a redelivered ``tool.call.requested`` must not run
a side-effecting tool twice — "转账会转两次".  The runtime therefore consults
the result store *before* executing (``get``) and records the outcome *after*
(``put``).

The lookup key is built by :func:`tool_result_key` from the **session** and the
triggering ``tool.call.requested`` **event id**.  Provider ``call_id`` values
are only unique within one response (and may be reused in a later request or
another session), so they remain the pairing identifier in event payloads but
are not the result-store key.  Two distinct request events therefore execute
independently even if their ``call_id``/arguments match; only a redelivery of
the same immutable event hits the saved result.

Two backends ship here: an in-memory store for tests and a SQLite store.  The
SQLite backend keeps its current table at ``tool_results_v2``; a legacy
``tool_results`` table keyed by ``call_id`` is deliberately never queried.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from dataclasses import dataclass
from typing import Optional, Protocol, runtime_checkable


def tool_result_key(session_id: str, request_event_id: str) -> str:
    """Build the idempotency key for one ``tool.call.requested`` event."""
    return json.dumps(
        [session_id, request_event_id],
        ensure_ascii=False,
        separators=(",", ":"),
    )


@dataclass(frozen=True, slots=True)
class ToolContent:
    """Structured in-process tool result: ordered text/image content blocks.

    Tool functions return this instead of a string when they need the model to
    see content blocks (Phase 1: ``read_image``).  The runtime validates the
    shape, checks referenced attachments exist, and publishes a plain JSON
    ``content`` list plus a text ``output`` fallback.
    """

    parts: tuple = ()


@runtime_checkable
class ResultStore(Protocol):
    """The narrow surface the tool runtime depends on.

    ``key`` is :func:`tool_result_key` for a tool request event, never a bare
    provider ``call_id``.
    """

    async def get(self, key: str) -> Optional[dict]: ...

    async def put(self, key: str, result: dict) -> None: ...


class InMemoryResultStore:
    """Process-local result table (default for tests and single-process demos)."""

    def __init__(self) -> None:
        self._results: dict[str, dict] = {}

    async def get(self, key: str) -> Optional[dict]:
        cached = self._results.get(key)
        return json.loads(json.dumps(cached)) if cached is not None else None

    async def put(self, key: str, result: dict) -> None:
        # INSERT OR IGNORE semantics: the first result wins.
        self._results.setdefault(key, json.loads(json.dumps(result)))

    def clear(self) -> None:
        self._results.clear()

    def __len__(self) -> int:
        return len(self._results)


class NullResultStore:
    """A store that remembers nothing — effectively disables dedup.

    Useful when a host guarantees exactly-once delivery upstream; the runtime
    still calls ``get``/``put`` symmetrically so wiring stays uniform.
    """

    async def get(self, key: str) -> Optional[dict]:
        return None

    async def put(self, key: str, result: dict) -> None:
        return None


class SqliteResultStore:
    """Durable result table backed by SQLite (WAL mode), one row per event key."""

    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS tool_results_v2 (
        result_key TEXT PRIMARY KEY,
        result     TEXT NOT NULL,
        ts         REAL NOT NULL
    );
    """

    def __init__(self, path: str = ":memory:") -> None:
        self.path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(self._SCHEMA)
        self._conn.commit()

    async def get(self, key: str) -> Optional[dict]:
        return await asyncio.to_thread(self._get_sync, key)

    def _get_sync(self, key: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT result FROM tool_results_v2 WHERE result_key=?", (key,)
            ).fetchone()
        return json.loads(row[0]) if row else None

    async def put(self, key: str, result: dict) -> None:
        await asyncio.to_thread(self._put_sync, key, result)

    def _put_sync(self, key: str, result: dict) -> None:
        import time

        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO tool_results_v2(result_key, result, ts) VALUES (?,?,?)",
                (key, json.dumps(result, ensure_ascii=False), time.time()),
            )
            self._conn.commit()

    async def close(self) -> None:
        await asyncio.to_thread(self._close_sync)

    def _close_sync(self) -> None:
        with self._lock:
            self._conn.close()
