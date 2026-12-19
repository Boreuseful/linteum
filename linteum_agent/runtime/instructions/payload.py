"""Shape gate for ``context.instructions.injected`` events and messages."""

from __future__ import annotations

import json
import re
from typing import Optional

from ...bus.event import INLINE_LIMIT
from .model import (
    INSTRUCTION_SOURCE_FORM,
    INSTRUCTION_SOURCE_KIND,
    INSTRUCTION_SOURCE_SCHEMA,
)

_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_SOURCE_KEYS = frozenset({
    "kind",
    "form",
    "schema",
    "baseline",
    "baseline_identity",
    "changes",
})
_CHANGE_KEYS = frozenset({"action", "scope", "path", "digest"})
_MESSAGE_KEYS = frozenset({"role", "content", "source"})
_ACTIONS = frozenset({"set", "replace", "remove"})


def instruction_message_inline_size(message: dict) -> int:
    """UTF-8 JSON size used by I15 (same serialisation, no sort_keys)."""
    return len(json.dumps(message, ensure_ascii=False).encode("utf-8"))


def is_instruction_message(message) -> bool:
    """True when ``message`` carries the workspace-instructions source kind."""
    if not isinstance(message, dict):
        return False
    source = message.get("source")
    return (
        isinstance(source, dict)
        and source.get("kind") == INSTRUCTION_SOURCE_KIND
    )


def validate_instruction_source(source) -> Optional[str]:
    if not isinstance(source, dict):
        return "source must be a mapping"
    keys = set(source)
    allowed = _SOURCE_KEYS | {"reinjected_after"}
    extra = keys - allowed
    if extra:
        return f"source has unknown key(s): {', '.join(sorted(extra))}"
    missing = _SOURCE_KEYS - keys
    if missing:
        return f"source is missing key(s): {', '.join(sorted(missing))}"
    if source.get("kind") != INSTRUCTION_SOURCE_KIND:
        return "source.kind is invalid"
    if source.get("form") != INSTRUCTION_SOURCE_FORM:
        return "source.form is invalid"
    schema = source.get("schema")
    if type(schema) is not int or schema != INSTRUCTION_SOURCE_SCHEMA:
        return "source.schema is unsupported"
    if not isinstance(source.get("baseline"), bool):
        return "source.baseline must be bool"
    identity = source.get("baseline_identity")
    if not isinstance(identity, str) or not _SHA256_RE.match(identity):
        return "source.baseline_identity is invalid"
    if "reinjected_after" in source:
        reinjected = source.get("reinjected_after")
        if not isinstance(reinjected, str) or not reinjected:
            return "source.reinjected_after must be a non-empty string"
    changes = source.get("changes")
    if not isinstance(changes, list):
        return "source.changes must be a list"
    for index, change in enumerate(changes):
        if not isinstance(change, dict):
            return f"source.changes[{index}] must be a mapping"
        extra = set(change) - _CHANGE_KEYS
        if extra:
            return (
                f"source.changes[{index}] has unknown key(s): "
                f"{', '.join(sorted(extra))}"
            )
        missing = _CHANGE_KEYS - set(change)
        if missing:
            return (
                f"source.changes[{index}] is missing key(s): "
                f"{', '.join(sorted(missing))}"
            )
        action = change.get("action")
        if not isinstance(action, str) or action not in _ACTIONS:
            return f"source.changes[{index}].action is invalid"
        for name in ("scope", "path"):
            value = change.get(name)
            if not isinstance(value, str) or not value:
                return f"source.changes[{index}].{name} must be non-empty text"
        digest = change.get("digest")
        if not isinstance(digest, str) or not _SHA256_RE.match(digest):
            return f"source.changes[{index}].digest is invalid"
    return None


def validate_instruction_message(message) -> Optional[str]:
    if not isinstance(message, dict):
        return "message must be a mapping"
    extra = set(message) - _MESSAGE_KEYS
    if extra:
        return f"message has unknown key(s): {', '.join(sorted(extra))}"
    missing = _MESSAGE_KEYS - set(message)
    if missing:
        return f"message is missing key(s): {', '.join(sorted(missing))}"
    if message.get("role") != "user":
        return "message.role must be user"
    content = message.get("content")
    if not isinstance(content, str) or not content:
        return "message.content must be non-empty text"
    problem = validate_instruction_source(message.get("source"))
    if problem is not None:
        return problem
    if instruction_message_inline_size(message) > INLINE_LIMIT:
        return "message exceeds INLINE_LIMIT"
    return None


def validate_instruction_payload(payload) -> Optional[str]:
    if not isinstance(payload, dict):
        return "payload must be a mapping"
    keys = set(payload)
    if keys == {"message"}:
        return validate_instruction_message(payload.get("message"))
    if keys == {"messages"}:
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            return "payload.messages must be a non-empty list"
        for index, message in enumerate(messages):
            problem = validate_instruction_message(message)
            if problem is not None:
                return f"messages[{index}]: {problem}"
        return None
    return "payload must contain exactly message or messages"


def has_baseline_instructions(state) -> bool:
    """True when state already carries a baseline instruction source message."""
    candidates = [
        *(getattr(state, "messages", None) or ()),
        *(getattr(state, "step_inbox", None) or ()),
    ]
    for message in candidates:
        if not isinstance(message, dict):
            continue
        if message.get("role") != "user":
            continue
        if not is_instruction_message(message):
            continue
        source = message.get("source")
        if isinstance(source, dict) and source.get("baseline") is True:
            return True
    return False


__all__ = [
    "has_baseline_instructions",
    "instruction_message_inline_size",
    "is_instruction_message",
    "validate_instruction_message",
    "validate_instruction_payload",
    "validate_instruction_source",
]
