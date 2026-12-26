"""``linteum`` command line entry point (§8 / Phase 4 CLI).

The CLI is a **front-end**, not a second runtime:

* ``serve`` exposes the gateway over stdio/WebSocket;
* ``chat`` runs the embedded stack (``AgentHost + GatewayServer + inproc``) and
  drives it exclusively through :class:`~linteum_agent.gateway.client.AgentClient`;
* ``sessions`` prints the catalogue.

Even embedded mode goes through the gateway (§3.5), so the CLI exercises the
same protocol/projection/backpressure path as the TUI and a browser client.
Approval prompts use explicit ``/approve`` / ``/deny`` commands so a streaming
frame printer and a line reader never race for stdin.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import getpass
import json
import logging
import os
import shlex
import subprocess
import sys
import time
import uuid
from dataclasses import replace
from importlib.metadata import PackageNotFoundError, version as package_version
from pathlib import Path
from typing import Optional

from ..config.meta import field_specs, get_spec
from ..config.schema import ConfigError, default_config
from ..config.service import ConfigService, env_var_for
from ..config.store import ConfigStore
from ..runtime.llm.config import PROVIDER_DEFAULTS
from ..runtime.modes.catalog import load_mode_catalog
from ..runtime.modes.errors import ModeError
from ..runtime.modes.model import ModeLimits, ModePackage
from ..runtime.modes.parsing import read_mode_package
from ..runtime.modes.source import BuiltinModeSource
from ..runtime.plugins.config import resolve_plugin_config
from ..runtime.plugins.errors import PluginError
from ..runtime.plugins.manifest import read_plugin_manifest, scan_plugins
from ..runtime.plugins.model import PluginLimits
from ..runtime.skills.model import SkillLimits, SkillPackage
from ..runtime.skills.parsing import load_package
from ..gateway.client import AgentClient, ClientError, ConnectionClosed
from ..gateway.leases import FileLeaseManager
from ..gateway.protocol import Frame
from ..gateway.server import GatewayServer
from ..gateway.transports.inproc import inproc_pair
from ..gateway.transports.stdio import StdioTransport
from ..runtime.host import AgentHost

DEFAULT_WORKSPACE = "."


# ---------------------------------------------------------------------------
# argument parsing
# ---------------------------------------------------------------------------

def _version() -> str:
    try:
        return package_version("linteum")
    except PackageNotFoundError:  # source tree without an installed distribution
        return "0.2.0-alpha.1"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="linteum")
    parser.add_argument(
        "--version", action="version", version=f"linteum {_version()}"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run the gateway host")
    group = serve.add_mutually_exclusive_group()
    group.add_argument("--stdio", action="store_true",
                       help="JSONL over stdin/stdout (parent process owns the pipes)")
    group.add_argument("--ws", action="store_true",
                       help="WebSocket server (default: loopback)")
    serve.add_argument("--host", default=None, help="WebSocket bind host")
    serve.add_argument("--port", type=int, default=None, help="WebSocket bind port")
    serve.add_argument("--config", default=None, help="explicit config.yaml path")
    serve.add_argument("--no-lease", action="store_true",
                       help="disable the cross-process single-writer lease")
    serve.add_argument("--allow-remote", action="store_true",
                       help="allow binding a non-loopback WebSocket address")

    chat = sub.add_parser("chat", help="embedded one-shot / REPL chat")
    chat.add_argument("-m", "--message", default=None,
                      help="send one message and exit (one-shot mode)")
    chat.add_argument("--image", action="append", default=None,
                      help="attach a local image file (repeatable)")
    chat.add_argument("-w", "--workspace", default=DEFAULT_WORKSPACE,
                      help="session workspace (default: current directory)")
    chat.add_argument("-s", "--session-id", default=None,
                      help="resume an existing session id")
    chat.add_argument("-p", "--profile", default=None,
                      help="agent profile from agent.profiles")
    chat.add_argument("--mode", default=None,
                      help="mode name for the new session")
    chat.add_argument("--config", default=None, help="explicit config.yaml path")
    chat.add_argument("--no-lease", action="store_true",
                      help="disable the cross-process single-writer lease")
    chat.add_argument("--show-reasoning", action="store_true",
                      help="print reasoning deltas")
    chat.add_argument("--timeout", type=float, default=None,
                      help="one-shot timeout in seconds (default: none)")

    mode = sub.add_parser("mode", help="inspect mode definitions")
    mode_sub = mode.add_subparsers(dest="mode_command", required=True)
    mode_list = mode_sub.add_parser("list", help="list available builtin modes")
    mode_list.add_argument("--config", default=None, help="explicit config.yaml path")
    mode_show = mode_sub.add_parser("show", help="show one mode definition")
    mode_show.add_argument("name")
    mode_show.add_argument("--config", default=None, help="explicit config.yaml path")
    mode_validate = mode_sub.add_parser("validate", help="validate one mode file")
    mode_validate.add_argument("path")
    mode_validate.add_argument("--config", default=None,
                               help="explicit config.yaml path")

    plugin = sub.add_parser("plugin", help="inspect and validate capability plugins")
    plugin_sub = plugin.add_subparsers(dest="plugin_command", required=True)
    plugin_list = plugin_sub.add_parser(
        "list", help="list discovered plugins (never imports code)"
    )
    plugin_list.add_argument("--config", default=None, help="explicit config.yaml path")
    plugin_list.add_argument("--json", action="store_true")
    plugin_show = plugin_sub.add_parser(
        "show", help="show one plugin manifest (never imports code)"
    )
    plugin_show.add_argument("id")
    plugin_show.add_argument("--config", default=None, help="explicit config.yaml path")
    plugin_show.add_argument("--json", action="store_true")
    plugin_validate = plugin_sub.add_parser(
        "validate", help="statically validate a plugin directory"
    )
    plugin_validate.add_argument("path")
    plugin_validate.add_argument("--config", default=None,
                                 help="explicit config.yaml path")
    plugin_enable = plugin_sub.add_parser(
        "enable", help="add a discovered plugin to agent.plugins.allow"
    )
    plugin_enable.add_argument("id")
    plugin_enable.add_argument("--config", default=None,
                               help="explicit config.yaml path")
    plugin_enable.add_argument("--json", action="store_true")
    plugin_disable = plugin_sub.add_parser(
        "disable", help="remove a plugin from agent.plugins.allow"
    )
    plugin_disable.add_argument("id")
    plugin_disable.add_argument("--config", default=None,
                                help="explicit config.yaml path")
    plugin_disable.add_argument("--json", action="store_true")

    sessions = sub.add_parser("sessions", help="list sessions in the catalogue")
    sessions.add_argument("--config", default=None, help="explicit config.yaml path")
    sessions.add_argument("--workspace", default=None, help="filter by workspace")
    sessions.add_argument("--limit", type=int, default=50)

    # -- config ---------------------------------------------------------
    config = sub.add_parser("config", help="inspect and edit the semi-permanent config")
    config_sub = config.add_subparsers(dest="config_command", required=True)

    init = config_sub.add_parser("init", help="write a default config file")
    init.add_argument("--force", action="store_true",
                      help="overwrite an existing file (a backup is kept)")
    init.add_argument("--json", action="store_true")
    _add_config_path(init)

    path = config_sub.add_parser("path", help="print the config file path")
    path.add_argument("--json", action="store_true")
    _add_config_path(path)

    listing = config_sub.add_parser("list", help="list effective values")
    listing.add_argument("--json", action="store_true")
    listing.add_argument("--show-origin", action="store_true",
                         help="show default/file/env/cli for each value")
    listing.add_argument("--section", default=None,
                         help="filter by section or key prefix, e.g. agent or gateway.limits")
    _add_config_path(listing)

    getter = config_sub.add_parser("get", help="read one value")
    getter.add_argument("key")
    getter.add_argument("--json", action="store_true")
    getter.add_argument("--reveal", action="store_true",
                        help="reveal a secret (local terminal only)")
    _add_config_path(getter)

    setter = config_sub.add_parser("set", help="validate and write one value")
    setter.add_argument("key")
    setter.add_argument("value",
                        help="value; map/list fields accept JSON, e.g. '{\"a\":1}'")
    setter.add_argument("--no-persist", action="store_true",
                        help="validate/diff without writing the file")
    setter.add_argument("--expected-revision", default=None,
                        help="reject the write if the file revision changed")
    setter.add_argument("--json", action="store_true")
    _add_config_path(setter)

    unsetter = config_sub.add_parser(
        "unset", help="reset one value to its schema default"
    )
    unsetter.add_argument("key")
    unsetter.add_argument("--no-persist", action="store_true")
    unsetter.add_argument("--expected-revision", default=None)
    unsetter.add_argument("--json", action="store_true")
    _add_config_path(unsetter)

    editor = config_sub.add_parser(
        "edit", help="open $VISUAL/$EDITOR and validate the file on save"
    )
    _add_config_path(editor)

    validator = config_sub.add_parser("validate", help="validate file / effective config")
    validator.add_argument("--effective", action="store_true",
                           help="validate the merged runtime view")
    validator.add_argument("--strict", action="store_true",
                           help="treat warnings as errors")
    validator.add_argument("--json", action="store_true")
    _add_config_path(validator)

    reloader = config_sub.add_parser("reload", help="re-read the file and show the diff")
    reloader.add_argument("--json", action="store_true")
    _add_config_path(reloader)

    applier = config_sub.add_parser(
        "apply", help="classify changes into live/new_session/restart"
    )
    applier.add_argument("--json", action="store_true")
    _add_config_path(applier)

    # -- setup ----------------------------------------------------------
    setup = sub.add_parser("setup", help="interactive provider/model/api-key setup")
    setup.add_argument("--provider", default=None)
    setup.add_argument("--model", default=None)
    setup.add_argument("--api-key", default=None,
                       help="literal key or ${ENV_VAR}; prefer the env reference")
    setup.add_argument("--base-url", default=None)
    setup.add_argument("--force", action="store_true",
                       help="update an existing config without prompting")
    setup.add_argument("--json", action="store_true")
    _add_config_path(setup)

    return parser


def _add_config_path(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", default=None, help="explicit config.yaml path")


def _build_service(path: Optional[str]) -> ConfigService:
    return ConfigService(ConfigStore(path) if path else None)


def _warn(message: str) -> None:
    print(f"linteum: {message}", file=sys.stderr)


#: Attribute marking the stderr handler the CLI installs for gateway logs.
_CLI_LOG_HANDLER = "_linteum_cli_log_handler"

_GATEWAY_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}


class _JsonLogFormatter(logging.Formatter):
    """One JSON object per line (``logging.format: json``)."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": round(record.created, 3),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["error"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def _configure_logging(log_config) -> None:
    """Route ``linteum.gateway`` records to stderr for the CLI process.

    Called by ``serve`` and ``chat``.  ``logging.level`` selects the threshold
    (default ``info``) and ``logging.format`` the line format.  The handler is
    tagged and replaced on a repeated call, so an embedded host that invokes
    the CLI entry point twice does not stack duplicate output.
    """
    logger = logging.getLogger("linteum.gateway")
    level = _GATEWAY_LEVELS.get(str(log_config.level).lower(), logging.INFO)
    logger.setLevel(level)
    for handler in list(logger.handlers):
        if getattr(handler, _CLI_LOG_HANDLER, False):
            logger.removeHandler(handler)
    handler = logging.StreamHandler(sys.stderr)
    setattr(handler, _CLI_LOG_HANDLER, True)
    if str(log_config.format).lower() == "json":
        handler.setFormatter(_JsonLogFormatter())
    else:
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s",
            datefmt="%H:%M:%S",
        ))
    logger.addHandler(handler)


