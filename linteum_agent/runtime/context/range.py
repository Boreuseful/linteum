"""Tool-pair range helpers used by selection and commit validation."""

from __future__ import annotations

from typing import Optional, Sequence

from ..instructions.payload import is_instruction_message


# ── selection (spec §8.5) ──────────────────────────────────────────────────
def pair_table(messages: Sequence[dict]) -> Optional[dict]:
    """Map ``call_id -> {call_index, result_index}`` or ``None`` if malformed."""
    pairs: dict = {}
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            return None
        role = message.get("role")
        if role == "assistant":
            for call in message.get("tool_calls") or ():
                if not isinstance(call, dict):
                    return None
                call_id = call.get("call_id") or call.get("id")
                if not call_id:
                    return None
                entry = pairs.get(call_id)
                if entry is None:
                    pairs[call_id] = {"call_index": index, "result_index": None}
                elif entry["call_index"] == -1:
                    entry["call_index"] = index
                else:
                    return None  # duplicate call id
        elif role == "tool":
            call_id = message.get("tool_call_id")
            if not call_id:
                return None
            entry = pairs.get(call_id)
            if entry is None:
                pairs[call_id] = {"call_index": -1, "result_index": index}
            elif entry["result_index"] is not None:
                return None  # duplicate result for one call
            else:
                entry["result_index"] = index
    return pairs


def range_balanced(messages: Sequence[dict], start: int, end: int, pairs: dict) -> bool:
    """True when ``[start, end)`` contains whole tool pairs only (spec §8.5.2)."""
    for pair in pairs.values():
        call_index, result_index = pair["call_index"], pair["result_index"]
        if start <= call_index < end:
            if result_index is None or not (start <= result_index < end):
                return False
        result = result_index if result_index is not None else -1
        if start <= result < end:
            if not (start <= call_index < end):
                return False
    for index in range(start, end):
        message = messages[index]
        if not isinstance(message, dict) or message.get("role") != "tool":
            continue
        call_id = message.get("tool_call_id")
        pair = pairs.get(call_id)
        if pair is None or not (start <= pair["call_index"] < end):
            return False
    return True


def tail_starts_with_tool(messages: Sequence[dict], cut: int) -> bool:
    """A tool result at ``cut`` would be orphaned from its call (spec §8.5.2)."""
    if cut < 0 or cut >= len(messages) or not isinstance(messages[cut], dict):
        return False
    return messages[cut].get("role") == "tool"


def _boundary_kind(message: dict) -> str:
    if not isinstance(message, dict):
        return "other"
    role = message.get("role")
    if (
        role == "user"
        and not message.get("background_notification")
        and not is_instruction_message(message)
    ):
        return "human_user"
    if role == "assistant":
        return "assistant_step"
    return "other"


__all__ = [
    "pair_table",
    "range_balanced",
    "tail_starts_with_tool",
]
