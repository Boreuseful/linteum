"""Wire protocol v1: commands, frames, validation and version negotiation (§5).

Front-ends never see internal :class:`~linteum_agent.bus.event.Event` objects.
They exchange two JSON envelope kinds over any transport:

``cmd``
    client → gateway.  The name is a *whitelisted* command; the gateway is the
    only component allowed to turn it into a bus event.

``result`` / ``frame``
    gateway → client.  ``result`` acknowledges a command (durable/queued), while
    ``frame`` carries projected session facts or ephemeral streaming deltas.

The module is deliberately transport- and runtime-free: ``transports/*`` import
only this module, and the client SDK does not import ``runtime``.  It does not
touch the bus; the only import from it is the dependency-free ``error_info``
helper used by :mod:`linteum_agent.gateway.errors`.
"""

from __future__ import annotations

import fnmatch
import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional

from .errors import (
    E_BAD_FRAME,
    E_PAYLOAD_TOO_LARGE,
    E_PROTOCOL,
    E_UNKNOWN_COMMAND,
    GatewayError,
    LOCATION_PROTOCOL,
)

#: Major protocol version.  ``hello`` negotiates it; there is no minor version.
PROTOCOL_VERSION = 1

#: Upper bound for one ``session.context`` message page.
MAX_CONTEXT_PAGE = 500

#: Feature flags advertised by ``hello``.
FEATURES: tuple = (
    "view",
    "events",
    "replay",
    "approval",
    "artifacts",
    "history",
    "subagents",
    "context",
    # Explicit context compaction on an idle session (compaction spec §14.2),
    # including reduction frames, summary artifacts/history and the context
    # policy block: there is only one compaction implementation.
    "context.compact",
    # Phase 3: undo the latest compaction record (reductions stay applied).
    "context.compact.manage",
    "modes",
    "plugins",
    # v0.3: the gateway understands plugin.enable/disable.  Whether it accepts
    # them is reported separately by plugin.list.manage (§11.5.4).
    "plugins.manage",
    # v0.4: runtime lifecycle commands (set_allowed/load/unload/reload, §5.6).
    "plugins.runtime",
    # v0.5: configuration read/write through the gateway (web-config §6).
    "config",
    # v0.6: named LLM profiles and the fallback chain (web-llm-profiles §5.7).
    "config.profiles",
    # Phase 3: full schema-driven settings page (include_fields, list writes,
    # raw_value, schema i18n).
    "config.settings",
    # Phase 4: the gateway pushes an ephemeral ``config.changed`` control frame
    # after an in-process configuration write (web-config-phase4 §6.1).
    "config.push",
    # Explicit session-level provider/model switching from the chat view
    # (fix_config_llm §3.7).
    "session.profile",
    # Phase 2: user-uploaded image attachments for prompt messages.
    "attachments.user",
)

#: Commands a client may send (§5.2).  Anything else is ``E_UNKNOWN_COMMAND``.
KNOWN_COMMANDS: frozenset = frozenset(
    {
        "hello",
        "session.create",
        "session.list",
        "session.children",
        "session.get",
        "session.delete",
        "session.subscribe",
        "session.unsubscribe",
        "user.message",
        "attachment.admit",
        "attachment.upload",
        "user.interrupt",
        "approval.decide",
        "agent.resume",
        "history.read",
        "artifact.read",
        "session.context",
        "session.compact",
        "session.compactions",
        "session.compaction.delete_last",
        "session.tasks",
        "session.task.stop",
        "mode.list",
        "session.mode.set",
        "session.profile.set",
        "plugin.list",
        "plugin.enable",
        "plugin.disable",
        "plugin.set_allowed",
        "plugin.load",
        "plugin.unload",
        "plugin.reload",
        "config.get",
        "config.set",
        "config.unset",
        "config.profile.set",
        "config.profile.delete",
        "config.profile.duplicate",
        "config.fallback.set",
        "config.fallback.delete",
        "config.fallback.move",
        "ping",
    }
)

#: Fields the host owns; a client may never supply them (§5.2 / §6.8).
RESERVED_ARGS: frozenset = frozenset({"origin", "seq", "cause_id"})

#: Control frames bypass the subscription filter (they are protocol plumbing,
#: not projected facts).
CONTROL_FRAMES: frozenset = frozenset(
    {"hello.ok", "snapshot", "gap", "flow", "error", "pong", "bye", "history.page", "artifact.chunk",
     "config.changed"}
)