# ---------------------------------------------------------------------------
# serve
# ---------------------------------------------------------------------------

async def _serve(args) -> int:
    service = _build_service(args.config)
    effective = service.effective(strict=False)
    cfg = effective.config
    _configure_logging(cfg.logging)
    for issue in effective.warnings:
        _warn(f"{issue.code}: {issue.message}")

    transport = "stdio" if args.stdio else "websocket" if args.ws \
        else cfg.gateway.transport
    if transport in ("auto", "inproc"):
        transport = "websocket"
    if transport not in ("stdio", "websocket"):
        _warn(f"unsupported transport for serve: {transport!r}")
        return 2

    host_name = args.host or cfg.gateway.websocket.host
    port = int(args.port or cfg.gateway.websocket.port)
    endpoint = (
        f"ws://{host_name}:{port}/" if transport == "websocket" else "stdio://"
    )
    lease_manager = None if args.no_lease else FileLeaseManager()

    host = AgentHost(
        effective,
        config_service=service,
        lease_manager=lease_manager,
        endpoint=endpoint,
    )
    await host.start()
    server = GatewayServer(host, config_service=service)
    try:
        if transport == "stdio":
            transport_impl = await StdioTransport.open()
            await server.serve(transport_impl)
        else:
            from ..gateway.websocket_server import serve_websocket
            import signal

            stop = asyncio.Event()
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, stop.set)
                except (NotImplementedError, RuntimeError):  # pragma: no cover
                    pass
            try:
                await serve_websocket(
                    server,
                    host=host_name,
                    port=port,
                    stop=stop,
                    allow_remote=args.allow_remote,
                )
            finally:
                stop.set()
    except asyncio.CancelledError:
        raise
    finally:
        await server.close()
        await host.close()
    return 0


# ---------------------------------------------------------------------------
# frame rendering
# ---------------------------------------------------------------------------

