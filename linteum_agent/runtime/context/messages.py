"""Provider-safe message projection, token pricing and digest helpers.

The public names are re-exported by :mod:`linteum_agent.runtime.context`.
"""

from __future__ import annotations

import hashlib
import json
from typing import Sequence

from ..llm.canonical import (
    estimate_image_tokens,
    estimate_tokens,
    is_image_part,
)


def canonical_json(value) -> str:
    """The one canonical JSON encoding used by estimates, digests and hashes."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def estimate_content_tokens(content) -> int:
    """Price one message ``content`` value (spec §6.1).

    Plain strings and text-only structured content keep the historical
    canonical-JSON pricing.  A list containing image blocks prices each image
    through the shared fixed estimator and its text blocks as ordinary text.
    """
    if content is None:
        return 0
    if isinstance(content, str):
        return estimate_tokens(content)
    if isinstance(content, dict):
        if is_image_part(content):
            return estimate_image_tokens(content)
        return estimate_tokens(canonical_json(content))
    if isinstance(content, list):
        if not any(is_image_part(part) for part in content):
            return estimate_tokens(canonical_json(content))
        text = "".join(
            part["text"] for part in content
            if isinstance(part, dict) and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        )
        total = estimate_tokens(text)
        other: list = []
        for part in content:
            if is_image_part(part):
                total += estimate_image_tokens(part)
            elif isinstance(part, dict) and part.get("type") == "text" \
                    and isinstance(part.get("text"), str):
                continue
            elif isinstance(part, str):
                text_extra = part
                total += estimate_tokens(text_extra)
            else:
                other.append(part)
        if other:
            total += estimate_tokens(canonical_json(other))
        return total
    return estimate_tokens(str(content))


def estimate_message_tokens(message: dict) -> int:
    """Price one message: content + tool calls + reasoning (spec §6.1)."""
    total = estimate_content_tokens(message.get("content"))
    for call in message.get("tool_calls") or ():
        total += estimate_tokens(canonical_json(call))
    reasoning = message.get("reasoning")
    if reasoning:
        if isinstance(reasoning, str):
            total += estimate_tokens(reasoning)
        else:
            total += estimate_tokens(canonical_json(reasoning))
    return total


def estimate_messages_tokens(messages: Sequence[dict]) -> int:
    """Price a message sequence; every caller must use this function (P4)."""
    return sum(estimate_message_tokens(message) for message in messages)


def estimate_tools_tokens(tools: Sequence[dict]) -> int:
    """Price tool declarations exactly like a provider request envelope."""
    return sum(estimate_tokens(canonical_json(tool)) for tool in tools)


def estimate_plan_tokens(messages: Sequence[dict], tools: Sequence[dict]) -> int:
    """Price the whole request envelope: messages + tool declarations."""
    return estimate_messages_tokens(messages) + estimate_tools_tokens(tools)


def content_hash(value) -> str:
    """Hash a content value for reduction request/record correlation (spec §3.2).

    The Agent and the reducer must call this one function so a late or
    duplicate ``applied`` can be matched against the original message.
    """
    blob = canonical_json({"content": value})
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def digest_messages(messages: Sequence[dict]) -> str:
    """Canonical hash of one message range (spec §6.5).

    The snapshot and the future commit check must both call this function on
    ``normalise_message`` output; hashing the raw state would give a different
    value whenever an internal-only field is present.
    """
    blob = canonical_json({"messages": list(messages)})
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()

# ── derived message views (spec §8.5.1) ────────────────────────────────────
def _reduction_index(state) -> dict:
    index: dict = {}
    for record in getattr(state, "reductions", None) or ():
        if not isinstance(record, dict):
            continue
        try:
            index[int(record["message_index"])] = record
        except (KeyError, TypeError, ValueError):
            continue
    return index


def _view_message(state, index: int, records: dict) -> dict:
    message = dict(state.messages[index])
    record = records.get(index)
    if record is not None and record.get("content") is not None:
        message["content"] = record["content"]
    return normalise_message(message)


def view_message(state, index: int) -> dict:
    """The provider-safe message at ``index`` after recorded reductions."""
    return _view_message(state, index, _reduction_index(state))


def range_view_tokens(state, start: int, end: int) -> int:
    """Price the reduced view of ``state.messages[start:end]``."""
    return sum(
        estimate_message_tokens(view_message(state, index))
        for index in range(start, end)
    )

def normalise_message(message: dict) -> dict:
    """Project an internal state message onto the provider-safe message shape."""
    normalised = {"role": message.get("role", "user")}
    normalised["content"] = message.get("content", "")
    if message.get("tool_calls"):
        normalised["tool_calls"] = message["tool_calls"]
    if message.get("tool_call_id") is not None:
        normalised["tool_call_id"] = message["tool_call_id"]
    if message.get("reasoning") is not None:
        normalised["reasoning"] = message["reasoning"]
    return normalised


__all__ = [
    "canonical_json",
    "content_hash",
    "digest_messages",
    "estimate_content_tokens",
    "estimate_message_tokens",
    "estimate_messages_tokens",
    "estimate_plan_tokens",
    "estimate_tools_tokens",
    "normalise_message",
    "range_view_tokens",
    "view_message",
]
