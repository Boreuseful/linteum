"""Deterministic tool-output reduction (§3.2 / spec §8.1–§8.2).

Reduction is a **persistent fact**, not a per-request filter: the Agent asks for
it with ``context.reduction.requested``, :class:`ContextReducer` computes a
head/tail trim without any I/O, and the Agent records the replacement content
in ``AgentState.reductions``.  The context builder applies recorded reductions
on every later build, so the same state always derives the same view.

The reducer is a leaf effect: it never reads state, never publishes an
``llm.request`` and never subscribes to anything else.  Every failure becomes a
``context.reduction.failed`` fact instead of an exception escaping the bus.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Optional

from ..bus.artifact import ArtifactStore, NullArtifactStore, hydrate_event
from .context import content_hash, estimate_content_tokens, estimate_tokens
from .errors import ErrorSource, error_info

#: The smallest reduction budget the spec allows (spec §8.2).
MIN_TARGET_TOKENS = 256

MARKER_TEMPLATE = (
    "[tool output trimmed: {omitted:,} tokens omitted; "
    "full output retained in session history]"
)


@dataclass(frozen=True, slots=True)
class ReductionResult:
    """The bounded replacement content and its price."""

    content: object        # str | list | dict
    tokens: int
    original_tokens: int


def _is_text_part(part) -> bool:
    return isinstance(part, dict) and isinstance(part.get("text"), str)


def _text_of(content) -> Optional[str]:
    """Return the reducible text of ``content``, preserving part order."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = [part["text"] for part in content if _is_text_part(part)]
        return "\n".join(texts) if texts else None
    if isinstance(content, dict):
        text = content.get("text")
        return text if isinstance(text, str) else None
    return None


def has_reducible_text(content) -> bool:
    """True when a candidate message contains text the reducer can trim."""
    return bool(_text_of(content))


def _join(head: str, marker: str, tail: str) -> str:
    return "\n".join(part for part in (head, marker, tail) if part)


def _compose(content, head: str, marker: str, tail: str):
    """Rebuild ``content`` with ``head``, the marker and ``tail`` in place."""
    if isinstance(content, str):
        return _join(head, marker, tail)
    if isinstance(content, dict):
        rebuilt = dict(content)
        rebuilt["text"] = _join(head, marker, tail)
        return rebuilt
    if isinstance(content, list):
        text_indices = [
            index for index, part in enumerate(content) if _is_text_part(part)
        ]
        if not text_indices:
            return None
        rebuilt = list(content)
        for index in text_indices:
            rebuilt[index] = dict(content[index])
        first, last = text_indices[0], text_indices[-1]
        if first == last:
            rebuilt[first]["text"] = _join(head, marker, tail)
        else:
            # Keep the head in the first text part and the marker + tail in the
            # last one; middle text parts are fully omitted.  Non-text parts
            # (images/docs) and their positions are untouched.
            rebuilt[first]["text"] = head
            rebuilt[last]["text"] = _join("", marker, tail)
            for index in text_indices[1:-1]:
                rebuilt[index]["text"] = ""
        return rebuilt
    return None


def _overhead(content) -> int:
    """Price everything that is not the reducible text itself."""
    if isinstance(content, str):
        return 0
    if isinstance(content, dict):
        return estimate_content_tokens({**content, "text": ""})
    if isinstance(content, list):
        skeleton = []
        for part in content:
            if _is_text_part(part):
                item = dict(part)
                item["text"] = ""
                skeleton.append(item)
            else:
                skeleton.append(part)
        return estimate_content_tokens(skeleton)
    return 0


def reduce_tool_content(content, *, target_tokens: int) -> Optional[ReductionResult]:
    """Trim ``content`` so its estimate is at most ``target_tokens``.

    ``None`` means "nothing reducible or the budget cannot be met"; the caller
    turns that into a visible ``context.reduction.failed`` fact.
    """
    target = int(target_tokens)
    if target < MIN_TARGET_TOKENS:
        return None
    original = estimate_content_tokens(content)
    if original <= target:
        return None
    combined = _text_of(content)
    if not combined:
        return None
    overhead = _overhead(content)

    def candidate(kept: int) -> Optional[ReductionResult]:
        head_len = kept // 2
        tail_len = kept - head_len
        head = combined[:head_len]
        tail = combined[len(combined) - tail_len:] if tail_len else ""
        kept_tokens = estimate_tokens(head + tail)
        omitted = max(1, original - overhead - kept_tokens)
        marker = MARKER_TEMPLATE.format(omitted=omitted)
        rebuilt = _compose(content, head, marker, tail)
        if rebuilt is None:
            return None
        tokens = estimate_content_tokens(rebuilt)
        return ReductionResult(rebuilt, tokens, original)

    # Largest head/tail that still fits; the predicate is monotone in the kept
    # character count except for the marker's digit width, and every accepted
    # candidate is re-priced before it is returned.
    low, high = 1, len(combined)
    best: Optional[ReductionResult] = None
    while low <= high:
        middle = (low + high) // 2
        result = candidate(middle)
        if result is not None and result.tokens <= target:
            best = result
            low = middle + 1
        else:
            high = middle - 1
    if best is not None and best.tokens < best.original_tokens:
        return best
    return None