def _text_of(message) -> str:
    if isinstance(message, str):
        return message
    if not isinstance(message, dict):
        return ""
    content = message.get("content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


def _brief(value, limit: int = 400) -> str:
    text = value if isinstance(value, str) else str(value)
    return text if len(text) <= limit else text[:limit] + "…"


class _Renderer:
    """Render semantic frames to a terminal (shared by one-shot and REPL)."""

    def __init__(self, *, show_reasoning: bool = False, stream=None) -> None:
        self.show_reasoning = show_reasoning
        self.out = stream or sys.stdout
        self._streamed = False
        self.failed = False
        #: True between ``compaction.started`` and its terminal; used to explain
        #: why a message sent now is queued until the compaction finishes.
        self.compaction_active = False
        self._artifact_chunks: dict[str, list[bytes]] = {}
        self._artifact_events: dict[tuple[str, int], asyncio.Event] = {}

    def print(self, text: str = "", *, end: str = "\n") -> None:
        self.out.write(text + end)
        self.out.flush()

    # -- artifact reassembly (used by /summary) ----------------------------
    def begin_artifact(self, ref: str) -> None:
        self._artifact_chunks[ref] = []

    def artifact_event(self, ref: str, offset: int) -> asyncio.Event:
        event = asyncio.Event()
        self._artifact_events[(ref, offset)] = event
        return event

    def artifact_text(self, ref: str) -> str:
        return b"".join(self._artifact_chunks.get(ref, ())).decode(
            "utf-8", "replace",
        )

    def render(self, frame: Frame) -> None:
        name = frame.frame
        payload = frame.payload or {}
        if name == "user.message":
            text = payload.get("text") or ""
            if text:
                self.print(f"> {text}")
            content = payload.get("content")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "image":
                        label = part.get("name") or "image"
                        self.print(f"[image: {label} ({part.get('ref', '')})]")
        elif name == "assistant.started":
            self._streamed = False
        elif name == "assistant.delta":
            self._streamed = True
            self.print(payload.get("text", ""), end="")
        elif name == "reasoning.delta":
            if self.show_reasoning:
                self.print(f"\n[reasoning] {payload.get('text', '')}")
        elif name == "assistant.message":
            text = _text_of(payload.get("message"))
            if not self._streamed and text:
                self.print(text, end="")
            self.print()
            for call in payload.get("tool_calls") or []:
                self.print(f"[tool call] {call.get('name')} {_brief(call.get('args'))}")
        elif name == "tool.requested":
            self.print(f"[tool] {payload.get('name')} {_brief(payload.get('args'))}")
        elif name == "tool.result":
            status = "ok" if payload.get("ok") else f"failed {payload.get('code') or ''}".strip()
            self.print(f"[tool result] {payload.get('name')}: {status} {_brief(payload.get('output') or payload.get('error') or '')}")
        elif name == "approval.required":
            self.print(
                f"\n[approval required] call_id={payload.get('call_id')} "
                f"tool={payload.get('name')} args={payload.get('args_preview')}\n"
                f"  /approve {payload.get('call_id')}   /deny {payload.get('call_id')}"
            )
        elif name == "approval.resolved":
            self.print(f"[approval] {payload.get('call_id')} -> {payload.get('decision')}")
        elif name == "agent.completed":
            finish = payload.get("finish")
            self.print(f"\n[done] round={payload.get('round')} finish={finish}")
            if finish == "error":
                self.failed = True
                if payload.get("error_info"):
                    info = payload["error_info"]
                    self.print(f"[error] {info.get('code')}: {info.get('message')}")
        elif name == "error":
            self.failed = True
            info = payload.get("error_info") or {}
            self.print(f"\n[error] {info.get('code')}: {info.get('message')}")
        elif name == "notice":
            kind = payload.get("kind")
            if kind == "frame_too_large":
                self.print(f"[notice] frame too large: {payload.get('frame')}")
            elif kind == "input_failed":
                info = payload.get("error_info") or {}
                self.print(f"[error] queued message failed: {info.get('code')}: {info.get('message')}")
            else:
                self.print(f"[notice] {kind}")
        elif name == "reduction.started":
            self.compaction_active = True
            self.print(
                f"[context] reducing tool output message_index="
                f"{payload.get('message_index')} "
                f"({payload.get('original_tokens')} -> "
                f"{payload.get('target_tokens')} tokens)"
            )
        elif name == "reduction.applied":
            self.print(
                f"[context] reduced message_index={payload.get('message_index')} "
                f"tokens {payload.get('original_tokens')} -> {payload.get('tokens')}"
            )
        elif name == "reduction.failed":
            info = payload.get("error_info") or {}
            self.print(
                f"[context] reduction failed stage={payload.get('stage')} "
                f"code={payload.get('code')} {info.get('message') or ''}"
            )
        elif name == "compaction.started":
            self.compaction_active = True
            self.print(
                f"[context] compacting messages {payload.get('from_index')}.."
                f"{payload.get('to_index')} ({payload.get('reason')})"
            )
        elif name == "compaction.applied":
            self.compaction_active = False
            summary_tokens = payload.get("tokens")
            freed = payload.get("freed_tokens")
            self.print(
                f"[context] compacted messages {payload.get('from_index')}.."
                f"{payload.get('to_index')} ({payload.get('reason')}); "
                f"summary={summary_tokens} tok, freed={freed} tok, "
                f"fallback={bool(payload.get('fallback', False))}"
            )
            preview = (payload.get("summary") or "").strip()
            if preview:
                self.print(_brief(preview, 800))
            if preview or payload.get("summary_artifact"):
                self.print(
                    f"[context] full summary: /summary {payload.get('request_id')}"
                )
        elif name == "compaction.failed":
            self.compaction_active = False
            info = payload.get("error_info") or {}
            self.print(
                f"[context] compaction failed stage={payload.get('stage')} "
                f"code={payload.get('code')} "
                f"retryable={bool(payload.get('retryable', False))} "
                f"view_changed={bool(payload.get('view_changed', False))}"
                + (f" {info.get('message')}" if info.get("message") else "")
            )
        elif name == "compaction.removed":
            self.print(
                f"[context] compaction removed "
                f"request_id={payload.get('request_id')} "
                f"range={payload.get('from_index')}..{payload.get('to_index')}"
            )
        elif name == "artifact.chunk":
            chunk = payload.get("chunk") or payload
            ref = chunk.get("ref")
            if isinstance(ref, str):
                try:
                    data = base64.b64decode(chunk.get("data") or "")
                except (ValueError, TypeError):
                    data = b""
                self._artifact_chunks.setdefault(ref, []).append(data)
                offset = int(chunk.get("offset") or 0)
                event = self._artifact_events.pop((ref, offset), None)
                if event is not None:
                    event.set()
        elif name == "mode":
            self.print(
                f"[mode] {payload.get('name')} [{payload.get('source')}]"
            )
        elif name == "history.page":
            self.print(f"[history] {len(payload.get('frames') or [])} frame(s), "
                       f"next_seq={payload.get('next_seq')}")
            for inner in payload.get("frames") or []:
                try:
                    self.render(Frame.from_dict(inner))
                except Exception:  # noqa: BLE001 - history rendering is best effort
                    continue
        elif name in ("snapshot", "phase.changed", "flow", "event", "bye", "gap"):
            if name == "gap":
                self.print(f"[gap] missing seq {payload.get('from_seq')}..{payload.get('to_seq')}")
            elif name == "bye":
                self.print(f"[bye] {payload.get('reason')}")
        else:
            return


async def _print_frames(
    client: AgentClient,
    renderer: _Renderer,
    done: asyncio.Event,
    *,
    signal_on_completion: bool = False,
    target_client_message_id: Optional[str] = None,
) -> None:
    # One-shot waits for the completion of *its* message.  A queued message is
    # published later, so the printer arms only after the matching user.message
    # frame — otherwise a still-running previous turn would end the command.
    armed = not signal_on_completion
    try:
        async for frame in client.iter_frames():
            if frame.replay and frame.frame not in ("snapshot", "history.page"):
                continue  # replayed history is rendered on demand via /history
            renderer.render(frame)
            if not signal_on_completion or frame.replay:
                continue
            if (
                frame.frame == "user.message"
                and frame.payload.get("client_message_id") == target_client_message_id
            ):
                armed = True
            elif armed and frame.frame in ("agent.completed", "error"):
                done.set()
    except asyncio.CancelledError:
        return
    except (ConnectionClosed, ClientError):
        return
    except Exception:  # noqa: BLE001 - a rendering stream must not crash the CLI
        return
    finally:
        done.set()


# ---------------------------------------------------------------------------
# embedded chat
# ---------------------------------------------------------------------------

async def _admit_cli_images(
    client: AgentClient,
    session_id: str,
    paths,
    image_settings,
) -> tuple[list[dict], Optional[str]]:
    """Read local files, admit them through the gateway, return image blocks."""
    if not paths:
        return [], None
    if not _feature_enabled(client, "attachments.user"):
        return [], "gateway does not support user image uploads"
    blocks: list[dict] = []
    max_bytes = int(getattr(image_settings, "max_bytes", 4 * 1024 * 1024))
    for raw_path in paths:
        path = Path(raw_path).expanduser()
        try:
            info = path.stat()
        except OSError:
            return [], f"image file not found: {raw_path}"
        if not path.is_file():
            return [], f"not a regular file: {raw_path}"
        if info.st_size <= 0:
            return [], f"image file is empty: {raw_path}"
        if info.st_size > max_bytes:
            return [], f"image is {info.st_size} bytes; limit is {max_bytes}"
        try:
            data = path.read_bytes()
        except OSError as exc:
            return [], f"failed to read image {raw_path}: {exc}"
        try:
            block = await client.admit_image(session_id, data, name=path.name)
        except ClientError as exc:
            return [], f"{exc.code}: {exc}"
        blocks.append(block)
    return blocks, None


async def _send_cli_images(
    client: AgentClient,
    renderer: _Renderer,
    session_id: str,
    paths,
    text: str,
    image_settings,
) -> bool:
    blocks, error = await _admit_cli_images(
        client, session_id, paths, image_settings,
    )
    if error is not None:
        renderer.print(f"[error] {error}")
        return False
    content: list = []
    if text:
        content.append({"type": "text", "text": text})
    content.extend(blocks)
    await client.send_message(session_id, text, content=content)
    return True


async def _chat(args) -> int:
    service = _build_service(args.config)
    effective = service.effective(strict=False)
    _configure_logging(effective.config.logging)
    for issue in effective.warnings:
        _warn(f"{issue.code}: {issue.message}")
    workspace = Path(args.workspace).expanduser().resolve()
    lease_manager = None if args.no_lease else FileLeaseManager()

    host = AgentHost(
        effective, config_service=service, lease_manager=lease_manager,
        endpoint="inproc://cli",
    )
    await host.start()
    server = GatewayServer(host, config_service=service)
    client_end, server_end = inproc_pair()
    serve_task = asyncio.create_task(server.serve(server_end))
    client = AgentClient(client_end, client_id="cli")
    renderer = _Renderer(show_reasoning=args.show_reasoning)
    printer: Optional[asyncio.Task] = None
    session_id = args.session_id or f"cli-{uuid.uuid4().hex[:8]}"
    try:
        await client.connect()
        created = await client.create_session(
            str(workspace), session_id=session_id, profile=args.profile,
            mode=args.mode,
        )
        session_id = created["session"]["session_id"]
        await client.subscribe(session_id, after_seq=0)

        done = asyncio.Event()
        one_shot = bool(args.message) or bool(args.image)
        message_id = f"m-{uuid.uuid4().hex[:16]}" if one_shot else None
        printer = asyncio.create_task(
            _print_frames(
                client, renderer, done,
                signal_on_completion=one_shot,
                target_client_message_id=message_id,
            )
        )
        if one_shot:
            text = args.message or ""
            if args.image:
                blocks, error = await _admit_cli_images(
                    client, session_id, args.image,
                    effective.config.agent.images,
                )
                if error is not None:
                    _warn(error)
                    return 1
                content: list = []
                if text:
                    content.append({"type": "text", "text": text})
                content.extend(blocks)
                await client.send_message(
                    session_id, text, content=content,
                    client_message_id=message_id,
                )
            else:
                await client.send_message(
                    session_id, text, client_message_id=message_id,
                )
            timeout = args.timeout
            try:
                if timeout:
                    await asyncio.wait_for(done.wait(), timeout=timeout)
                else:
                    await done.wait()
            except asyncio.TimeoutError:
                _warn(f"no completion within {timeout}s")
                return 3
            return 1 if renderer.failed else 0
        await _repl(
            client, renderer, session_id,
            image_settings=effective.config.agent.images,
        )
        return 0
    except ClientError as exc:
        _warn(f"{exc.code}: {exc}")
        return 1
    finally:
        if printer is not None:
            printer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await printer
        await client.close()
        with contextlib.suppress(asyncio.CancelledError):
            await serve_task
        await server.close()
        await host.close()


_REPL_HELP = """\
commands:
  /approve <call_id> [reason]   approve a pending tool call
  /deny <call_id> [reason]      deny a pending tool call
  /interrupt [reason]           interrupt the current round
  /resume                       resume a paused session
  /image <path> [text]          upload a local image and send it
  /history [limit]              read recent history
  /compact                      compact the context now
  /compactions [limit]          list recent compaction records
  /compactions undo [id]        undo the latest compaction record
  /summary [request_id]         show a compaction summary
  /context                      show context policy and compaction state
  /mode                         list available modes
  /mode <name>                  switch the session mode (must be idle)
  /mode status                  show the current mode
  /session                      print the current session id
  /quit                         exit
anything else is sent as a user message.
"""


def _feature_enabled(client: AgentClient, name: str) -> bool:
    hello = client.hello_info or {}
    return name in (hello.get("features") or ())


async def _read_artifact_text(
    client: AgentClient, renderer: _Renderer, session_id: str, ref: str,
) -> Optional[str]:
    """Read one artifact through chunk frames consumed by the printer task."""
    renderer.begin_artifact(ref)
    offset = 0
    for _ in range(64):
        event = renderer.artifact_event(ref, offset)
        result = await client.read_artifact(
            session_id, ref, offset=offset, limit=1_048_576,
        )
        try:
            await asyncio.wait_for(event.wait(), timeout=10)
        except asyncio.TimeoutError:
            return None
        if result.get("eof"):
            return renderer.artifact_text(ref)
        step = int(result.get("chunk_bytes") or 0)
        if step <= 0:
            return None
        offset += step
    return None


async def _show_summary(
    client: AgentClient, renderer: _Renderer, session_id: str,
    request_id: Optional[str] = None,
) -> None:
    result = await client.compactions(
        session_id, limit=1, request_id=request_id,
    )
    items = result.get("compactions") or []
    if not items:
        renderer.print(
            "[context] no compaction record"
            + (f" for {request_id}" if request_id else "")
        )
        return
    item = items[0]
    text: Optional[str] = None
    if item.get("summary_artifact"):
        text = await _read_artifact_text(
            client, renderer, session_id, item["summary_artifact"],
        )
        if text is None:
            renderer.print(
                "[context] summary artifact could not be read; "
                "showing the inline preview"
            )
    if text is None and item.get("summary"):
        text = item["summary"]
        if item.get("summary_truncated"):
            renderer.print(
                "[context] summary preview was truncated by the server"
            )
    if text is None:
        renderer.print("[context] no summary available for this record")
        return
    renderer.print(text)


async def _show_compaction_context(
    client: AgentClient, renderer: _Renderer, session_id: str,
) -> None:
    result = await client.session_context(
        session_id, include_messages=False,
    )
    context = result.get("context") or {}
    block = context.get("compaction") or {}
    renderer.print(
        f"[context] policy={block.get('policy')} "
        f"enabled={bool(block.get('enabled', False))} "
        f"estimated_tokens={context.get('estimated_tokens')}"
    )
    if block.get("enabled"):
        renderer.print(
            f"[context] window={block.get('window_tokens')} "
            f"trigger={block.get('trigger_tokens')} "
            f"hard_limit={block.get('hard_limit_tokens')} "
            f"compact_to={block.get('compact_to_tokens')} "
            f"keep_last={block.get('keep_last_messages')} "
            f"tool_output_max={block.get('tool_output_max_tokens')}"
        )
        if block.get("summary_profile"):
            renderer.print(
                f"[context] summary_profile={block.get('summary_profile')}"
            )
    latest = block.get("latest")
    renderer.print(
        f"[context] compactions={block.get('count', 0)} "
        f"reductions={block.get('reductions', 0)} "
        f"pending={block.get('pending')}"
    )
    if latest:
        renderer.print(
            f"[context] latest {latest.get('request_id')} "
            f"messages {latest.get('from_index')}..{latest.get('to_index')} "
            f"({latest.get('reason')}) freed={latest.get('freed_tokens')}"
        )


async def _show_compactions(
    client: AgentClient, renderer: _Renderer, session_id: str, limit: int,
) -> None:
    result = await client.compactions(session_id, limit=limit)
    items = result.get("compactions") or []
    if not items:
        renderer.print("[context] no compaction records")
        return
    for item in items:
        source = "none"
        if item.get("summary_artifact"):
            source = f"artifact {item['summary_artifact']}"
        elif item.get("summary"):
            source = "inline"
        renderer.print(
            f"{item.get('request_id')} [{item.get('from_index')}.."
            f"{item.get('to_index')}) {item.get('reason')} "
            f"messages={item.get('message_count')} "
            f"freed={item.get('freed_tokens')} summary={source}"
        )
    inflight = result.get("inflight") or {}
    for kind in ("reduction", "compaction"):
        pending = inflight.get(kind)
        if pending:
            renderer.print(
                f"[context] inflight {kind} {pending.get('request_id')}"
            )


async def _undo_compaction(
    client: AgentClient, renderer: _Renderer, session_id: str,
    request_id: Optional[str] = None,
) -> None:
    """Send the undo command, confirming first when no id was given.

    An explicit ``request_id`` is treated as confirmation (phase-3 §7.1).  The
    prompt and the success note both say that tool-output reductions remain in
    effect: undo only removes the checkpoint summary overlay.
    """
    if request_id is None:
        renderer.print(
            "Undo the latest compaction? The summary is removed from future "
            "requests; past replies and trimmed tool output stay as they are. "
            "[y/N] ",
            end="",
        )
        answer = await asyncio.to_thread(input)
        if answer.strip().lower() not in ("y", "yes"):
            renderer.print("[context] compaction undo cancelled")
            return
    try:
        result = await client.delete_last_compaction(
            session_id, request_id=request_id,
        )
    except ClientError as exc:
        if exc.code == "E_BUSY":
            renderer.print("[context] session is busy")
            return
        raise
    if result.get("removed"):
        renderer.print(
            "[context] compaction removal accepted "
            f"(request_id={result.get('request_id')})"
        )
        renderer.print("[context] tool output reductions remain in effect")
        return
    reason = result.get("reason")
    if reason == "none":
        renderer.print("[context] no compaction to undo")
    elif reason == "not_latest":
        renderer.print(
            "[context] compaction not latest "
            f"(latest={result.get('latest') or 'unknown'}); run /compactions"
        )
    elif reason == "publish_failed":
        renderer.print(
            "[context] compaction removal failed to publish; nothing changed"
        )
    else:
        renderer.print(
            f"[context] compaction removal rejected: {reason or 'unknown'}"
        )


async def _repl(
    client: AgentClient,
    renderer: _Renderer,
    session_id: str,
    *,
    image_settings=None,
) -> None:
    renderer.print(f"session {session_id} — /help for commands")
    while True:
        try:
            line = await asyncio.to_thread(input, "> ")
        except (EOFError, KeyboardInterrupt):
            renderer.print()
            return
        line = line.strip()
        if not line:
            continue
        try:
            if line in ("/quit", "/exit"):
                return
            if line == "/help":
                renderer.print(_REPL_HELP)
            elif line == "/session":
                renderer.print(session_id)
            elif line.startswith("/approve"):
                parts = line.split(maxsplit=2)
                if len(parts) < 2:
                    renderer.print("usage: /approve <call_id> [reason]")
                    continue
                await client.decide_approval(
                    session_id, parts[1], decision="grant",
                    reason=parts[2] if len(parts) > 2 else None,
                )
            elif line.startswith("/deny"):
                parts = line.split(maxsplit=2)
                if len(parts) < 2:
                    renderer.print("usage: /deny <call_id> [reason]")
                    continue
                await client.decide_approval(
                    session_id, parts[1], decision="deny",
                    reason=parts[2] if len(parts) > 2 else None,
                )
            elif line.startswith("/interrupt"):
                reason = line[len("/interrupt"):].strip() or None
                await client.interrupt(session_id, reason=reason)
            elif line == "/resume":
                await client.resume_agent(session_id)
            elif line == "/image" or line.startswith("/image "):
                if image_settings is None:
                    renderer.print("[error] image upload is unavailable")
                    continue
                try:
                    parts = shlex.split(line)
                except ValueError as exc:
                    renderer.print(f"[error] invalid /image arguments: {exc}")
                    continue
                if len(parts) < 2:
                    renderer.print("usage: /image <path> [text]")
                    continue
                text = " ".join(parts[2:]) if len(parts) > 2 else ""
                await _send_cli_images(
                    client, renderer, session_id, [parts[1]], text,
                    image_settings,
                )
            elif line.startswith("/history"):
                parts = line.split(maxsplit=1)
                limit = int(parts[1]) if len(parts) > 1 else 30
                await client.history(session_id, after_seq=0, limit=limit)
            elif line == "/compact" or line.startswith("/compact "):
                if line.strip() != "/compact":
                    renderer.print("usage: /compact")
                    continue
                if not _feature_enabled(client, "context.compact"):
                    renderer.print(
                        "[context] gateway does not support context compaction"
                    )
                    continue
                result = await client.compact(session_id)
                if result.get("requested"):
                    renderer.print(
                        "[context] compaction accepted "
                        f"(stage={result.get('stage')}, "
                        f"request_id={result.get('request_id')}, "
                        f"context_tokens={result.get('context_tokens')})"
                    )
                else:
                    renderer.print(
                        "[context] compaction rejected: "
                        f"{result.get('reason') or 'unknown'}"
                    )
            elif line.startswith("/compactions"):
                parts = line.split()
                if len(parts) > 1 and parts[1] == "undo":
                    if len(parts) > 3:
                        renderer.print("usage: /compactions undo [request_id]")
                        continue
                    if (
                        not _feature_enabled(client, "context.compact")
                        or not _feature_enabled(client, "context.compact.manage")
                    ):
                        renderer.print(
                            "[context] server does not support compaction undo"
                        )
                        continue
                    if renderer.compaction_active:
                        renderer.print(
                            "[context] session is busy; wait for compaction to finish"
                        )
                        continue
                    request_id = parts[2] if len(parts) == 3 else None
                    await _undo_compaction(
                        client, renderer, session_id, request_id,
                    )
                    continue
                if not _feature_enabled(client, "context.compact"):
                    renderer.print(
                        "[context] gateway does not expose compaction history"
                    )
                    continue
                parts = line.split(maxsplit=1)
                try:
                    limit = int(parts[1]) if len(parts) > 1 else 20
                except ValueError:
                    renderer.print("usage: /compactions [limit]")
                    continue
                await _show_compactions(
                    client, renderer, session_id, min(max(1, limit), 100),
                )
            elif line.startswith("/summary"):
                if not _feature_enabled(client, "context.compact"):
                    renderer.print(
                        "[context] gateway does not expose compaction history"
                    )
                    continue
                parts = line.split(maxsplit=1)
                request_id = parts[1].strip() if len(parts) > 1 else None
                await _show_summary(
                    client, renderer, session_id, request_id or None,
                )
            elif line.startswith("/context"):
                await _show_compaction_context(client, renderer, session_id)
            elif line.startswith("/mode"):
                parts = line.split()
                if len(parts) == 1:
                    result = await client.list_modes()
                    for item in result.get("modes") or []:
                        marker = " (default)" if item.get("default") else ""
                        renderer.print(
                            f"{item.get('name')} [{item.get('source')}]"
                            f"{marker} — {item.get('description') or ''}"
                        )
                elif parts[1] == "status":
                    result = await client.command(
                        "session.get", {"session_id": session_id},
                        session_id=session_id,
                    )
                    mode = (result.get("snapshot") or {}).get("mode")
                    if mode:
                        renderer.print(
                            f"{mode.get('name')} [{mode.get('source')}] "
                            f"{mode.get('digest') or ''}"
                        )
                    else:
                        renderer.print("no mode in snapshot")
                else:
                    result = await client.set_mode(session_id, parts[1])
                    mode = result.get("mode") or {}
                    renderer.print(
                        f"[mode] {mode.get('name')} [{mode.get('source')}] "
                        f"changed={result.get('changed')}"
                    )
                    for warning in result.get("warnings") or []:
                        renderer.print(f"[mode warning] {warning}")
            elif line.startswith("/"):
                renderer.print("unknown command; /help for the list")
            else:
                if renderer.compaction_active:
                    renderer.print(
                        "[context] message queued until compaction completes"
                    )
                await client.send_message(session_id, line)
        except ClientError as exc:
            renderer.print(f"[error] {exc.code}: {exc}")


# ---------------------------------------------------------------------------
# modes
# ---------------------------------------------------------------------------

def _run_mode(args) -> int:
    service = _build_service(args.config)
    cfg = service.effective(strict=False).config
    limits = ModeLimits(
        max_mode_bytes=cfg.agent.modes.max_mode_bytes,
        max_modes=cfg.agent.modes.max_modes,
    )
    if args.mode_command == "validate":
        path = Path(args.path).expanduser()
        package = ModePackage(
            name=path.stem, path=path,
            source_id="plugin:validate", priority=400,
        )
        try:
            definition = read_mode_package(package, limits)
        except ModeError as exc:
            print(f"{exc.code}: {exc}")
            return 1
        print(f"ok: {definition.name} ({definition.source_id})")
        return 0

    catalog = asyncio.run(load_mode_catalog(
        (BuiltinModeSource(),), limits=limits,
    ))
    if args.mode_command == "list":
        for name in sorted(catalog.entries):
            entry = catalog.entries[name]
            marker = " (default)" if name == cfg.agent.modes.default else ""
            print(
                f"{name}{marker}\t{entry.source_id}\t"
                f"{entry.definition.description}"
            )
        return 0

    entry = catalog.get(args.name)
    if entry is None:
        print(f"mode not found: {args.name}")
        return 1
    definition = entry.definition
    print(f"name: {definition.name}")
    print(f"source: {entry.source_id}")
    print(f"description: {definition.description}")
    print(f"extends: {definition.extends or '-'}")
    print(f"prompt_mode: {definition.prompt_mode}")
    print(
        "tools.include: "
        + (
            "all" if definition.tools.include is None
            else str(list(definition.tools.include))
        )
    )
    print(f"tools.exclude: {list(definition.tools.exclude)}")
    print(f"skills.enabled: {definition.skills.enabled}")
    print(
        "skills.include: "
        + (
            "all" if definition.skills.include is None
            else str(list(definition.skills.include))
        )
    )
    print(f"skills.exclude: {list(definition.skills.exclude)}")
    return 0


# ---------------------------------------------------------------------------
# plugins
# ---------------------------------------------------------------------------

def _plugin_limits(settings) -> PluginLimits:
    return PluginLimits(
        max_plugins=settings.max_plugins,
        max_tools_per_plugin=settings.max_tools_per_plugin,
        max_manifest_bytes=settings.max_manifest_bytes,
        load_timeout_ms=settings.load_timeout_ms,
        drain_grace_ms=settings.drain_grace_ms,
        unload_timeout_ms=settings.unload_timeout_ms,
    )


def _plugin_dirs(settings) -> list:
    return [Path(item).expanduser() for item in settings.dirs]


def _plugin_config_sources(manifest, values) -> tuple[dict, str]:
    """``key -> "default" | "file"`` for display, plus an optional error code.

    ``resolve_plugin_config`` returns the resolved values too, but those never
    leave this function: the CLI only ever prints sources (§4.5).  A resolution
    failure (invalid file config, required key missing) is data, not a crash —
    the caller can render the code without any configured value.
    """
    try:
        _resolved, sources = resolve_plugin_config(manifest, values)
    except PluginError as exc:
        return {}, exc.code
    return dict(sources), ""


def _plugin_manifest_dict(manifest, config_values=None) -> dict:
    payload = {
        "id": manifest.id,
        "version": manifest.version,
        "description": manifest.description,
        "source": manifest.source,
        "api_version": manifest.api_version,
        "runtime": manifest.runtime,
        "trust": manifest.trust,
        "entry": (
            {
                "file": manifest.entry.path.name,
                "callable": manifest.entry.qualname,
            }
            if manifest.entry is not None else None
        ),
        "tools": [
            {
                "name": item.name,
                "side_effect": item.side_effect,
                "timeout": item.timeout,
                "concurrency": item.concurrency,
                "idempotent": item.idempotent,
                "requires_approval": item.requires_approval,
                "backend": item.backend,
            }
            for item in manifest.tools
        ],
        "skills": [path.name for path in manifest.skill_dirs],
        "modes": [path.stem for path in manifest.mode_paths],
        "digest": manifest.digest,
    }
    # v0.4 display fields (§4.5): sources and names only, never values.
    # Empty lists are omitted so pre-v0.4 plugins keep the existing shape.
    sources, config_error = _plugin_config_sources(manifest, config_values)
    if sources:
        payload["config"] = sources
    if config_error:
        payload["config_error"] = config_error
    if manifest.needs_secrets:
        payload["secrets"] = list(manifest.needs_secrets)
    if manifest.hooks:
        payload["hooks"] = list(manifest.hooks)
    if manifest.subscribes:
        payload["subscribes"] = list(manifest.subscribes)
    if manifest.publishes:
        payload["publishes"] = list(manifest.publishes)
    return payload


def _plugin_manage_fail(args, code: str, message: str, hint: str = "") -> int:
    if getattr(args, "json", False):
        _json_dump({
            "ok": False,
            "code": code,
            "message": message,
            "hint": hint,
        })
    else:
        suffix = f" ({hint})" if hint else ""
        print(f"{code}: {message}{suffix}")
    return 1


def _run_plugin_manage(args) -> int:
    """Persistently edit ``agent.plugins.allow``; never imports plugin code."""
    service = _build_service(args.config)
    try:
        effective = service.effective(strict=False)
    except ConfigError as exc:
        return _plugin_manage_fail(
            args, "E_PLUGIN_CONFIG",
            f"cannot read configuration ({exc.code})",
        )
    cfg = effective.config
    if effective.sources.get("agent.plugins.allow") == "env":
        # Writing the file would not change the effective value (D25).
        return _plugin_manage_fail(
            args, "E_PLUGIN_CONFIG",
            "agent.plugins.allow is overridden by the environment",
            f"unset {env_var_for('agent.plugins.allow')}",
        )
    try:
        file_config = service.store.load(create=False)
    except ConfigError as exc:
        return _plugin_manage_fail(
            args, "E_PLUGIN_CONFIG",
            f"cannot read configuration ({exc.code})",
        )

    settings = cfg.agent.plugins
    catalog = scan_plugins(_plugin_dirs(settings), limits=_plugin_limits(settings))
    found = {manifest.id for manifest in catalog.manifests}
    invalid = {issue.id for issue in catalog.invalid if issue.id}
    plugin_id = args.id
    enable = args.plugin_command == "enable"
    warnings: list[str] = []

    if enable and plugin_id not in found:
        if plugin_id in invalid:
            return _plugin_manage_fail(
                args, "E_PLUGIN_MANIFEST",
                f"invalid plugin manifest: {plugin_id!r}",
            )
        return _plugin_manage_fail(
            args, "E_PLUGIN_NOT_FOUND", f"plugin not found: {plugin_id!r}",
        )
    if not enable and plugin_id not in found:
        # disable is the escape hatch for stale allow entries (§11.3).
        warnings.append(
            f"plugin.not_found: {plugin_id!r} is not discovered; "
            "removing it from agent.plugins.allow"
        )

    allow = list(file_config.agent.plugins.allow)
    changed = False
    if enable and plugin_id not in allow:
        allow.append(plugin_id)
        changed = True
    elif not enable and plugin_id in allow:
        allow.remove(plugin_id)
        changed = True
    if changed:
        try:
            service.set(
                "agent.plugins.allow", allow,
                expected_revision=service.revision(),
            )
        except ConfigError as exc:
            return _plugin_manage_fail(
                args, "E_PLUGIN_CONFIG",
                f"cannot update agent.plugins.allow ({exc.code})",
            )

    enabled = plugin_id in allow
    if getattr(args, "json", False):
        _json_dump({
            "ok": True,
            "id": plugin_id,
            "enabled": enabled,
            "changed": changed,
            "persisted": True,
            # The CLI cannot know whether a host is running; any change (and
            # even a no-op re-assertion) only affects the next start (§11.3).
            "restart_required": True,
            "warnings": warnings,
        })
        return 0
    for warning in warnings:
        print(f"[warning] {warning}")
    if not changed:
        print("no changes")
    else:
        print(
            f"{plugin_id}: {'enabled' if enabled else 'disabled'} "
            "[restart required]"
        )
    return 0


def _run_plugin(args) -> int:
    """Offline plugin inspection; never imports plugin code (D3 / §11.3)."""
    if args.plugin_command in ("enable", "disable"):
        return _run_plugin_manage(args)
    service = _build_service(args.config)
    cfg = service.effective(strict=False).config
    settings = cfg.agent.plugins
    limits = _plugin_limits(settings)

    if args.plugin_command == "validate":
        path = Path(args.path).expanduser()
        root = path.parent if path.name == "plugin.yaml" else path
        try:
            manifest = read_plugin_manifest(
                root, source=root.name, limits=limits,
            )
        except PluginError as exc:
            print(f"{exc.code}: {exc}")
            return 1
        errors: list[str] = []
        warnings: list[str] = []
        mode_limits = ModeLimits(
            max_mode_bytes=cfg.agent.modes.max_mode_bytes,
            max_modes=cfg.agent.modes.max_modes,
        )
        for mode_path in manifest.mode_paths:
            try:
                read_mode_package(
                    ModePackage(
                        name=mode_path.stem, path=mode_path,
                        source_id=f"plugin:{manifest.id}", priority=400,
                    ),
                    mode_limits,
                )
            except ModeError as exc:
                errors.append(f"mode {mode_path.stem!r}: {exc.code}: {exc}")
        skill_settings = cfg.agent.skills
        skill_limits = SkillLimits(
            max_result_bytes=skill_settings.max_result_bytes,
            max_skill_bytes=skill_settings.max_skill_bytes,
            max_resource_bytes=skill_settings.max_resource_bytes,
            max_resources_per_skill=skill_settings.max_resources_per_skill,
            max_index_bytes=skill_settings.max_index_bytes,
            max_skills=skill_settings.max_skills,
            max_catalog_bytes=skill_settings.max_catalog_bytes,
        )
        for skill_dir in manifest.skill_dirs:
            try:
                entry, skill_warnings = load_package(
                    SkillPackage(
                        source_id=f"plugin:{manifest.id}", priority=400,
                        root=skill_dir,
                    ),
                    skill_limits,
                    budget_bytes=skill_settings.max_catalog_bytes,
                )
            except Exception as exc:  # noqa: BLE001 - report, do not crash
                errors.append(
                    f"skill {skill_dir.name!r}: {type(exc).__name__}: {exc}"
                )
                continue
            warnings.extend(skill_warnings)
            if entry is None:
                errors.append(f"skill {skill_dir.name!r}: SKILL.md is invalid")
        for warning in warnings:
            print(f"[warning] {warning}")
        for error in errors:
            print(f"[error] {error}")
        if errors:
            return 1
        print(f"ok: {manifest.id} {manifest.version}")
        return 0

    catalog = scan_plugins(_plugin_dirs(settings), limits=limits)
    allow = set(settings.allow)
    warnings = list(catalog.warnings)
    found = {manifest.id for manifest in catalog.manifests}
    for plugin_id in settings.allow:
        if plugin_id not in found:
            warnings.append(
                f"plugin.not_found: {plugin_id!r} from agent.plugins.allow"
            )

    if args.plugin_command == "list":
        rows = [
            {
                **_plugin_manifest_dict(
                    manifest, settings.config.get(manifest.id, {}),
                ),
                "state": "discovered" if manifest.id in allow else "disabled",
                "enabled": manifest.id in allow,
            }
            for manifest in catalog.manifests
        ]
        invalid = [issue.to_dict() for issue in catalog.invalid]
        if args.json:
            print(json.dumps(
                {"plugins": rows, "invalid": invalid, "warnings": warnings},
                ensure_ascii=False, indent=2,
            ))
            return 0
        for row in rows:
            print(
                f"{row['id']}\t{row['version']}\t{row['state']}\t"
                f"tools={len(row['tools'])} skills={len(row['skills'])} "
                f"modes={len(row['modes'])}"
            )
        for item in invalid:
            print(f"{item['source']}\t-\tinvalid\t{item['code']}: {item['error']}")
        for warning in warnings:
            print(f"[warning] {warning}")
        return 0

    manifest = next(
        (item for item in catalog.manifests if item.id == args.id), None,
    )
    if manifest is None:
        invalid = catalog.invalid
        detail = "; ".join(
            f"{issue.source}: {issue.code}" for issue in invalid
        )
        print(f"plugin not found: {args.id}" + (f" ({detail})" if detail else ""))
        return 1
    payload = _plugin_manifest_dict(
        manifest, settings.config.get(manifest.id, {}),
    )
    payload["enabled"] = manifest.id in allow
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(f"id: {manifest.id}")
    print(f"version: {manifest.version}")
    print(f"source: {manifest.source}")
    print(f"description: {manifest.description or '-'}")
    print(f"api_version: {manifest.api_version}")
    print(f"runtime: {manifest.runtime}")
    print(f"trust: {manifest.trust}")
    print(f"enabled: {manifest.id in allow}")
    if manifest.entry is not None:
        print(f"entry: {manifest.entry.path.name}:{manifest.entry.qualname}")
    for item in manifest.tools:
        print(
            f"tool: {item.name} side_effect={item.side_effect} "
            f"timeout={item.timeout} concurrency={item.concurrency} "
            f"idempotent={item.idempotent} "
            f"requires_approval={item.requires_approval} backend={item.backend}"
        )
    for path in manifest.skill_dirs:
        print(f"skill: {path.name}")
    for path in manifest.mode_paths:
        print(f"mode: {path.stem}")
    for key, source in payload.get("config", {}).items():
        print(f"config.{key}: {source}")
    if "config_error" in payload:
        print(f"config: invalid ({payload['config_error']})")
    if manifest.needs_secrets:
        # Declared names only: the CLI never resolves or prints secret values.
        print("secrets: " + ", ".join(manifest.needs_secrets))
    for hook in manifest.hooks:
        print(f"hook: {hook}")
    if manifest.subscribes:
        print("subscribes: " + ", ".join(manifest.subscribes))
    if manifest.publishes:
        print("publishes: " + ", ".join(manifest.publishes))
    return 0


# ---------------------------------------------------------------------------
# sessions
# ---------------------------------------------------------------------------

async def _sessions(args) -> int:
    service = _build_service(args.config)
    effective = service.effective(strict=False)
    host = AgentHost(effective, config_service=service)
    try:
        infos = await host.list_sessions(
            limit=args.limit, workspace=args.workspace,
        )
        if not infos:
            print("(no sessions)")
            return 0
        for info in infos:
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(info.updated_at))
            print(
                f"{info.session_id}\t{stamp}\t{info.phase}\t"
                f"{info.message_count} msg\t{info.workspace or ''}"
            )
        return 0
    finally:
        await host.close()


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------