_SESSION_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_TRACE_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_PROFILE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_MODE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
#: Mirrors ``runtime.plugins.model.PLUGIN_ID_PATTERN``; protocol must stay
#: runtime-free, so the pattern is duplicated here rather than imported.
_PLUGIN_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_CONFIG_KEY = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*$")
_ART_REF = re.compile(r"^art:[0-9a-f]{64}$")
_UPLOAD_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_IMAGE_KEYS = frozenset({
    "type", "ref", "mime", "bytes", "width", "height", "name",
    "original_dimensions", "offloaded",
})
_IMAGE_MIMES = frozenset({
    "image/png", "image/jpeg", "image/webp", "image/gif",
})

#: Upper bounds for one config command (web-config §6.6).
CONFIG_MAX_CHANGES = 128
CONFIG_MAX_SECTIONS = 32
#: Upper bound for one profile/fallback ``values`` object (web-llm-profiles §5.7).
CONFIG_MAX_VALUES = 32


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

def _bad(message: str, **context: Any) -> GatewayError:
    return GatewayError(
        E_BAD_FRAME, message, context=context, location=LOCATION_PROTOCOL
    )


def validate_session_id(session_id: Any) -> str:
    if not isinstance(session_id, str) or not _SESSION_ID.match(session_id):
        raise _bad("invalid session_id", session_id=session_id)
    if session_id == "host" or session_id.startswith("host:"):
        # Reserved for the per-process plugin lifecycle partition (§9.2).
        raise _bad("session_id is reserved for plugin lifecycle events",
                   session_id=session_id)
    return session_id


def validate_trace_id(trace_id: Any) -> Optional[str]:
    if trace_id is None:
        return None
    if not isinstance(trace_id, str) or not _TRACE_ID.match(trace_id):
        raise _bad("invalid trace_id", trace_id=trace_id)
    return trace_id


def _string(args: Mapping, key: str, *, required: bool = False,
            allow_empty: bool = False) -> Optional[str]:
    value = args.get(key)
    if value is None:
        if required:
            raise _bad(f"missing argument: {key}")
        return None
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise _bad(f"argument {key!r} must be a non-empty string")
    return value


def _integer(args: Mapping, key: str, *, minimum: Optional[int] = None,
             maximum: Optional[int] = None) -> Optional[int]:
    value = args.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _bad(f"argument {key!r} must be an integer")
    if minimum is not None and value < minimum:
        raise _bad(f"argument {key!r} must be >= {minimum}")
    if maximum is not None and value > maximum:
        raise _bad(f"argument {key!r} must be <= {maximum}")
    return value