class ContextReducer:
    """The only subscriber to ``context.reduction.requested``."""

    def __init__(
        self,
        bus,
        *,
        artifacts: Optional[ArtifactStore] = None,
        auto_subscribe: bool = True,
    ) -> None:
        self.bus = bus
        chosen = artifacts if artifacts is not None else getattr(bus, "artifacts", None)
        self.artifacts = chosen if chosen is not None else NullArtifactStore()
        self._unsubscribe = None
        if auto_subscribe:
            self.subscribe()

    def subscribe(self) -> None:
        if self._unsubscribe is not None:
            return
        self._unsubscribe = self.bus.on(
            "context.reduction.requested", self.on_request
        )

    def close(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None

    async def on_request(self, ev) -> None:
        try:
            ev = await hydrate_event(ev, self.artifacts)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - report, never strand the reducer
            await self._failed(ev, {}, "hydrate", "E_ARTIFACT_MISSING", exc)
            return

        payload = ev.payload if isinstance(ev.payload, dict) else {}
        try:
            content = payload.get("content")
            original_tokens = int(payload.get("original_tokens", 0))
            target_tokens = int(payload.get("target_tokens", 0))
            expected_hash = payload.get("original_hash")
            if not isinstance(expected_hash, str) or expected_hash != content_hash(content):
                raise ValueError("original_hash does not match the supplied content")
            if original_tokens != estimate_content_tokens(content):
                raise ValueError("original_tokens does not match the supplied content")
            result = reduce_tool_content(content, target_tokens=target_tokens)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - reduction failure is data
            await self._failed(
                ev, payload, "reduce", "E_CONTEXT_REDUCTION_INVALID", exc,
            )
            return

        if result is None:
            await self._failed(
                ev, payload, "reduce", "E_CONTEXT_REDUCTION_INVALID",
                ValueError("tool output has no reducible text or cannot meet the budget"),
            )
            return
        if (
            not result.content
            or result.tokens != estimate_content_tokens(result.content)
            or result.tokens >= result.original_tokens
        ):
            await self._failed(
                ev, payload, "validate", "E_CONTEXT_REDUCTION_INVALID",
                ValueError("reduced content failed validation"),
            )
            return

        try:
            await self.bus.publish(ev.child("context.reduction.applied", {
                "request_id": ev.id,
                "message_index": self._index(payload),
                "tool_call_id": payload.get("tool_call_id"),
                "original_hash": payload.get("original_hash"),
                "original_tokens": result.original_tokens,
                "tokens": result.tokens,
                "content": result.content,
                "source_digest": payload.get("source_digest", ""),
                "reducer": "deterministic",
            }))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - transport failure is data too
            await self._failed(
                ev, payload, "reduce", "E_CONTEXT_REDUCTION_INVALID", exc,
            )

    async def _failed(self, ev, payload: dict, stage: str, code: str, exc) -> None:
        detail = str(exc) if exc is not None else code
        info = error_info(
            code,
            source=ErrorSource.CONTEXT.value,
            location="linteum_agent.runtime.reduction.ContextReducer.on_request",
            message=detail or code,
            exc=exc if isinstance(exc, Exception) else None,
            retryable=False,
            enters_history=False,
        ).to_dict()
        try:
            await self.bus.publish(ev.child("context.reduction.failed", {
                "request_id": ev.id,
                "message_index": self._index(payload),
                "tool_call_id": payload.get("tool_call_id"),
                "stage": stage,
                "code": code,
                "error_info": info,
                "retryable": False,
                "view_changed": False,
            }))
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the bus is gone; nothing to deliver
            pass

    @staticmethod
    def _index(payload: dict) -> int:
        try:
            return int(payload.get("message_index", -1))
        except (TypeError, ValueError):
            return -1


__all__ = [
    "ContextReducer",
    "ReductionResult",
    "reduce_tool_content",
    "has_reducible_text",
    "MIN_TARGET_TOKENS",
]