def _format_value(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return json.dumps(value, ensure_ascii=False, default=str)


def _issue_line(issue) -> str:
    key = f" {issue.key}" if issue.key else ""
    hint = f" ({issue.hint})" if issue.hint else ""
    return f"{issue.severity}:{key} [{issue.code}] {issue.message}{hint}"


def _json_dump(payload) -> None:
    print(json.dumps(
        payload, ensure_ascii=False, indent=2, sort_keys=True, default=str,
    ))


def _config_error(exc: ConfigError, *, json_mode: bool) -> int:
    if json_mode:
        _json_dump({"ok": False, "error": exc.to_dict()})
    else:
        key = f" {exc.key}" if exc.key else ""
        hint = f" ({exc.hint})" if exc.hint else ""
        _warn(f"{exc.code}{key}: {exc}{hint}")
    return 1


def _print_apply(result) -> None:
    if result.applied_live:
        print("live:", ", ".join(result.applied_live))
    if result.requires_new_session:
        print("new_session:", ", ".join(result.requires_new_session))
    if result.requires_restart:
        print("restart:", ", ".join(result.requires_restart))
    for warning in result.warnings:
        print(_issue_line(warning))


def _section_matches(key: str, spec_section: str, wanted: str) -> bool:
    return (
        key == wanted
        or key.startswith(wanted + ".")
        or spec_section == wanted
        or spec_section.startswith(wanted + ".")
    )


def _filter_values(values, section: str):
    """Return the nested slice for a dotted section/key prefix (JSON list)."""
    current = values
    for part in section.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return {}
    return {section: current}


def _filter_sources(sources: dict, section: str) -> dict:
    return {
        key: source for key, source in sources.items()
        if key == section or key.startswith(section + ".")
    }


def _coerce_cli_value(key: str, raw: str):
    """Map ``null``/``none`` to None only for nullable schema fields."""
    spec = get_spec(key)
    if spec.nullable and raw.strip().lower() in ("null", "none", "~"):
        return None
    return raw


def _config_init(service: ConfigService, args) -> int:
    store = service.store
    if store.exists() and not args.force:
        _warn(f"{store.path} already exists; use --force to overwrite")
        return 1
    store.save(default_config())
    effective = service.effective(strict=False)
    if args.json:
        _json_dump({
            "ok": True,
            "path": service.path(),
            "revision": effective.revision,
            "issues": [issue.to_dict() for issue in effective.issues],
        })
        return 0
    print(f"wrote {store.path}")
    print(f"revision: {effective.revision}")
    for issue in effective.issues:
        print(_issue_line(issue))
    return 0


def _config_path(service: ConfigService, args) -> int:
    payload = {
        "path": service.path(),
        "revision": service.revision(),
        "exists": service.exists(),
    }
    if args.json:
        _json_dump(payload)
    else:
        print(payload["path"])
    return 0


def _config_list(service: ConfigService, args) -> int:
    effective = service.effective(strict=False)
    if args.json:
        values = effective.to_dict(reveal=False)
        sources = effective.sources_dict()
        if args.section:
            values = _filter_values(values, args.section)
            sources = _filter_sources(sources, args.section)
        payload = {
            "ok": True,
            "path": service.path(),
            "revision": effective.revision,
            "values": values,
            "issues": [issue.to_dict() for issue in effective.issues],
        }
        if args.section:
            payload["section"] = args.section
        if args.show_origin:
            payload["sources"] = sources
        _json_dump(payload)
        return 0

    print(f"# {service.path()}")
    if effective.revision:
        print(f"# revision {effective.revision}")
    current_section = None
    for spec in field_specs(effective.config):
        if args.section and not _section_matches(spec.key, spec.section, args.section):
            continue
        group = spec.section or spec.key.split(".")[0]
        if group != current_section:
            print(f"\n[{group}]")
            current_section = group
        value = effective.get(spec.key)
        if not value.set:
            shown = "<unset>"
        elif value.secret:
            shown = value.masked or "***"
        else:
            shown = _format_value(value.value)
        origin = f"  [{value.source}]" if args.show_origin else ""
        print(f"{spec.key} = {shown}{origin}")
    if effective.issues:
        print()
        for issue in effective.issues:
            print(_issue_line(issue))
    return 0


def _config_get(service: ConfigService, args) -> int:
    if args.reveal and not sys.stdout.isatty():
        _warn("--reveal is only allowed on a local terminal (stdout is not a TTY)")
        return 1
    value = service.get(args.key, reveal=args.reveal)
    if args.json:
        _json_dump(value.to_dict())
        return 0
    if not value.set:
        print("<unset>")
    elif value.secret and not args.reveal:
        print(value.masked or "***")
    else:
        print(_format_value(value.value))
    return 0


def _config_set(service: ConfigService, args) -> int:
    value = _coerce_cli_value(args.key, args.value)
    change_set = service.set(
        args.key,
        value,
        expected_revision=args.expected_revision,
        persist=not args.no_persist,
    )
    result = service.apply(change_set)
    if args.json:
        _json_dump({
            "ok": True,
            "revision": change_set.revision,
            "persisted": not args.no_persist,
            "changes": [change.to_dict() for change in change_set.changes],
            "apply": result.to_dict(),
        })
        return 0
    if not change_set.changes:
        print("no changes")
    else:
        for change in change_set.changes:
            print(
                f"{change.key}: {_format_value(change.old)} -> "
                f"{_format_value(change.new)}  [{change.scope}]"
            )
    print(f"revision: {change_set.revision or '<missing>'}")
    if args.no_persist:
        print("not persisted (--no-persist)")
    _print_apply(result)
    return 0


def _config_unset(service: ConfigService, args) -> int:
    change_set = service.unset(
        args.key,
        expected_revision=args.expected_revision,
        persist=not args.no_persist,
    )
    result = service.apply(change_set)
    if args.json:
        _json_dump({
            "ok": True,
            "revision": change_set.revision,
            "persisted": not args.no_persist,
            "changes": [change.to_dict() for change in change_set.changes],
            "apply": result.to_dict(),
        })
        return 0
    if not change_set.changes:
        print("no changes (already at the schema default)")
    else:
        for change in change_set.changes:
            print(
                f"{change.key}: {_format_value(change.old)} -> "
                f"{_format_value(change.new)}  [{change.scope}]"
            )
    print(f"revision: {change_set.revision or '<missing>'}")
    if args.no_persist:
        print("not persisted (--no-persist)")
    _print_apply(result)
    return 0


def _config_edit(service: ConfigService, args) -> int:
    store = service.store
    if not store.exists():
        store.save(default_config())
        _warn(f"created default config at {store.path}")
    # Snapshot the pre-edit view for the diff; an already-invalid file is left
    # editable (the post-edit validation is authoritative).
    try:
        service.effective(strict=False)
    except ConfigError:
        pass
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    if not editor:
        _warn("set $VISUAL or $EDITOR to edit the config")
        return 1
    parts = shlex.split(editor)
    if not parts:
        _warn("$VISUAL/$EDITOR is empty")
        return 1
    try:
        completed = subprocess.run([*parts, str(store.path)])
    except OSError as exc:
        _warn(f"failed to launch editor: {exc}")
        return 1

    issues = service.validate()
    errors = [issue for issue in issues if issue.is_error]
    for issue in issues:
        print(_issue_line(issue), file=sys.stderr if issue.is_error else sys.stdout)
    if errors:
        _warn("config kept as-is; fix the errors and rerun `linteum config edit`")
        return 1
    if completed.returncode != 0:
        _warn(f"editor exited with status {completed.returncode}")
        return 1

    changes = service.reload()
    if not changes.changes:
        print("no changes")
        return 0
    for change in changes.changes:
        print(
            f"{change.key}: {_format_value(change.old)} -> "
            f"{_format_value(change.new)}  [{change.scope}]"
        )
    print(f"revision: {changes.revision or '<missing>'}")
    _print_apply(service.apply(changes))
    return 0


def _config_validate(service: ConfigService, args) -> int:
    issues = service.validate(effective=args.effective, strict=args.strict)
    errors = [issue for issue in issues if issue.is_error]
    if args.json:
        _json_dump({
            "ok": not errors,
            "path": service.path(),
            "revision": service.revision(),
            "effective": args.effective,
            "strict": args.strict,
            "issues": [issue.to_dict() for issue in issues],
        })
        return 1 if errors else 0
    if not issues:
        print("ok")
    else:
        for issue in issues:
            print(_issue_line(issue))
    return 1 if errors else 0


def _config_reload(service: ConfigService, args) -> int:
    changes = service.reload()
    if args.json:
        _json_dump({"ok": True, **changes.to_dict()})
        return 0
    print(f"revision: {changes.revision or '<missing>'}")
    if not changes.changes:
        print("no changes")
    else:
        for change in changes.changes:
            print(
                f"{change.key}: {_format_value(change.old)} -> "
                f"{_format_value(change.new)}  [{change.scope}]"
            )
    return 0


def _config_apply(service: ConfigService, args) -> int:
    changes = service.reload()
    result = service.apply(changes)
    if args.json:
        _json_dump({"ok": True, **result.to_dict()})
        return 0
    print(f"revision: {result.revision or '<missing>'}")
    _print_apply(result)
    if not (result.applied_live or result.requires_new_session or result.requires_restart):
        print("no changes")
    return 0


def _run_config(args) -> int:
    service = _build_service(args.config)
    json_mode = bool(getattr(args, "json", False))
    try:
        command = args.config_command
        if command == "init":
            return _config_init(service, args)
        if command == "path":
            return _config_path(service, args)
        if command == "list":
            return _config_list(service, args)
        if command == "get":
            return _config_get(service, args)
        if command == "set":
            return _config_set(service, args)
        if command == "unset":
            return _config_unset(service, args)
        if command == "edit":
            return _config_edit(service, args)
        if command == "validate":
            return _config_validate(service, args)
        if command == "reload":
            return _config_reload(service, args)
        if command == "apply":
            return _config_apply(service, args)
    except ConfigError as exc:
        return _config_error(exc, json_mode=json_mode)
    _warn(f"unknown config command: {args.config_command}")
    return 2


# ---------------------------------------------------------------------------
# setup
# ---------------------------------------------------------------------------

def _setup(service: ConfigService, args) -> int:
    store = service.store
    exists = store.exists()
    current = store.load(create=False) if exists else default_config()
    llm = current.agent.profile()
    tty = sys.stdin.isatty()

    if exists and not args.force:
        if not tty:
            _warn(f"{store.path} exists; use --force to update it")
            return 1
        answer = input(f"config exists at {store.path}; update it? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            return 0

    provider = args.provider
    if provider is None:
        if not tty:
            _warn("--provider is required when stdin is not a TTY")
            return 1
        provider = input(f"Provider [{llm.provider}]: ").strip() or llm.provider

    model = args.model
    if model is None:
        if not tty:
            _warn("--model is required when stdin is not a TTY")
            return 1
        model = input(f"Model [{llm.model}]: ").strip() or llm.model

    if args.base_url is not None:
        base_url = args.base_url or None
    elif provider != llm.provider:
        base_url = None
    else:
        base_url = llm.base_url

    needs_base = (
        provider not in PROVIDER_DEFAULTS or provider == "openai_compatible"
    )
    if needs_base and not base_url:
        if not tty:
            _warn(f"provider {provider!r} requires --base-url")
            return 1
        base_url = input("Base URL: ").strip() or None
        if not base_url:
            _warn(f"provider {provider!r} requires a base URL")
            return 1

    key = args.api_key
    if key is None and tty:
        env_name = PROVIDER_DEFAULTS.get(provider, {}).get("api_key_env")
        hint = f" (leave empty to use ${env_name})" if env_name else " (optional)"
        try:
            key = getpass.getpass(f"API key{hint}: ")
        except (EOFError, KeyboardInterrupt):
            key = ""
    if key == "":
        key = None

    if key is not None:
        new_key = key
    elif provider != llm.provider:
        new_key = None
    else:
        new_key = llm.api_key

    new_llm = replace(
        llm,
        provider=provider,
        model=model,
        api_key=new_key,
        base_url=base_url,
    )
    profiles = dict(current.agent.profiles)
    profiles[current.agent.default_profile] = new_llm
    config = replace(
        current, agent=replace(current.agent, profiles=profiles),
    )
    store.save(config)
    effective = service.effective(strict=False)

    if args.json:
        _json_dump({
            "ok": True,
            "path": service.path(),
            "revision": effective.revision,
            "provider": provider,
            "model": model,
            "api_key": "set" if new_key else "unset",
            "issues": [issue.to_dict() for issue in effective.issues],
        })
        return 0

    print(f"wrote {store.path}")
    print(f"provider: {provider}")
    print(f"model: {model}")
    if new_key:
        print("api_key: set")
    else:
        print("api_key: not set (the provider's env var will be used if available)")
    for issue in effective.issues:
        print(_issue_line(issue))
    print("next: linteum chat -w <workspace>")
    return 0


def _run_setup(args) -> int:
    service = _build_service(args.config)
    try:
        return _setup(service, args)
    except ConfigError as exc:
        return _config_error(exc, json_mode=args.json)


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "serve":
            return asyncio.run(_serve(args))
        if args.command == "chat":
            return asyncio.run(_chat(args))
        if args.command == "sessions":
            return asyncio.run(_sessions(args))
        if args.command == "config":
            return _run_config(args)
        if args.command == "mode":
            return _run_mode(args)
        if args.command == "plugin":
            return _run_plugin(args)
        if args.command == "setup":
            return _run_setup(args)
    except KeyboardInterrupt:
        return 130
    parser.error(f"unknown command: {args.command}")
    return 2


__all__ = ["main"]
