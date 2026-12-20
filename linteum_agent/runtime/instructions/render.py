"""Deterministic model-facing rendering for workspace instructions (phase 1)."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Optional, Sequence

from ...bus.event import INLINE_LIMIT
from .model import (
    ADDITIONAL_SUBFOLDER_INTRO,
    ADDITIONAL_USER_GLOBAL_INTRO,
    ADDITIONAL_WORKSPACE_INTRO,
    AGENT_INSTRUCTIONS_INTRO,
    COMPACT_AGENT_INSTRUCTIONS_INTRO,
    ESCAPED_SYSTEM_REMINDER_CLOSE,
    INSTRUCTION_MESSAGE_HEADROOM,
    INSTRUCTION_SOURCE_FORM,
    INSTRUCTION_SOURCE_KIND,
    INSTRUCTION_SOURCE_SCHEMA,
    NO_ACTIVE_INSTRUCTIONS_TEXT,
    REMOVED_INSTRUCTIONS_INTRO,
    REPLACEMENT_AGENT_INSTRUCTIONS_INTRO,
    REPLACEMENT_COMPACT_AGENT_INSTRUCTIONS_INTRO,
    SYSTEM_REMINDER_CLOSE,
    SYSTEM_REMINDER_OPEN,
    UPDATED_INSTRUCTIONS_INTRO,
    InstructionChange,
    InstructionFile,
)


@dataclass(frozen=True, slots=True)
class _Truncated:
    file: InstructionFile
    original_bytes: int
    included_bytes: int


@dataclass(frozen=True, slots=True)
class _Rendered:
    text: str
    omitted: tuple = ()
    truncated: tuple = ()
    represented: tuple = ()
    sections: tuple = ()
    intro: Optional[str] = None


def _byte_len(value: str) -> int:
    return len(value.encode("utf-8"))


def _truncate_utf8(value: str, max_bytes: int) -> str:
    data = value.encode("utf-8")
    if len(data) <= max_bytes:
        return value
    end = max(0, int(max_bytes))
    while end > 0 and end < len(data) and (data[end] & 0xC0) == 0x80:
        end -= 1
    return data[:end].decode("utf-8", "ignore")


def _escape_frame_body(body: str) -> str:
    return body.replace(SYSTEM_REMINDER_CLOSE, ESCAPED_SYSTEM_REMINDER_CLOSE)


def _section_text(file: InstructionFile) -> str:
    return f"Instructions from: {file.display_path}\n\n{file.content}"


def _marker_text(max_bytes: int, omitted: Sequence[InstructionFile],
                 truncated: Sequence[_Truncated]) -> str:
    if not omitted and not truncated:
        return ""
    parts: list[str] = []
    if omitted:
        parts.append("omitted " + ", ".join(item.display_path for item in omitted))
    if truncated:
        parts.append(
            "truncated " + ", ".join(
                f"{item.file.display_path} from {item.original_bytes} "
                f"to {item.included_bytes} bytes"
                for item in truncated
            )
        )
    return f"Workspace instruction budget {max_bytes} bytes: " + "; ".join(parts)


def _build_text(
    files: Sequence[InstructionFile],
    max_bytes: int,
    omitted: Sequence[InstructionFile],
    truncated: Sequence[_Truncated],
    intro: str,
) -> str:
    marker = _marker_text(max_bytes, omitted, truncated)
    blocks = [marker, intro, *(_section_text(item) for item in files)]
    body = "\n\n".join(block for block in blocks if block)
    return "\n".join((
        SYSTEM_REMINDER_OPEN,
        _escape_frame_body(body),
        SYSTEM_REMINDER_CLOSE,
    ))


def _with_content(file: InstructionFile, content: str) -> InstructionFile:
    return replace(file, content=content)


def _truncate_to_fit(
    most: InstructionFile,
    omitted: Sequence[InstructionFile],
    max_bytes: int,
    intro: str,
) -> Optional[tuple[str, InstructionFile, int]]:
    original_bytes = _byte_len(most.content)
    low, high = 0, original_bytes
    best: Optional[tuple[str, InstructionFile, int]] = None
    while low <= high:
        mid = (low + high) // 2
        candidate_content = _truncate_utf8(most.content, mid)
        included = _byte_len(candidate_content)
        candidate = _with_content(most, candidate_content)
        record = _Truncated(most, original_bytes, included)
        text = _build_text([candidate], max_bytes, omitted, (record,), intro)
        if _byte_len(text) <= max_bytes:
            best = (text, candidate, included)
            low = mid + 1
        else:
            high = mid - 1
    return best


def _render_chain(
    files: Sequence[InstructionFile],
    max_bytes: int,
    style_intro: str,
    compact_intro: str = COMPACT_AGENT_INSTRUCTIONS_INTRO,
) -> _Rendered:
    files = tuple(files)
    if max_bytes <= 0:
        return _Rendered(text="", omitted=files)

    full_text = _build_text(files, max_bytes, (), (), style_intro)
    if _byte_len(full_text) <= max_bytes:
        return _Rendered(
            text=full_text,
            represented=files,
            sections=files,
            intro=style_intro,
        )

    for start in range(1, len(files)):
        included = files[start:]
        omitted = files[:start]
        suffix_text = _build_text(included, max_bytes, omitted, (), style_intro)
        if _byte_len(suffix_text) <= max_bytes:
            return _Rendered(
                text=suffix_text,
                omitted=omitted,
                represented=included,
                sections=included,
                intro=style_intro,
            )

    most = files[-1]
    omitted = files[:-1]
    original_bytes = _byte_len(most.content)
    for intro in (style_intro, compact_intro):
        fit = _truncate_to_fit(most, omitted, max_bytes, intro)
        if fit is None:
            continue
        text, candidate, included_bytes = fit
        record = _Truncated(most, original_bytes, included_bytes)
        represented = (
            (most,) if included_bytes > 0 or original_bytes == 0 else ()
        )
        return _Rendered(
            text=text,
            omitted=omitted,
            truncated=(record,),
            represented=represented,
            sections=(candidate,),
            intro=intro,
        )

    record = _Truncated(most, original_bytes, 0)
    heading = _with_content(most, "")
    notice = _marker_text(max_bytes, omitted, (record,))
    compact_with_heading = _escape_frame_body(
        "\n\n".join((notice, _section_text(heading)))
    )
    if _byte_len(compact_with_heading) <= max_bytes:
        return _Rendered(
            text=compact_with_heading,
            omitted=omitted,
            truncated=(record,),
            represented=((most,) if original_bytes == 0 else ()),
            sections=(heading,),
            intro=None,
        )
    escaped_notice = _escape_frame_body(notice)
    text = (
        escaped_notice
        if _byte_len(escaped_notice) <= max_bytes
        else _truncate_utf8(escaped_notice, max_bytes)
    )
    return _Rendered(
        text=text,
        omitted=omitted,
        truncated=(record,),
        represented=(),
        sections=(),
        intro=None,
    )


def _in_loaded_order(
    files: Sequence[InstructionFile],
    items: Sequence,
) -> tuple:
    position = {item.scope: index for index, item in enumerate(files)}
    return tuple(
        sorted(items, key=lambda item: position.get(_scope_of(item), len(files)))
    )


def _scope_of(item) -> str:
    if isinstance(item, _Truncated):
        return item.file.scope
    return item.scope


def _render_chains(
    files: Sequence[InstructionFile],
    max_bytes: int,
    style_intro: str,
    compact_intro: str = COMPACT_AGENT_INSTRUCTIONS_INTRO,
) -> _Rendered:
    whole = _render_chain(files, max_bytes, style_intro, compact_intro)
    user_global = tuple(item for item in files if item.chain == "user-global")
    project = tuple(item for item in files if item.chain != "user-global")
    if (
        max_bytes <= 0
        or not user_global
        or not project
        or (not whole.omitted and not whole.truncated)
    ):
        return whole

    chains = (
        _render_chain(user_global, max_bytes, style_intro, compact_intro),
        _render_chain(project, max_bytes, style_intro, compact_intro),
    )
    omitted = _in_loaded_order(
        files, [item for chain in chains for item in chain.omitted]
    )
    sections = _in_loaded_order(
        files, [item for chain in chains for item in chain.sections]
    )
    represented = _in_loaded_order(
        files, [item for chain in chains for item in chain.represented]
    )
    truncated = _in_loaded_order(
        files, [item for chain in chains for item in chain.truncated]
    )
    intros = [chain.intro for chain in chains if chain.intro is not None]
    if style_intro in intros:
        intro = style_intro
    elif intros:
        intro = intros[0]
    else:
        intro = ""
    text = _build_text(sections, max_bytes, omitted, truncated, intro)
    if _byte_len(text) > 2 * max_bytes:
        return whole
    return _Rendered(
        text=text,
        omitted=omitted,
        truncated=truncated,
        represented=represented,
        sections=sections,
        intro=intro,
    )


def _assemble_message(rendered: _Rendered, baseline_identity: str) -> dict:
    changes = [
        {
            "action": "set",
            "scope": item.scope,
            "path": item.display_path,
            "digest": item.digest,
        }
        for item in rendered.represented
    ]
    return {
        "role": "user",
        "content": rendered.text,
        "source": {
            "kind": INSTRUCTION_SOURCE_KIND,
            "form": INSTRUCTION_SOURCE_FORM,
            "schema": INSTRUCTION_SOURCE_SCHEMA,
            "baseline": True,
            "baseline_identity": baseline_identity,
            "changes": changes,
        },
    }


@dataclass(frozen=True, slots=True)
class _PackItem:
    key: object
    content: Optional[str]
    splittable: bool


class _Unrepresentable(Exception):
    def __init__(self, item):
        super().__init__("unrepresentable instruction section")
        self.item = item


def _json_message_size(message: dict) -> int:
    return len(json.dumps(message, ensure_ascii=False).encode("utf-8"))


def _assemble_instruction_message(
    text: str,
    changes: Sequence[dict],
    *,
    identity: str,
    baseline: bool,
) -> dict:
    return {
        "role": "user",
        "content": text,
        "source": {
            "kind": INSTRUCTION_SOURCE_KIND,
            "form": INSTRUCTION_SOURCE_FORM,
            "schema": INSTRUCTION_SOURCE_SCHEMA,
            "baseline": baseline,
            "baseline_identity": identity,
            "changes": [dict(item) for item in changes],
        },
    }


def _pack_sections(
    items: Sequence[_PackItem],
    *,
    render_chunk,
    changes: Sequence[dict],
    identity: str,
    baseline: bool,
    limit: int,
) -> list[dict]:
    """Greedily pack sections into frames each below ``limit`` bytes."""
    def make_message(chunk, first: bool) -> dict:
        text = render_chunk(chunk, first)
        return _assemble_instruction_message(
            text, changes, identity=identity, baseline=baseline,
        )

    def fits(chunk, first: bool) -> bool:
        return _json_message_size(make_message(chunk, first)) <= limit

    messages: list[dict] = []
    chunk: list[_PackItem] = []

    def flush() -> None:
        nonlocal chunk
        if chunk:
            messages.append(make_message(chunk, not messages))
            chunk = []

    for item in items:
        if fits([*chunk, item], not messages):
            chunk.append(item)
            continue
        if chunk:
            flush()
        if fits([item], not messages):
            chunk = [item]
            continue
        if not item.splittable or not item.content:
            raise _Unrepresentable(item)
        remaining = item.content
        while remaining:
            first = not messages
            encoded_len = _byte_len(remaining)
            low, high = 1, encoded_len
            best: Optional[str] = None
            while low <= high:
                mid = (low + high) // 2
                prefix = _truncate_utf8(remaining, mid)
                if not prefix:
                    high = mid - 1
                    continue
                candidate = replace(item, content=prefix)
                if fits([candidate], first):
                    best = prefix
                    low = mid + 1
                else:
                    high = mid - 1
            if not best:
                raise _Unrepresentable(item)
            piece = replace(item, content=best)
            messages.append(make_message([piece], first))
            remaining = remaining[len(best):]
        chunk = []
    flush()
    return messages


def _render_baseline_chunk(
    chunk: Sequence[_PackItem],
    first: bool,
    rendered: _Rendered,
    max_bytes: int,
) -> str:
    files = [
        _with_content(item.key, item.content or "")
        for item in chunk
    ]
    if first:
        return _build_text(
            files,
            max_bytes,
            rendered.omitted,
            rendered.truncated,
            rendered.intro or "",
        )
    return _build_text(files, max_bytes, (), (), "")


def render_baseline_messages(
    files: Sequence[InstructionFile],
    *,
    max_bytes: int,
    baseline_identity: str,
    replacement: bool = False,
) -> list[dict]:
    """Render the baseline as one or more messages within INLINE_LIMIT."""
    files = tuple(files)
    if not files or max_bytes <= 0:
        return []
    intro = (
        REPLACEMENT_AGENT_INSTRUCTIONS_INTRO
        if replacement else AGENT_INSTRUCTIONS_INTRO
    )
    compact = (
        REPLACEMENT_COMPACT_AGENT_INSTRUCTIONS_INTRO
        if replacement else COMPACT_AGENT_INSTRUCTIONS_INTRO
    )
    rendered = _render_chains(files, max_bytes, intro, compact)
    if not rendered.text:
        return []
    changes = [
        {
            "action": "set",
            "scope": item.scope,
            "path": item.display_path,
            "digest": item.digest,
        }
        for item in rendered.represented
    ]
    full = _assemble_instruction_message(
        rendered.text, changes, identity=baseline_identity, baseline=True,
    )
    limit = INLINE_LIMIT - INSTRUCTION_MESSAGE_HEADROOM
    if _json_message_size(full) <= limit:
        return [full]
    items = [
        _PackItem(key=item, content=item.content, splittable=True)
        for item in rendered.sections
    ]
    try:
        return _pack_sections(
            items,
            render_chunk=lambda chunk, first: _render_baseline_chunk(
                chunk, first, rendered, max_bytes,
            ),
            changes=changes,
            identity=baseline_identity,
            baseline=True,
            limit=limit,
        )
    except _Unrepresentable:
        if max_bytes <= 1:
            return []
        return render_baseline_messages(
            files,
            max_bytes=max(1, max_bytes // 2),
            baseline_identity=baseline_identity,
            replacement=replacement,
        )


def render_baseline_message(
    files: Sequence[InstructionFile],
    *,
    max_bytes: int,
    baseline_identity: str,
) -> Optional[dict]:
    """Backward-compatible singular renderer (returns the first message)."""
    messages = render_baseline_messages(
        files, max_bytes=max_bytes, baseline_identity=baseline_identity,
    )
    return messages[0] if messages else None


def render_empty_baseline_message(baseline_identity: str) -> dict:
    text = (
        SYSTEM_REMINDER_OPEN
        + "\n"
        + NO_ACTIVE_INSTRUCTIONS_TEXT
        + "\n"
        + SYSTEM_REMINDER_CLOSE
    )
    return _assemble_instruction_message(
        text, (), identity=baseline_identity, baseline=True,
    )


# ── phase 2 change rendering ───────────────────────────────────────────────

@dataclass(frozen=True, slots=True)
class _TruncatedChange:
    change: InstructionChange
    original_bytes: int
    included_bytes: int


@dataclass(frozen=True, slots=True)
class _ChangeRendered:
    text: str
    omitted: tuple = ()
    truncated: tuple = ()
    represented: tuple = ()
    sections: tuple = ()


def _change_section_text(
    change: InstructionChange,
    content: Optional[str] = None,
) -> str:
    if change.action == "set":
        if change.chain == "user-global":
            intro = ADDITIONAL_USER_GLOBAL_INTRO
        elif change.workspace_dir and change.workspace_dir not in ("", "."):
            intro = ADDITIONAL_SUBFOLDER_INTRO.format(
                directory=change.workspace_dir,
            )
        else:
            intro = ADDITIONAL_WORKSPACE_INTRO
        body = change.content if content is None else content
        return (
            f"Additional instructions from: {change.path}\n\n{intro}\n\n"
            f"{body or ''}"
        )
    if change.action == "replace":
        body = change.content if content is None else content
        return (
            f"Updated instructions from: {change.path}\n\n"
            f"{UPDATED_INSTRUCTIONS_INTRO}\n\n{body or ''}"
        )
    return (
        f"Instructions removed: {change.path}\n\n"
        f"{REMOVED_INSTRUCTIONS_INTRO}"
    )


def _change_marker(
    max_bytes: int,
    omitted: Sequence[InstructionChange],
    truncated: Sequence[_TruncatedChange],
) -> str:
    parts: list[str] = []
    if omitted:
        parts.append("omitted " + ", ".join(item.path for item in omitted))
    if truncated:
        parts.append(
            "truncated " + ", ".join(
                f"{item.change.path} from {item.original_bytes} "
                f"to {item.included_bytes} bytes"
                for item in truncated
            )
        )
    if not parts:
        return ""
    return (
        f"Workspace instruction budget {max_bytes} bytes: "
        + "; ".join(parts)
    )


def _build_change_text(
    sections: Sequence[tuple[InstructionChange, Optional[str]]],
    max_bytes: int,
    omitted: Sequence[InstructionChange] = (),
    truncated: Sequence[_TruncatedChange] = (),
) -> str:
    if not sections:
        return ""
    marker = _change_marker(max_bytes, omitted, truncated)
    blocks = [marker] if marker else []
    blocks.extend(
        _change_section_text(change, content)
        for change, content in sections
    )
    body = "\n\n".join(blocks)
    return "\n".join((
        SYSTEM_REMINDER_OPEN,
        _escape_frame_body(body),
        SYSTEM_REMINDER_CLOSE,
    ))


def _change_sections(changes: Sequence[InstructionChange]) -> list:
    return [
        (
            change,
            None if change.action == "remove" else (change.content or ""),
        )
        for change in changes
    ]


def _truncate_change_to_fit(
    change: InstructionChange,
    omitted: Sequence[InstructionChange],
    max_bytes: int,
) -> Optional[tuple[str, str, int]]:
    content = change.content or ""
    original = _byte_len(content)
    low, high = 0, original
    best: Optional[tuple[str, str, int]] = None
    while low <= high:
        mid = (low + high) // 2
        candidate = _truncate_utf8(content, mid)
        included = _byte_len(candidate)
        record = _TruncatedChange(change, original, included)
        text = _build_change_text(
            [(change, candidate)], max_bytes, omitted, (record,),
        )
        if _byte_len(text) <= max_bytes:
            best = (text, candidate, included)
            low = mid + 1
        else:
            high = mid - 1
    return best


def _render_change_chain(
    changes: Sequence[InstructionChange],
    max_bytes: int,
) -> _ChangeRendered:
    changes = tuple(changes)
    if max_bytes <= 0 or not changes:
        return _ChangeRendered("", omitted=changes)

    sections = _change_sections(changes)
    full_text = _build_change_text(sections, max_bytes)
    if _byte_len(full_text) <= max_bytes:
        return _ChangeRendered(
            full_text, represented=changes, sections=tuple(sections),
        )

    for start in range(1, len(changes)):
        included = changes[start:]
        omitted = changes[:start]
        candidate_sections = _change_sections(included)
        text = _build_change_text(
            candidate_sections, max_bytes, omitted, (),
        )
        if _byte_len(text) <= max_bytes:
            return _ChangeRendered(
                text,
                omitted=omitted,
                represented=included,
                sections=tuple(candidate_sections),
            )

    last = changes[-1]
    omitted = changes[:-1]
    if last.action in ("set", "replace"):
        fit = _truncate_change_to_fit(last, omitted, max_bytes)
        if fit is not None:
            text, content, included_bytes = fit
            original = _byte_len(last.content or "")
            record = _TruncatedChange(last, original, included_bytes)
            represented = (
                (last,) if included_bytes > 0 or original == 0 else ()
            )
            return _ChangeRendered(
                text,
                omitted=omitted,
                truncated=(record,),
                represented=represented,
                sections=((last, content),),
            )
    return _ChangeRendered("", omitted=changes)


def _render_change_chains(
    changes: Sequence[InstructionChange],
    max_bytes: int,
) -> _ChangeRendered:
    changes = tuple(changes)
    whole = _render_change_chain(changes, max_bytes)
    user_global = tuple(item for item in changes if item.chain == "user-global")
    project = tuple(item for item in changes if item.chain != "user-global")
    if (
        max_bytes <= 0
        or not user_global
        or not project
        or (not whole.omitted and not whole.truncated)
    ):
        return whole

    position = {item.scope: index for index, item in enumerate(changes)}
    chains = (
        _render_change_chain(user_global, max_bytes),
        _render_change_chain(project, max_bytes),
    )
    omitted = tuple(sorted(
        (item for chain in chains for item in chain.omitted),
        key=lambda item: position.get(item.scope, len(changes)),
    ))
    sections = tuple(sorted(
        (section for chain in chains for section in chain.sections),
        key=lambda section: position.get(section[0].scope, len(changes)),
    ))
    represented = tuple(sorted(
        (item for chain in chains for item in chain.represented),
        key=lambda item: position.get(item.scope, len(changes)),
    ))
    truncated = tuple(sorted(
        (item for chain in chains for item in chain.truncated),
        key=lambda item: position.get(item.change.scope, len(changes)),
    ))
    text = _build_change_text(sections, max_bytes, omitted, truncated)
    if _byte_len(text) > 2 * max_bytes:
        return whole
    return _ChangeRendered(
        text,
        omitted=omitted,
        truncated=truncated,
        represented=represented,
        sections=sections,
    )


def _change_source_changes(changes: Sequence[InstructionChange]) -> list[dict]:
    return [
        {
            "action": item.action,
            "scope": item.scope,
            "path": item.path,
            "digest": item.digest,
        }
        for item in changes
    ]


def _render_change_chunk(
    chunk: Sequence[_PackItem],
    first: bool,
    rendered: _ChangeRendered,
    max_bytes: int,
) -> str:
    sections = [
        (
            item.key,
            None if item.key.action == "remove" else item.content,
        )
        for item in chunk
    ]
    if first:
        return _build_change_text(
            sections, max_bytes, rendered.omitted, rendered.truncated,
        )
    return _build_change_text(sections, max_bytes)


def render_change_messages(
    changes: Sequence[InstructionChange],
    *,
    max_bytes: int,
    baseline_identity: str,
) -> list[dict]:
    """Render one change batch into one or more source-tagged messages."""
    changes = tuple(changes)
    if not changes or max_bytes <= 0:
        return []
    rendered = _render_change_chains(changes, max_bytes)
    if not rendered.represented or not rendered.text:
        return []
    limit = INLINE_LIMIT - INSTRUCTION_MESSAGE_HEADROOM

    current = list(rendered.represented)
    while current:
        represented_set = set(current)
        sections = [
            (change, content)
            for change, content in rendered.sections
            if change in represented_set
        ]
        source_changes = _change_source_changes(current)
        text = _build_change_text(
            sections, max_bytes, rendered.omitted, rendered.truncated,
        ) if len(current) == len(rendered.represented) else rendered.text
        full = _assemble_instruction_message(
            text, source_changes,
            identity=baseline_identity, baseline=False,
        )
        if _json_message_size(full) <= limit:
            return [full]
        items = [
            _PackItem(
                key=change,
                content=(
                    None if change.action == "remove" else content
                ),
                splittable=change.action != "remove",
            )
            for change, content in sections
        ]
        try:
            return _pack_sections(
                items,
                render_chunk=lambda chunk, first: _render_change_chunk(
                    chunk, first, rendered, max_bytes,
                ),
                changes=source_changes,
                identity=baseline_identity,
                baseline=False,
                limit=limit,
            )
        except _Unrepresentable as exc:
            dropped = exc.item.key
            current = [item for item in current if item != dropped]
            if not current:
                return []
    return []


def as_replacement_baseline(content: str) -> str:
    """Swap a baseline frame's standard intro for the replacement intro."""
    opening = SYSTEM_REMINDER_OPEN + "\n"
    closing = "\n" + SYSTEM_REMINDER_CLOSE
    if not content.startswith(opening) or not content.endswith(closing):
        return content
    body = content[len(opening):-len(closing)]

    def swap_at(body_text: str) -> Optional[str]:
        if body_text == AGENT_INSTRUCTIONS_INTRO:
            return REPLACEMENT_AGENT_INSTRUCTIONS_INTRO
        if body_text.startswith(AGENT_INSTRUCTIONS_INTRO + "\n\n"):
            return (
                REPLACEMENT_AGENT_INSTRUCTIONS_INTRO
                + body_text[len(AGENT_INSTRUCTIONS_INTRO):]
            )
        return None

    swapped = swap_at(body)
    if swapped is None and body.startswith("Workspace instruction budget "):
        first, sep, rest = body.partition("\n\n")
        if sep:
            tail = swap_at(rest)
            if tail is not None:
                swapped = first + sep + tail
    if swapped is None:
        return content
    return opening + swapped + closing


__all__ = [
    "as_replacement_baseline",
    "render_baseline_message",
    "render_baseline_messages",
    "render_change_messages",
    "render_empty_baseline_message",
]