def _json_mapping(args: Mapping, key: str) -> Optional[dict]:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise _bad(f"argument {key!r} must be an object")
    try:
        json.dumps(dict(value), ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise _bad(f"argument {key!r} must be JSON-serialisable") from exc
    return dict(value)


def _string_list(args: Mapping, key: str) -> tuple:
    value = args.get(key)
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
        raise _bad(f"argument {key!r} must be a list of strings")
    return tuple(value)


def _required_integer(args: Mapping, key: str, *,
                      minimum: Optional[int] = None) -> int:
    value = _integer(args, key, minimum=minimum)
    if value is None:
        raise _bad(f"missing argument: {key}")
    return value


def _expected_revision(args: Mapping) -> str:
    """A write revision; ``""`` is the create sentinel (§5.7)."""
    value = args.get("expected_revision")
    if not isinstance(value, str):
        raise _bad("expected_revision must be a string")
    return value


def _profile_name(args: Mapping, key: str = "name") -> str:
    """Shape-check one profile name (§5.7).

    ``_PROFILE`` is shared with ``session.create.profile``.  Names are map keys
    made of dotted segments, so an empty segment (e.g. ``"default."``) is
    malformed even though the character class alone would accept it.
    """
    value = args.get(key)
    if value is None:
        raise _bad(f"missing argument: {key}")
    if (not isinstance(value, str) or not _PROFILE.match(value)
            or "" in value.split(".")):
        raise _bad("invalid profile name", **{key: value})
    return value


def _config_values(args: Mapping) -> dict:
    """A non-empty object of at most ``CONFIG_MAX_VALUES`` JSON values (§5.7)."""
    values = args.get("values")
    if not isinstance(values, Mapping) or not values:
        raise _bad("values must be a non-empty object")
    if len(values) > CONFIG_MAX_VALUES:
        raise _bad(f"values accepts at most {CONFIG_MAX_VALUES} keys")
    for name, value in values.items():
        if not isinstance(name, str):
            raise _bad("values keys must be strings")
        try:
            json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise _bad("values must be JSON-serialisable") from exc
    return dict(values)


def command_session_id(cmd: "Command") -> Optional[str]:
    """``session_id`` from the envelope or ``args`` (both spellings are legal)."""
    value = cmd.session_id or cmd.args.get("session_id")
    return validate_session_id(value) if value is not None else None


def _validate_user_message_args(args: Mapping) -> None:
    """Shape-check ``user.message`` text/content blocks (runtime-free)."""
    if "content" not in args:
        _string(args, "text", required=True)
        return
    content = args.get("content")
    if not isinstance(content, (list, tuple)) or not content:
        raise _bad("user.message.content must be a non-empty list")
    text_parts: list[str] = []
    for index, part in enumerate(content):
        if not isinstance(part, Mapping):
            raise _bad(f"user.message.content[{index}] must be an object")
        kind = part.get("type")
        if kind == "text":
            extra = set(part) - {"type", "text"}
            if extra:
                raise _bad(
                    f"user.message.content[{index}] has unexpected fields",
                    fields=sorted(extra),
                )
            text = part.get("text")
            if not isinstance(text, str):
                raise _bad(f"user.message.content[{index}].text must be a string")
            text_parts.append(text)
        elif kind == "image":
            extra = set(part) - _IMAGE_KEYS
            if extra:
                raise _bad(
                    f"user.message.content[{index}] has unexpected fields",
                    fields=sorted(extra),
                )
            ref = part.get("ref")
            if not isinstance(ref, str) or not _ART_REF.match(ref):
                raise _bad(f"user.message.content[{index}].ref is invalid")
            mime = part.get("mime")
            if not isinstance(mime, str) or mime not in _IMAGE_MIMES:
                raise _bad(f"user.message.content[{index}].mime is invalid")
            for key in ("bytes", "width", "height"):
                value = part.get(key)
                if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                    raise _bad(
                        f"user.message.content[{index}].{key} must be a positive integer"
                    )
            if "name" in part:
                name = part["name"]
                if (
                    not isinstance(name, str) or not name or len(name) > 255
                    or "/" in name or "\\" in name
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
                ):
                    raise _bad(f"user.message.content[{index}].name is invalid")
            if "original_dimensions" in part:
                original = part["original_dimensions"]
                if (
                    not isinstance(original, (list, tuple)) or len(original) != 2
                    or any(
                        isinstance(v, bool) or not isinstance(v, int) or v <= 0
                        for v in original
                    )
                ):
                    raise _bad(
                        f"user.message.content[{index}].original_dimensions is invalid"
                    )
            if "offloaded" in part and not isinstance(part["offloaded"], bool):
                raise _bad(f"user.message.content[{index}].offloaded must be boolean")
        else:
            raise _bad(
                f"user.message.content[{index}].type must be text or image"
            )
    if "text" in args:
        text = args.get("text")
        if not isinstance(text, str):
            raise _bad("user.message.text must be a string")
        if text != "".join(text_parts):
            raise _bad("user.message.text does not match content text blocks")


def validate_command(cmd: "Command") -> None:
    """Whitelist + per-command structural validation (§5.2 / §6.8)."""
    if cmd.name not in KNOWN_COMMANDS:
        raise GatewayError(
            E_UNKNOWN_COMMAND, f"unknown command: {cmd.name!r}",
            location=LOCATION_PROTOCOL,
        )
    reserved = RESERVED_ARGS.intersection(cmd.args)
    if reserved:
        raise GatewayError(
            E_PROTOCOL,
            f"reserved field(s) are host-owned: {', '.join(sorted(reserved))}",
            location=LOCATION_PROTOCOL,
        )
    args = cmd.args

    if cmd.name == "hello":
        protocol = args.get("protocol", PROTOCOL_VERSION)
        if isinstance(protocol, list):
            if not all(isinstance(v, int) and not isinstance(v, bool) for v in protocol):
                raise _bad("hello.protocol must be an integer or a list of integers")
        elif isinstance(protocol, bool) or not isinstance(protocol, int):
            raise _bad("hello.protocol must be an integer or a list of integers")
        client = args.get("client")
        if client is not None and not isinstance(client, Mapping):
            raise _bad("hello.client must be an object")
        _string_list(args, "features")
        return

    if cmd.name == "session.create":
        workspace = _string(args, "workspace", required=True)
        if workspace is None:  # pragma: no cover - required already raised
            raise _bad("missing argument: workspace")
        session_id = args.get("session_id")
        if session_id is not None:
            validate_session_id(session_id)
        profile = args.get("profile")
        if profile is not None and (not isinstance(profile, str) or not _PROFILE.match(profile)):
            raise _bad("invalid profile name")
        _string(args, "title")
        _json_mapping(args, "metadata")
        return

    if cmd.name == "session.list":
        _integer(args, "limit", minimum=1)
        _integer(args, "offset", minimum=0)
        _string(args, "workspace")
        include = args.get("include_subagents")
        if include is not None and not isinstance(include, bool):
            raise _bad("session.list.include_subagents must be a boolean")
        return

    if cmd.name == "session.children":
        if command_session_id(cmd) is None:
            raise _bad("session.children requires session_id")
        _integer(args, "limit", minimum=1)
        _integer(args, "offset", minimum=0)
        return

    if cmd.name in ("session.get", "session.delete", "session.subscribe",
                    "session.unsubscribe"):
        if command_session_id(cmd) is None:
            raise _bad(f"{cmd.name} requires session_id")
        if cmd.name == "session.subscribe":
            _integer(args, "after_seq", minimum=0)
            mode = args.get("mode", "view")
            if mode not in ("view", "events"):
                raise _bad("subscribe mode must be 'view' or 'events'")
            _string_list(args, "frames")
        return

    if cmd.name == "user.message":
        if command_session_id(cmd) is None:
            raise _bad("user.message requires session_id")
        _validate_user_message_args(args)
        _string(args, "client_message_id", required=True)
        _json_mapping(args, "metadata")
        return

    if cmd.name == "attachment.admit":
        if command_session_id(cmd) is None:
            raise _bad("attachment.admit requires session_id")
        _string(args, "data", required=True)
        _string(args, "name")
        return

    if cmd.name == "attachment.upload":
        if command_session_id(cmd) is None:
            raise _bad("attachment.upload requires session_id")
        upload_id = args.get("upload_id")
        if not isinstance(upload_id, str) or not _UPLOAD_ID.match(upload_id):
            raise _bad("attachment.upload.upload_id is invalid")
        _string(args, "data", required=True)
        eof = args.get("eof")
        if not isinstance(eof, bool):
            raise _bad("attachment.upload.eof must be a boolean")
        _string(args, "name")
        return

    if cmd.name == "user.interrupt":
        if command_session_id(cmd) is None:
            raise _bad("user.interrupt requires session_id")
        _string(args, "reason")
        return

    if cmd.name == "approval.decide":
        if command_session_id(cmd) is None:
            raise _bad("approval.decide requires session_id")
        _string(args, "call_id", required=True)
        decision = args.get("decision")
        if decision not in ("grant", "deny", "granted", "denied"):
            raise _bad("approval.decide.decision must be grant or deny")
        _string(args, "reason")
        return

    if cmd.name == "agent.resume":
        if command_session_id(cmd) is None:
            raise _bad("agent.resume requires session_id")
        return

    if cmd.name == "history.read":
        if command_session_id(cmd) is None:
            raise _bad("history.read requires session_id")
        _integer(args, "after_seq", minimum=0)
        _integer(args, "limit", minimum=1)
        mode = args.get("mode", "view")
        if mode not in ("view", "events"):
            raise _bad("history mode must be 'view' or 'events'")
        return

    if cmd.name == "session.context":
        if command_session_id(cmd) is None:
            raise _bad("session.context requires session_id")
        include_messages = args.get("include_messages")
        if include_messages is not None and not isinstance(include_messages, bool):
            raise _bad("session.context.include_messages must be a boolean")
        _integer(args, "offset", minimum=0)
        _integer(args, "limit", minimum=1, maximum=MAX_CONTEXT_PAGE)
        return

    if cmd.name == "session.compact":
        if command_session_id(cmd) is None:
            raise _bad("session.compact requires session_id")
        extra = set(args) - {"session_id", "reason"}
        if extra:
            raise _bad(
                "session.compact takes only 'reason'",
                unexpected=sorted(extra),
            )
        reason = args.get("reason")
        if reason is not None and (
            not isinstance(reason, str) or len(reason) > 200
        ):
            raise _bad(
                "session.compact.reason must be a string of at most 200 characters"
            )
        return

    if cmd.name == "session.compactions":
        if command_session_id(cmd) is None:
            raise _bad("session.compactions requires session_id")
        extra = set(args) - {
            "session_id", "limit", "offset",
            "include_summary", "include_inflight", "request_id",
        }
        if extra:
            raise _bad(
                "session.compactions received unexpected arguments",
                unexpected=sorted(extra),
            )
        _integer(args, "limit", minimum=1, maximum=100)
        _integer(args, "offset", minimum=0)
        for key in ("include_summary", "include_inflight"):
            value = args.get(key)
            if value is not None and not isinstance(value, bool):
                raise _bad(f"session.compactions.{key} must be a boolean")
        request_id = _string(args, "request_id")
        if request_id is not None and len(request_id) > 128:
            raise _bad("session.compactions.request_id is too long")
        return

    if cmd.name == "session.compaction.delete_last":
        if command_session_id(cmd) is None:
            raise _bad("session.compaction.delete_last requires session_id")
        extra = set(args) - {"session_id", "request_id"}
        if extra:
            raise _bad(
                "session.compaction.delete_last takes only 'request_id'",
                unexpected=sorted(extra),
            )
        request_id = _string(args, "request_id")
        if request_id is not None and len(request_id) > 200:
            raise _bad(
                "session.compaction.delete_last.request_id is too long"
            )
        return

    if cmd.name == "session.tasks":
        if command_session_id(cmd) is None:
            raise _bad("session.tasks requires session_id")
        return

    if cmd.name == "session.task.stop":
        if command_session_id(cmd) is None:
            raise _bad("session.task.stop requires session_id")
        _string(args, "task_id", required=True)
        _string(args, "reason")
        return

    if cmd.name == "mode.list":
        return

    if cmd.name == "plugin.list":
        # Management stays host-side; the gateway exposes a read-only listing
        # with no session and no extra arguments (D12 / §11.2).
        if cmd.session_id is not None or cmd.args:
            raise _bad("plugin.list takes no session_id or arguments")
        return

    if cmd.name in ("plugin.enable", "plugin.disable"):
        # §11.5.4: exactly {"id": str}; no session and no other arguments.
        if cmd.session_id is not None:
            raise _bad(f"{cmd.name} takes no session_id")
        extra = set(cmd.args) - {"id"}
        if extra:
            raise _bad(f"{cmd.name} takes only 'id'")
        plugin_id = _string(args, "id", required=True)
        if plugin_id is None or not _PLUGIN_ID.match(plugin_id):
            raise _bad("invalid plugin id", id=plugin_id)
        return

    if cmd.name in (
        "plugin.set_allowed", "plugin.load", "plugin.unload", "plugin.reload",
    ):
        # §5.6: runtime lifecycle commands take no session and an exact
        # argument set; the gateway adds the manage/config/local gates.
        if cmd.session_id is not None or "session_id" in cmd.args:
            raise _bad(f"{cmd.name} takes no session_id")
        if cmd.name == "plugin.set_allowed":
            extra = set(cmd.args) - {"ids", "mode"}
            if extra:
                raise _bad(f"{cmd.name} takes only 'ids' and 'mode'")
            ids = args.get("ids")
            if (
                not isinstance(ids, (list, tuple))
                or not all(
                    isinstance(item, str) and _PLUGIN_ID.match(item)
                    for item in ids
                )
            ):
                raise _bad(
                    f"{cmd.name}.ids must be a list of valid plugin ids"
                )
            mode = args.get("mode", "deferred")
            if mode not in ("deferred", "apply"):
                raise _bad(f"{cmd.name}.mode must be 'deferred' or 'apply'")
            return
        if cmd.name in ("plugin.load", "plugin.reload"):
            extra = set(cmd.args) - {"id"}
            if extra:
                raise _bad(f"{cmd.name} takes only 'id'")
            plugin_id = _string(args, "id", required=True)
            if plugin_id is None or not _PLUGIN_ID.match(plugin_id):
                raise _bad("invalid plugin id", id=plugin_id)
            return
        # plugin.unload
        extra = set(cmd.args) - {"id", "grace_ms"}
        if extra:
            raise _bad("plugin.unload takes only 'id' and 'grace_ms'")
        plugin_id = _string(args, "id", required=True)
        if plugin_id is None or not _PLUGIN_ID.match(plugin_id):
            raise _bad("invalid plugin id", id=plugin_id)
        _integer(args, "grace_ms", minimum=0)
        return

    if cmd.name == "config.get":
        # Gateway-wide: no session, and an exact argument set (§6.3).
        if cmd.session_id is not None or "session_id" in args:
            raise _bad("config.get takes no session_id")
        extra = set(args) - {"sections", "include_schema", "include_fields"}
        if extra:
            raise _bad(
                "config.get takes only 'sections', 'include_schema' and "
                "'include_fields'"
            )
        sections = args.get("sections")
        if sections is not None:
            if (not isinstance(sections, (list, tuple))
                    or len(sections) > CONFIG_MAX_SECTIONS):
                raise _bad(
                    "config.get.sections must be a list of at most "
                    f"{CONFIG_MAX_SECTIONS} strings"
                )
            for section in sections:
                if not isinstance(section, str) or not _CONFIG_KEY.match(section):
                    raise _bad("invalid config section", section=section)
        include = args.get("include_schema")
        if include is not None and not isinstance(include, bool):
            raise _bad("config.get.include_schema must be a boolean")
        include_fields = args.get("include_fields")
        if include_fields is not None and not isinstance(include_fields, bool):
            raise _bad("config.get.include_fields must be a boolean")
        return

    if cmd.name == "config.set":
        if cmd.session_id is not None or "session_id" in args:
            raise _bad("config.set takes no session_id")
        extra = set(args) - {"changes", "expected_revision", "persist"}
        if extra:
            raise _bad("config.set takes only 'changes', 'expected_revision', 'persist'")
        changes = args.get("changes")
        if not isinstance(changes, Mapping) or not changes:
            raise _bad("config.set.changes must be a non-empty object")
        if len(changes) > CONFIG_MAX_CHANGES:
            raise _bad(
                f"config.set.changes accepts at most {CONFIG_MAX_CHANGES} keys"
            )
        for key, value in changes.items():
            if not isinstance(key, str) or not _CONFIG_KEY.match(key):
                raise _bad("invalid config key", key=key)
            try:
                json.dumps(value, ensure_ascii=False)
            except (TypeError, ValueError) as exc:
                raise _bad(
                    "config value must be JSON-serialisable", key=key,
                ) from exc
        persist = args.get("persist", True)
        if not isinstance(persist, bool):
            raise _bad("config.set.persist must be a boolean")
        revision = args.get("expected_revision")
        if persist and revision is None:
            raise _bad(
                "config.set.expected_revision is required when persist is true"
            )
        if revision is not None and not isinstance(revision, str):
            raise _bad("config.set.expected_revision must be a string")
        return

    if cmd.name == "config.unset":
        if cmd.session_id is not None or "session_id" in args:
            raise _bad("config.unset takes no session_id")
        extra = set(args) - {"keys", "expected_revision"}
        if extra:
            raise _bad("config.unset takes only 'keys' and 'expected_revision'")
        keys = args.get("keys")
        if (not isinstance(keys, (list, tuple)) or not keys
                or len(keys) > CONFIG_MAX_CHANGES):
            raise _bad(
                "config.unset.keys must be a non-empty list of at most "
                f"{CONFIG_MAX_CHANGES} strings"
            )
        for key in keys:
            if not isinstance(key, str) or not _CONFIG_KEY.match(key):
                raise _bad("invalid config key", key=key)
        revision = args.get("expected_revision")
        if revision is None or not isinstance(revision, str):
            raise _bad("config.unset.expected_revision must be a string")
        return

    if cmd.name.startswith("config.profile."):
        # §5.7: gateway-wide writes; no session and an exact argument set.
        if cmd.session_id is not None or "session_id" in args:
            raise _bad(f"{cmd.name} takes no session_id")
        if cmd.name == "config.profile.set":
            extra = set(args) - {"name", "values", "expected_revision"}
            if extra:
                raise _bad(
                    "config.profile.set takes only 'name', 'values', "
                    "'expected_revision'"
                )
            _profile_name(args)
            _config_values(args)
            _expected_revision(args)
            return
        if cmd.name == "config.profile.delete":
            extra = set(args) - {"name", "expected_revision", "confirm_in_use"}
            if extra:
                raise _bad(
                    "config.profile.delete takes only 'name', "
                    "'expected_revision', 'confirm_in_use'"
                )
            _profile_name(args)
            _expected_revision(args)
            confirm = args.get("confirm_in_use")
            if confirm is not None and not isinstance(confirm, bool):
                raise _bad(
                    "config.profile.delete.confirm_in_use must be a boolean"
                )
            return
        # config.profile.duplicate
        extra = set(args) - {"from", "name", "expected_revision"}
        if extra:
            raise _bad(
                "config.profile.duplicate takes only 'from', 'name', "
                "'expected_revision'"
            )
        _profile_name(args, "from")
        _profile_name(args, "name")
        _expected_revision(args)
        return

    if cmd.name.startswith("config.fallback."):
        # §5.7: gateway-wide writes; no session and an exact argument set.
        if cmd.session_id is not None or "session_id" in args:
            raise _bad(f"{cmd.name} takes no session_id")
        if cmd.name == "config.fallback.set":
            extra = set(args) - {"index", "values", "expected_revision"}
            if extra:
                raise _bad(
                    "config.fallback.set takes only 'index', 'values', "
                    "'expected_revision'"
                )
            _integer(args, "index", minimum=0)
            _config_values(args)
            _expected_revision(args)
            return
        if cmd.name == "config.fallback.delete":
            extra = set(args) - {"index", "expected_revision"}
            if extra:
                raise _bad(
                    "config.fallback.delete takes only 'index', "
                    "'expected_revision'"
                )
            _required_integer(args, "index", minimum=0)
            _expected_revision(args)
            return
        # config.fallback.move
        extra = set(args) - {"from", "to", "expected_revision"}
        if extra:
            raise _bad(
                "config.fallback.move takes only 'from', 'to', "
                "'expected_revision'"
            )
        _required_integer(args, "from", minimum=0)
        _required_integer(args, "to", minimum=0)
        _expected_revision(args)
        return

    if cmd.name == "session.mode.set":
        if command_session_id(cmd) is None:
            raise _bad("session.mode.set requires session_id")
        mode = _string(args, "mode", required=True)
        if mode is None or not _MODE.match(mode):
            raise _bad("invalid mode name", mode=mode)
        return

    if cmd.name == "session.profile.set":
        if command_session_id(cmd) is None:
            raise _bad("session.profile.set requires session_id")
        profile = _string(args, "profile", required=True)
        if profile is None or not _PROFILE.match(profile):
            raise _bad("invalid profile name", profile=profile)
        return

    if cmd.name == "artifact.read":
        if command_session_id(cmd) is None:
            raise _bad("artifact.read requires session_id")
        ref = _string(args, "ref", required=True)
        if ref is not None and not ref.startswith("art:"):
            raise _bad("artifact.read.ref must start with 'art:'")
        _integer(args, "offset", minimum=0)
        _integer(args, "limit", minimum=1)
        return

    if cmd.name == "ping":
        return


# ---------------------------------------------------------------------------
# Envelopes
# ---------------------------------------------------------------------------

def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


@dataclass(frozen=True, slots=True)
class Command:
    """A whitelisted client → gateway command (§5.1)."""

    id: str
    name: str
    args: dict = field(default_factory=dict)
    session_id: Optional[str] = None
    trace_id: Optional[str] = None
    v: int = PROTOCOL_VERSION
    kind: str = "cmd"

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Command":
        if not isinstance(data, Mapping):
            raise _bad("envelope must be an object")
        if data.get("kind") != "cmd":
            raise _bad("envelope kind must be 'cmd'")
        version = data.get("v", PROTOCOL_VERSION)
        if isinstance(version, bool) or not isinstance(version, int):
            raise _bad("envelope v must be an integer")
        cmd_id = data.get("id")
        if not isinstance(cmd_id, str) or not cmd_id or len(cmd_id) > 128:
            raise _bad("envelope id must be a non-empty string (<= 128 chars)")
        name = data.get("name")
        if not isinstance(name, str) or not name:
            raise _bad("envelope name must be a non-empty string")
        args = data.get("args") or {}
        if not isinstance(args, Mapping):
            raise _bad("envelope args must be an object")
        session_id = data.get("session_id")
        if session_id is not None:
            validate_session_id(session_id)
        trace_id = validate_trace_id(data.get("trace_id"))
        return cls(
            id=cmd_id,
            name=name,
            args=dict(args),
            session_id=session_id,
            trace_id=trace_id,
            v=version,
        )

    def to_dict(self) -> dict:
        data = {
            "v": self.v,
            "kind": "cmd",
            "id": self.id,
            "name": self.name,
            "args": self.args,
        }
        if self.session_id is not None:
            data["session_id"] = self.session_id
        if self.trace_id is not None:
            data["trace_id"] = self.trace_id
        return data


@dataclass(frozen=True, slots=True)
class Frame:
    """A gateway → client fact/stream/control frame (§5.1 / §5.3)."""

    id: str
    frame: str
    payload: dict = field(default_factory=dict)
    session_id: Optional[str] = None
    seq: Optional[int] = None
    ephemeral: bool = False
    replay: bool = False
    ordinal: int = 0
    v: int = PROTOCOL_VERSION
    kind: str = "frame"

    @classmethod
    def create(
        cls,
        frame: str,
        payload: Optional[dict] = None,
        *,
        session_id: Optional[str] = None,
        seq: Optional[int] = None,
        ephemeral: bool = False,
        replay: bool = False,
        ordinal: int = 0,
    ) -> "Frame":
        return cls(
            id=_new_id("f"),
            frame=frame,
            payload=dict(payload or {}),
            session_id=session_id,
            seq=seq,
            ephemeral=ephemeral,
            replay=replay,
            ordinal=ordinal,
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Frame":
        if not isinstance(data, Mapping) or data.get("kind") != "frame":
            raise _bad("envelope kind must be 'frame'")
        frame = data.get("frame")
        if not isinstance(frame, str) or not frame:
            raise _bad("frame name must be a non-empty string")
        payload = data.get("payload") or {}
        if not isinstance(payload, Mapping):
            raise _bad("frame payload must be an object")
        return cls(
            id=str(data.get("id") or _new_id("f")),
            frame=frame,
            payload=dict(payload),
            session_id=data.get("session_id"),
            seq=data.get("seq"),
            ephemeral=bool(data.get("ephemeral", False)),
            replay=bool(data.get("replay", False)),
            ordinal=int(data.get("ordinal", 0) or 0),
            v=int(data.get("v", PROTOCOL_VERSION) or PROTOCOL_VERSION),
        )

    def to_dict(self) -> dict:
        data = {
            "v": self.v,
            "kind": "frame",
            "id": self.id,
            "frame": self.frame,
            "payload": self.payload,
            "ephemeral": self.ephemeral,
            "replay": self.replay,
            "ordinal": self.ordinal,
        }
        if self.session_id is not None:
            data["session_id"] = self.session_id
        if self.seq is not None:
            data["seq"] = self.seq
        return data


@dataclass(frozen=True, slots=True)
class CommandResult:
    """The acknowledgement of one command (§5.1)."""

    reply_to: str
    ok: bool = True
    result: dict = field(default_factory=dict)
    error: Optional[dict] = None
    id: str = field(default_factory=lambda: _new_id("r"))
    v: int = PROTOCOL_VERSION
    kind: str = "result"
    name: Optional[str] = None

    @classmethod
    def success(cls, reply_to: str, result: Optional[dict] = None,
                *, name: Optional[str] = None) -> "CommandResult":
        return cls(reply_to=reply_to, ok=True, result=dict(result or {}),
                   name=name)

    @classmethod
    def failure(cls, reply_to: str, error: GatewayError | Mapping[str, Any],
                *, name: Optional[str] = None) -> "CommandResult":
        payload = error.to_dict() if isinstance(error, GatewayError) else dict(error)
        return cls(reply_to=reply_to, ok=False, result={}, error=payload,
                   name=name)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "CommandResult":
        if not isinstance(data, Mapping) or data.get("kind") != "result":
            raise _bad("envelope kind must be 'result'")
        name = data.get("name")
        return cls(
            reply_to=str(data.get("reply_to", "")),
            ok=bool(data.get("ok", False)),
            result=dict(data.get("result") or {}),
            error=dict(data["error"]) if isinstance(data.get("error"), Mapping) else None,
            id=str(data.get("id") or _new_id("r")),
            v=int(data.get("v", PROTOCOL_VERSION) or PROTOCOL_VERSION),
            name=name if isinstance(name, str) and name else None,
        )

    def to_dict(self) -> dict:
        data = {
            "v": self.v,
            "kind": "result",
            "id": self.id,
            "reply_to": self.reply_to,
            "ok": self.ok,
            "result": self.result,
        }
        if self.error is not None:
            data["error"] = self.error
        if self.name is not None:
            data["name"] = self.name
        return data


# ---------------------------------------------------------------------------
# Encode / decode / filters
# ---------------------------------------------------------------------------

def encode(envelope: Command | CommandResult | Frame | Mapping[str, Any]) -> str:
    data = envelope.to_dict() if hasattr(envelope, "to_dict") else dict(envelope)
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def decode(raw: str | bytes, *, max_bytes: Optional[int] = None) -> dict:
    """Parse one JSON envelope, enforcing the command-size limit (§6.8)."""
    if isinstance(raw, bytes):
        if max_bytes is not None and len(raw) > max_bytes:
            raise GatewayError(
                E_PAYLOAD_TOO_LARGE, f"envelope exceeds {max_bytes} bytes",
                location=LOCATION_PROTOCOL,
            )
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _bad("envelope is not valid UTF-8") from exc
    else:
        text = raw
        if max_bytes is not None and len(text.encode("utf-8")) > max_bytes:
            raise GatewayError(
                E_PAYLOAD_TOO_LARGE, f"envelope exceeds {max_bytes} bytes",
                location=LOCATION_PROTOCOL,
            )
    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise _bad(f"invalid JSON envelope: {exc}") from exc
    if not isinstance(data, dict):
        raise _bad("envelope must be a JSON object")
    return data


def frame_matches(name: str, patterns: Iterable[str]) -> bool:
    """True when ``name`` matches any subscription glob (empty = all)."""
    patterns = tuple(patterns)
    if not patterns:
        return True
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


def hello_payload(
    *,
    server: str = "linteum",
    limits: Optional[Mapping[str, Any]] = None,
    features: Iterable[str] = FEATURES,
    instance_id: Optional[str] = None,
) -> dict:
    return {
        "protocol": PROTOCOL_VERSION,
        "server": server,
        "features": list(features),
        "limits": dict(limits or {}),
        # Always present and non-empty (§5.6): clients compare it across
        # reconnects to detect a gateway restart.
        "instance_id": instance_id or uuid.uuid4().hex,
    }


def error_frame(error: GatewayError | Mapping[str, Any],
                *, session_id: Optional[str] = None,
                seq: Optional[int] = None) -> Frame:
    payload = error.to_dict() if isinstance(error, GatewayError) else dict(error)
    return Frame.create("error", {"error_info": payload}, session_id=session_id, seq=seq)


__all__ = [
    "CONTROL_FRAMES",
    "Command",
    "CommandResult",
    "FEATURES",
    "Frame",
    "KNOWN_COMMANDS",
    "PROTOCOL_VERSION",
    "RESERVED_ARGS",
    "command_session_id",
    "decode",
    "encode",
    "error_frame",
    "frame_matches",
    "hello_payload",
    "validate_command",
    "validate_session_id",
    "validate_trace_id",
]
