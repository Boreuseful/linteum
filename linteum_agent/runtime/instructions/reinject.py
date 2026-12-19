"""Pure compaction reinjection for recorded workspace instruction messages."""

from __future__ import annotations

import copy
from typing import Callable, Optional

from ...bus.event import INLINE_LIMIT
from .payload import (
    instruction_message_inline_size,
    is_instruction_message,
    validate_instruction_message,
)
from .render import as_replacement_baseline


def reinject_compacted_instructions(
    state,
    record: dict,
    *,
    warn: Optional[Callable[[str], None]] = None,
) -> int:
    """Copy instruction messages covered by a new compaction record to the tail."""
    if not isinstance(record, dict):
        return 0
    request_id = record.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        return 0
    try:
        start = int(record["from_index"])
        end = int(record["to_index"])
    except (KeyError, TypeError, ValueError):
        return 0
    messages = state.messages
    if start < 0 or end > len(messages) or start >= end:
        return 0

    copies: list[dict] = []
    for index in range(start, end):
        message = messages[index]
        if not is_instruction_message(message):
            continue
        if validate_instruction_message(message) is not None:
            continue
        copied = copy.deepcopy(message)
        source = copied["source"]
        if source.get("baseline") is True:
            copied["content"] = as_replacement_baseline(copied["content"])
        source["reinjected_after"] = request_id
        if instruction_message_inline_size(copied) > INLINE_LIMIT:
            source.pop("reinjected_after", None)
        if instruction_message_inline_size(copied) > INLINE_LIMIT:
            if warn is not None:
                try:
                    warn(
                        f"instruction message at index {index} exceeds "
                        "INLINE_LIMIT after compaction reinjection; skipped"
                    )
                except Exception:  # noqa: BLE001 - observability must not break
                    pass
            continue
        copies.append(copied)
    messages.extend(copies)
    return len(copies)


__all__ = ["reinject_compacted_instructions"]
