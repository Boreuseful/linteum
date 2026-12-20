"""Visible workspace-instruction source view derived from AgentState."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .payload import is_instruction_message, validate_instruction_source


@dataclass(frozen=True, slots=True)
class VisibleChange:
    scope: str
    path: str
    digest: str
    action: str
    source_index: int
    from_baseline: bool = False


@dataclass(frozen=True, slots=True)
class VisibleInstructions:
    changes: dict[str, VisibleChange] = field(default_factory=dict)
    latest_baseline_identity: Optional[str] = None
    has_visible_baseline: bool = False
    baseline_scopes: frozenset[str] = frozenset()

    def active_changes(self) -> dict[str, VisibleChange]:
        return {
            scope: change
            for scope, change in self.changes.items()
            if change.action in ("set", "replace")
        }


def _compaction_ranges(state) -> list[tuple[int, int]]:
    messages = getattr(state, "messages", None) or ()
    ranges: list[tuple[int, int]] = []
    for record in getattr(state, "compactions", None) or ():
        if not isinstance(record, dict):
            continue
        start, end = record.get("from_index"), record.get("to_index")
        if isinstance(start, bool) or isinstance(end, bool):
            continue
        try:
            start_i, end_i = int(start), int(end)
        except (TypeError, ValueError):
            continue
        if 0 <= start_i < end_i <= len(messages):
            ranges.append((start_i, end_i))
    return ranges


def visible_message_indices(state) -> list[int]:
    """Indices of messages not hidden by any active compaction record."""
    messages = getattr(state, "messages", None) or ()
    hidden = [False] * len(messages)
    for start, end in _compaction_ranges(state):
        for index in range(start, end):
            hidden[index] = True
    return [index for index in range(len(messages)) if not hidden[index]]


def _valid_instruction_message(message) -> Optional[dict]:
    if not isinstance(message, dict) or message.get("role") != "user":
        return None
    if not is_instruction_message(message):
        return None
    source = message.get("source")
    if validate_instruction_source(source) is not None:
        return None
    return source


def visible_instruction_changes(state) -> VisibleInstructions:
    """Fold visible source-tagged messages into the latest state per scope."""
    changes: dict[str, VisibleChange] = {}
    baseline_scopes: set[str] = set()
    identity: Optional[str] = None
    has_baseline = False
    messages = getattr(state, "messages", None) or ()
    for index in visible_message_indices(state):
        if index >= len(messages):
            continue
        source = _valid_instruction_message(messages[index])
        if source is None:
            continue
        is_baseline = source.get("baseline") is True
        if is_baseline:
            has_baseline = True
            identity = source.get("baseline_identity")
            for item in source.get("changes") or ():
                baseline_scopes.add(item["scope"])
        for item in source.get("changes") or ():
            scope = item["scope"]
            previous = changes.get(scope)
            changes[scope] = VisibleChange(
                scope=scope,
                path=item["path"],
                digest=item["digest"],
                action=item["action"],
                source_index=index,
                from_baseline=(
                    previous.from_baseline
                    if previous is not None else scope in baseline_scopes
                ),
            )
    return VisibleInstructions(
        changes=changes,
        latest_baseline_identity=identity,
        has_visible_baseline=has_baseline,
        baseline_scopes=frozenset(baseline_scopes),
    )


def pending_inbox_instructions(state) -> list[dict]:
    """Valid source-tagged instruction messages waiting in ``step_inbox``."""
    result: list[dict] = []
    for message in getattr(state, "step_inbox", None) or ():
        if _valid_instruction_message(message) is not None:
            result.append(message)
    return result


def has_any_baseline_record(state) -> bool:
    """True when messages or inbox contain a source baseline record."""
    candidates = [
        *(getattr(state, "messages", None) or ()),
        *(getattr(state, "step_inbox", None) or ()),
    ]
    for message in candidates:
        source = _valid_instruction_message(message)
        if source is not None and source.get("baseline") is True:
            return True
    return False


def apply_pending_message(
    changes: dict[str, VisibleChange],
    message: dict,
    index: int = -1,
) -> None:
    """Apply one valid instruction message to an existing change map."""
    source = _valid_instruction_message(message)
    if source is None:
        return
    for item in source.get("changes") or ():
        scope = item["scope"]
        previous = changes.get(scope)
        changes[scope] = VisibleChange(
            scope=scope,
            path=item["path"],
            digest=item["digest"],
            action=item["action"],
            source_index=index,
            from_baseline=previous.from_baseline if previous else False,
        )


__all__ = [
    "VisibleChange",
    "VisibleInstructions",
    "apply_pending_message",
    "has_any_baseline_record",
    "pending_inbox_instructions",
    "visible_instruction_changes",
    "visible_message_indices",
]
