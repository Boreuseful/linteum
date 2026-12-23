"""LLM response cache keyed by session + request-event identity (§12, §44.1).

The cache is an idempotency/replay mechanism for one immutable ``llm.request``
event: a redelivered or replayed request must not call the provider again.
It is **not** a cross-session or content-based response cache.

``request_hash`` remains the canonical request-content digest (I28): it includes
``provider`` + ``adapter_version`` + ``model`` so the same canonical request
cannot be confused across providers or adapter versions.  The cache lookup key
(:func:`request_cache_key`) embeds that digest together with the session and
request-event identity, so only the *same* event can hit; a new event with
identical content in the same or another session always misses and calls the
provider again.
"""

from __future__ import annotations

import hashlib
import json
from typing import Optional

from .canonical import LlmRequest, LlmResponse


def request_hash(req: LlmRequest, adapter, model: str) -> str:
    """Deterministic request-content digest (I28)."""
    payload = {
        "provider": adapter.provider,
        "adapter_version": adapter.adapter_version,  # ★ required by I28
        "model": model,
        "req": req.to_dict(),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def request_cache_key(
    req: LlmRequest,
    adapter,
    model: str,
    *,
    session_id: str,
    request_event_id: str,
) -> str:
    """Event-scoped idempotency key for one ``llm.request`` event.

    A cache hit means "this exact request event already completed"; two
    distinct events (even in different sessions with byte-identical requests)
    must never share an entry.  The content digest is kept as part of the key
    for route/integrity checks, but it is not the identity on its own.
    """
    payload = {
        "kind": "llm-response",
        "session_id": session_id,
        "request_event_id": request_event_id,
        "provider": adapter.provider,
        "adapter_version": adapter.adapter_version,
        "model": model,
        "request_digest": request_hash(req, adapter, model),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class LlmCache:
    """In-memory result cache.  A real deployment backs this with the WAL/artifact."""

    def __init__(self, *, max_size: int = 10_000) -> None:
        self.max_size = max_size
        self._store: dict = {}
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> Optional[LlmResponse]:
        response = self._store.get(key)
        if response is None:
            self.misses += 1
        else:
            self.hits += 1
        return response

    def put(self, key: str, response: LlmResponse) -> None:
        if len(self._store) >= self.max_size:
            self._store.pop(next(iter(self._store)))
        self._store[key] = response

    def clear(self) -> None:
        self._store.clear()

    def __len__(self) -> int:
        return len(self._store)
