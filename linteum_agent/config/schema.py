"""Configuration data model for ``linteum_agent``.

The config file is deliberately **semi-permanent**: it stores the LLM endpoint
and credentials, gateway limits, storage paths, logging and UI preferences.
Per-conversation values — most importantly ``workspace`` — are *not* part of
this model.  They are supplied through
:class:`~linteum_agent.config.options.SessionOptions` when a session is created
(``session.create {workspace}``), because every conversation may use a
different directory.

The persisted YAML is versioned with :data:`CONFIG_VERSION`.  This is a fresh
configuration layer: it does not read or migrate the legacy ``~/.agent`` file.

Design reference: ``test/new_event_dirvent/tmp_design_doc/config-design-v0.1.md``.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping as ABCMapping
from dataclasses import MISSING, dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, get_args, get_origin, get_type_hints

from ..bus.event import INLINE_LIMIT
from ..runtime.context import (
    ContextPolicy,
    resolve_output_reserve,
    resolve_window_tokens,
)
from ..runtime.llm.config import (
    LLMConfig,
    PROVIDER_DEFAULTS,
    validate_config as validate_llm_config,
)
from ..runtime.observability.config import LogConfig
from .paths import AGENT_DIRNAME, linteum_home

#: Current configuration schema version.  Bumped only for incompatible changes.
CONFIG_VERSION = 2

#: Default display path for the user state directory.
DEFAULT_HOME = f"~/{AGENT_DIRNAME}"

#: Default provider/model used when a config file is created.
DEFAULT_PROVIDER = "openai"
DEFAULT_MODEL = "gpt-4o-mini"

_VALUE_TRUE = frozenset({"1", "true", "yes", "on", "y"})
_VALUE_FALSE = frozenset({"0", "false", "no", "off", "n"})
_VALUE_NONE = frozenset({"", "none", "null"})

#: Explicit scalar kinds for fields whose default is ``None`` or missing.
#: ``(dataclass name, field name) -> kind``.
_FIELD_KINDS: dict[tuple[str, str], str] = {
    ("LLMConfig", "provider"): "str",
    ("LLMConfig", "model"): "str",
    ("LLMConfig", "openai_mode"): "optional_str",
    ("LLMConfig", "api_key"): "optional_str",
    ("LLMConfig", "base_url"): "optional_str",
    ("LLMConfig", "temperature"): "optional_float",
    ("LLMConfig", "top_p"): "optional_float",
    ("LLMConfig", "reasoning_effort"): "optional_str",
    ("LLMConfig", "thinking"): "optional_bool",
    ("LogConfig", "path"): "optional_str",
}


class ConfigError(ValueError):
    """Invalid config content (parse error, unknown key, bad value, conflict)."""

    def __init__(
        self,
        message: str,
        *,
        key: Optional[str] = None,
        code: str = "E_CONFIG",
        hint: str = "",
    ) -> None:
        super().__init__(message)
        self.key = key
        self.code = code
        self.hint = hint

    def to_dict(self) -> dict:
        return {"code": self.code, "key": self.key, "message": str(self), "hint": self.hint}


@dataclass(frozen=True, slots=True)
class Issue:
    """One validation finding (error or warning)."""

    key: str
    code: str
    message: str
    severity: str = "error"
    hint: str = ""

    @property
    def is_error(self) -> bool:
        return self.severity == "error"

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "code": self.code,
            "message": self.message,
            "severity": self.severity,
            "hint": self.hint,
        }


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ContextSettings:
    """Context budget / compaction policy.

    ``policy="passthrough"`` disables compaction (``ContextPolicy(max_tokens=0)``);
    ``policy="compacting"`` maps the remaining fields to a
    :class:`linteum_agent.runtime.context.ContextPolicy`.
    """

    policy: str = "passthrough"          # passthrough | compacting
    max_tokens: int = 120_000            # explicit input budget; 0 = unset
    compact_to_tokens: int = 80_000
    keep_last_messages: int = 8
    max_summary_tokens: int = 4_000

    # -- stage 1: decision ---------------------------------------------------
    window_tokens: int = 0               # 0 = resolve via profile / host hook
    trigger_ratio: float = 0.8
    output_reserve_tokens: int = 0       # 0 = profile generation limit + 1024
    safety_margin_tokens: int = 8_000

    # -- stage 2: reduction / selection -------------------------------------
    tool_output_max_tokens: int = 0      # 0 = reduction disabled
    tail_budget_tokens: int = 0          # 0 = derive 16% of the window

    # -- stage 4: summary ---------------------------------------------------
    summary_input_ratio: float = 0.7
    chunk_input_ratio: float = 0.6
    max_summary_chunks: int = 16
    allow_fallback: bool = True
    summary_profile: str = ""


@dataclass(frozen=True, slots=True)
class ToolSettings:
    """Tool execution policy.  ``workspace`` is intentionally absent."""

    approval: str = "ask"                # ask | allow | deny
    #: Tools that execute immediately even when ``approval`` is ``ask``
    #: (``approval == "deny"`` still refuses them).
    auto_approve: tuple[str, ...] = ()
    bash_timeout: float = 30.0


@dataclass(frozen=True, slots=True)
class ImageSettings:
    """Phase-1 image input policy (tool ``read_image``)."""

    enabled: bool = False
    max_bytes: int = 4 * 1024 * 1024
    max_pixels: int = 16_777_216
    max_side: int = 8192
    max_images_per_tool_result: int = 8
    max_images_per_user_message: int = 8
    max_user_message_image_bytes: int = 16 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class SkillsSettings:
    """Third-party skill discovery and progressive-disclosure limits.

    ``system_dirs`` is the user-level root (resolved through ``linteum_home()``
    so ``LINTEUM_HOME`` is honoured); ``project_dir`` is relative to the
    session workspace; ``extra_dirs`` are host-configured trusted roots.
    """

    enabled: bool = True
    allow_project: bool = True
    system_dirs: tuple[str, ...] = field(
        default_factory=lambda: (str(linteum_home() / "skills"),)
    )
    project_dir: str = ".linteum/skills"
    extra_dirs: tuple[str, ...] = ()
    max_index_bytes: int = 8 * 1024
    max_result_bytes: int = 7 * 1024
    max_skill_bytes: int = 256 * 1024
    max_resource_bytes: int = 1024 * 1024
    max_resources_per_skill: int = 64
    max_skills: int = 256
    max_catalog_bytes: int = 16 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class SubagentSettings:
    """Host-owned execution boundary for delegated child sessions (§9.1).

    ``enabled`` defaults to ``False``: a root session only sees the reserved
    ``spawn_subagent`` tool schema when the host explicitly opts in.  The
    model may narrow ``tools`` / ``model_profile`` / ``timeout_ms`` but never
    widen them; an out-of-allowlist request fails instead of degrading.
    """

    enabled: bool = False
    tool_name: str = "spawn_subagent"
    max_depth: int = 1
    max_concurrent_per_session: int = 4
    max_queued_per_session: int = 32
    default_timeout_ms: int = 30 * 60 * 1000
    max_timeout_ms: int = 60 * 60 * 1000
    cancel_grace_ms: int = 5_000
    max_prompt_bytes: int = 16 * 1024
    max_summary_bytes: int = 7 * 1024
    progress_interval_ms: int = 1_000
    default_tools: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()
    default_model_profile: str = "default"
    allowed_model_profiles: tuple[str, ...] = ()
    approval_policy: str = "allow"       # allow | deny | inherit
    inherit_skills: bool = True
    max_tokens: int = 0
    max_usd: float = 0.0
    max_rounds: int = 0
    max_wall_ms: int = 0
    #: When true, every ``spawn_subagent`` call is routed to the background
    #: manager instead of entering ``pending_subagents``.  The configured tool
    #: must also appear in ``agent.background.allow`` (validated at assembly).
    force_background: bool = False


@dataclass(frozen=True, slots=True)
class BackgroundSettings:
    """Async ReAct / background task policy (async React design v0.1 §14.1).

    ``allow`` is the *authorization boundary*: it is the only place a host opts
    a tool (or the configured subagent tool) into ``start(tool, args)``.  An
    empty tuple means no background task is ever accepted, and enabling
    subagents alone does not grant background subagent execution.
    """

    enabled: bool = False
    auto_continue: bool = True
    allow: tuple[str, ...] = ("bash",)
    max_running_per_session: int = 4
    max_running_total: int = 8
    max_queued_per_session: int = 8
    max_terminal_tasks: int = 32
    default_timeout_s: float = 3600.0
    max_timeout_s: float = 86400.0
    stop_grace_ms: int = 2000
    cancel_on_interrupt: bool = False
    max_output_bytes: int = 1_048_576


@dataclass(frozen=True, slots=True)
class SteeringSettings:
    """Turn-boundary steering / foreground-call adoption (design v0.1 §9.1).

    When enabled, a ``user.message`` arriving while a turn is in flight makes
    the Agent adopt cancellable foreground calls into background tasks so the
    turn can close at its boundary instead of waiting for a long tool.  It does
    **not** expose ``start`` to the model; that stays behind
    :attr:`BackgroundSettings.enabled`.
    """

    enabled: bool = True


@dataclass(frozen=True, slots=True)
class BudgetSettings:
    """Session budget limits (0 = unlimited)."""

    tokens: int = 0
    usd: float = 0.0
    wall_ms: int = 0
    rounds: int = 0


@dataclass(frozen=True, slots=True)
class SessionSettings:
    """Defaults for newly created sessions."""

    input_policy: str = "steer"          # queue | steer | interrupt | reject
    idle_ttl_ms: int = 1_800_000


@dataclass(frozen=True, slots=True)
class ModeSettings:
    """Mode binding policy (semi-permanent).

    Mode sources are builtin + enabled plugins only; there are deliberately no
    user/project/extra directories (design §6.2).
    """

    #: Name used when ``session.create`` omits ``mode``.
    default: str = "standard"
    #: Maximum bytes per mode file (frontmatter + body).
    max_mode_bytes: int = 64 * 1024
    #: Maximum admitted plugin modes (built-ins excluded).
    max_modes: int = 128


@dataclass(frozen=True, slots=True)
class PluginSettings:
    """Third-party capability plugins (plugin-design §10.1).

    ``allow`` is the explicit authorization boundary: an empty tuple means
    "discover for diagnostics, but import no plugin code".  Every value takes
    effect on restart (``apply_scope = restart``).
    """

    enabled: bool = True
    #: Container directories; each immediate child may be a plugin root.
    dirs: tuple[str, ...] = field(
        default_factory=lambda: (str(linteum_home() / "plugins"),)
    )
    #: Explicit allowlist of plugin ids.  Empty = load no third-party code.
    allow: tuple[str, ...] = ()
    max_plugins: int = 64
    max_tools_per_plugin: int = 64
    max_manifest_bytes: int = 64 * 1024
    load_timeout_ms: int = 10_000
    drain_grace_ms: int = 5_000
    unload_timeout_ms: int = 5_000
    #: Per-plugin file config (plugin id -> JSON values, design v0.4 §4.2).
    #: File-level only: these maps deliberately have no ``LINTEUM_*`` override.
    config: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Per-plugin secret name -> ``env:VAR`` source (design v0.4 §4.2).
    secrets: dict[str, dict[str, str]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class InstructionSettings:
    """Workspace instruction (AGENTS.md / CLAUDE.md) baseline loading."""

    enabled: bool = True
    max_bytes: int = 64 * 1024
    max_source_bytes: int = 1024 * 1024
    project_root_markers: tuple[str, ...] = (".git",)
    instruction_file_candidates: tuple[str, ...] = ("AGENTS.md", "CLAUDE.md")
    local_instruction_file_candidates: tuple[str, ...] = (
        "AGENTS.local.md",
        "CLAUDE.local.md",
    )


@dataclass(frozen=True, slots=True)
class AgentSettings:
    """Everything that shapes an Agent, except the per-session workspace.

    ``profiles`` is the only LLM configuration surface.  ``default_profile``
    names the profile used by sessions that did not choose one explicitly; it
    must be a key of ``profiles`` (``"default"`` is an ordinary name, not a
    reserved alias).  ``fallbacks`` is an ordered list of extra provider/model
    candidates tried after the selected profile fails, using the runtime
    router's alias chain.

    A provider name is the protocol kind, not a single service: profiles and
    fallbacks may share it while pointing at different endpoints, credentials
    and request defaults.  Each entry owns its adapter (Task 11).
    """

    default_profile: str = "default"
    profiles: dict[str, LLMConfig] = field(
        default_factory=lambda: {
            "default": LLMConfig(
                provider=DEFAULT_PROVIDER, model=DEFAULT_MODEL,
            ),
        }
    )
    fallbacks: tuple[LLMConfig, ...] = ()
    context: ContextSettings = field(default_factory=ContextSettings)
    instructions: InstructionSettings = field(default_factory=InstructionSettings)
    tools: ToolSettings = field(default_factory=ToolSettings)
    images: ImageSettings = field(default_factory=ImageSettings)
    skills: SkillsSettings = field(default_factory=SkillsSettings)
    subagents: SubagentSettings = field(default_factory=SubagentSettings)
    background: BackgroundSettings = field(default_factory=BackgroundSettings)
    steering: SteeringSettings = field(default_factory=SteeringSettings)
    budget: BudgetSettings = field(default_factory=BudgetSettings)
    session: SessionSettings = field(default_factory=SessionSettings)
    modes: ModeSettings = field(default_factory=ModeSettings)
    plugins: PluginSettings = field(default_factory=PluginSettings)

    def profile(self, name: Optional[str] = None) -> LLMConfig:
        """Resolve a profile name from :attr:`profiles` (no reserved alias)."""
        key = name or self.default_profile
        try:
            return self.profiles[key]
        except KeyError as exc:
            raise ConfigError(
                f"unknown model profile {key!r}",
                key="agent.profiles",
                code="E_CONFIG_PROFILE_NOT_FOUND",
                hint=f"available profiles: {', '.join(self.profile_names())}",
            ) from exc

    def profile_names(self) -> tuple[str, ...]:
        return tuple(sorted(self.profiles))

    def route_chain(self, name: Optional[str] = None) -> tuple[LLMConfig, ...]:
        """The selected profile followed by the global fallbacks."""
        return (self.profile(name), *self.fallbacks)


@dataclass(frozen=True, slots=True)
class WebSocketSettings:
    host: str = "127.0.0.1"
    port: int = 8765


@dataclass(frozen=True, slots=True)
class GatewayLimits:
    client_queue_frames: int = 1_024
    client_queue_bytes: int = 1_048_576
    max_command_bytes: int = 262_144
    max_frame_bytes: int = 1_048_576


@dataclass(frozen=True, slots=True)
class DeltaSettings:
    coalesce_window_ms: int = 50


@dataclass(frozen=True, slots=True)
class HistorySettings:
    page_size: int = 100
    max_page_bytes: int = 1_048_576


@dataclass(frozen=True, slots=True)
class BackpressureSettings:
    drop_ephemeral: bool = True
    ephemeral_high_watermark: float = 0.75


@dataclass(frozen=True, slots=True)
class GatewayPluginsSettings:
    """Client-side plugin management (plugin-design §10.5 / §11.5.8).

    ``manage`` is a local trust switch: when false (the default), the gateway
    rejects ``plugin.enable`` / ``plugin.disable`` and the TUI stays read-only.
    Captured at gateway startup, so changing it requires a restart.
    """

    manage: bool = False


@dataclass(frozen=True, slots=True)
class GatewayConfigSettings:
    """Client-side configuration management (web-config design §5.4).

    ``manage`` is a local trust switch: when false (the default), the gateway
    rejects ``config.set`` / ``config.unset``.  Captured at gateway startup,
    so changing it requires a restart.
    """

    manage: bool = False


@dataclass(frozen=True, slots=True)
class GatewaySettings:
    transport: str = "auto"              # auto | inproc | stdio | websocket
    websocket: WebSocketSettings = field(default_factory=WebSocketSettings)
    limits: GatewayLimits = field(default_factory=GatewayLimits)
    delta: DeltaSettings = field(default_factory=DeltaSettings)
    history: HistorySettings = field(default_factory=HistorySettings)
    backpressure: BackpressureSettings = field(default_factory=BackpressureSettings)
    plugins: GatewayPluginsSettings = field(default_factory=GatewayPluginsSettings)
    config: GatewayConfigSettings = field(default_factory=GatewayConfigSettings)


@dataclass(frozen=True, slots=True)
class CheckpointSettings:
    keep: int = 3
    every_n_events: int = 500


@dataclass(frozen=True, slots=True)
class StorageSettings:
    state_db: str = field(
        default_factory=lambda: str(linteum_home() / "state.db")
    )
    artifacts: str = field(
        default_factory=lambda: str(linteum_home() / "artifacts")
    )
    checkpoints: CheckpointSettings = field(default_factory=CheckpointSettings)


@dataclass(frozen=True, slots=True)
class UiSettings:
    language: str = "zh-CN"
    theme: str = "auto"                  # auto | light | dark
    show_reasoning: bool = True


@dataclass(frozen=True, slots=True)
class AppConfig:
    """The persisted, semi-permanent configuration."""

    version: int = CONFIG_VERSION
    agent: AgentSettings = field(default_factory=AgentSettings)
    gateway: GatewaySettings = field(default_factory=GatewaySettings)
    storage: StorageSettings = field(default_factory=StorageSettings)
    logging: LogConfig = field(
        default_factory=lambda: LogConfig(dir=str(linteum_home() / "logs"))
    )
    ui: UiSettings = field(default_factory=UiSettings)
    #: Unknown top-level keys preserved across read/write (forward compatibility).
    extra: dict = field(default_factory=dict, compare=False, repr=False)


# ---------------------------------------------------------------------------
# (de)serialization
# ---------------------------------------------------------------------------


def _default_sample(f) -> Any:
    if f.default is not MISSING:
        return f.default
    if f.default_factory is not MISSING:  # type: ignore[comparison-overlap]
        return f.default_factory()  # type: ignore[misc]
    return None


def _kind_for(cls: type, f, default: Any) -> str:
    override = _FIELD_KINDS.get((cls.__name__, f.name))
    if override is not None:
        return override
    if isinstance(default, bool):
        return "bool"
    if isinstance(default, int):
        return "int"
    if isinstance(default, float):
        return "float"
    if isinstance(default, str):
        return "str"
    if default is None:
        return "optional_str"
    return "any"


def _coerce(value: Any, kind: str, key: str) -> Any:
    """Coerce a YAML/env value into the field's scalar kind."""
    if kind == "any":
        return value
    if kind == "str":
        if value is None or isinstance(value, bool):
            raise ConfigError(f"{key} must be a string", key=key, code="E_CONFIG_TYPE")
        return str(value)
    if kind == "optional_str":
        if value is None:
            return None
        text = str(value)
        return text if text != "" else None
    if kind in ("int", "optional_int"):
        if value is None and kind == "optional_int":
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ConfigError(f"{key} must be an integer", key=key, code="E_CONFIG_TYPE")
        try:
            number = int(value)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"{key} must be an integer", key=key,
                              code="E_CONFIG_TYPE") from exc
        return number
    if kind in ("float", "optional_float"):
        if value is None and kind == "optional_float":
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise ConfigError(f"{key} must be a number", key=key, code="E_CONFIG_TYPE")
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"{key} must be a number", key=key,
                              code="E_CONFIG_TYPE") from exc
        if not math.isfinite(number):
            raise ConfigError(f"{key} must be finite", key=key, code="E_CONFIG_RANGE")
        return number
    if kind in ("bool", "optional_bool"):
        if value is None:
            if kind == "optional_bool":
                return None
            raise ConfigError(f"{key} must be a boolean", key=key, code="E_CONFIG_TYPE")
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if kind == "optional_bool" and text in _VALUE_NONE:
            return None
        if text in _VALUE_TRUE:
            return True
        if text in _VALUE_FALSE:
            return False
        raise ConfigError(f"{key} must be a boolean, got {value!r}",
                          key=key, code="E_CONFIG_TYPE")
    return value


def _hints(cls: type) -> dict:
    try:
        return get_type_hints(cls)
    except Exception:  # noqa: BLE001 - fall back to default-value inspection
        return {}


def _is_composite(annotation: Any) -> bool:
    origin = get_origin(annotation)
    return origin in (dict, list, tuple) or origin is ABCMapping


def _build_element(annotation: Any, value: Any, key: str) -> Any:
    if annotation is Any:
        return value
    if is_dataclass(annotation) and isinstance(annotation, type):
        return _build_dataclass(annotation, value, key)
    if annotation is bool:
        return _coerce(value, "bool", key)
    if annotation is int:
        return _coerce(value, "int", key)
    if annotation is float:
        return _coerce(value, "float", key)
    if annotation is str:
        return _coerce(value, "str", key)
    args = get_args(annotation)
    if type(None) in args:
        inner = next((item for item in args if item is not type(None)), None)
        if inner is bool:
            return _coerce(value, "optional_bool", key)
        if inner is int:
            return _coerce(value, "optional_int", key)
        if inner is float:
            return _coerce(value, "optional_float", key)
        if inner is str:
            return _coerce(value, "optional_str", key)
    return value


def _build_composite(annotation: Any, value: Any, key: str) -> Any:
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is dict or origin is ABCMapping:
        if not isinstance(value, Mapping):
            raise ConfigError(f"{key} must be a mapping", key=key, code="E_CONFIG_TYPE")
        element = args[1] if len(args) >= 2 else Any
        return {
            str(name): _build_element(element, item, f"{key}.{name}")
            for name, item in value.items()
        }
    if origin in (list, tuple):
        if not isinstance(value, (list, tuple)):
            raise ConfigError(f"{key} must be a list", key=key, code="E_CONFIG_TYPE")
        element = args[0] if args else Any
        return tuple(
            _build_element(element, item, f"{key}[{index}]")
            for index, item in enumerate(value)
        )
    return value


def _build_dataclass(cls: type, raw: Any, path: str):
    """Build ``cls`` from a mapping, validating keys and scalar types."""
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise ConfigError(f"{path or cls.__name__} must be a mapping",
                          key=path, code="E_CONFIG_TYPE")
    known = {f.name for f in fields(cls)}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(
            f"unknown config key(s) under {path or cls.__name__}: {', '.join(unknown)}",
            key=path, code="E_CONFIG_UNKNOWN",
        )

    hints = _hints(cls)
    kwargs: dict[str, Any] = {}
    for f in fields(cls):
        key = f"{path}.{f.name}" if path else f.name
        if f.name not in raw:
            if f.default is not MISSING:
                kwargs[f.name] = f.default
                continue
            if f.default_factory is not MISSING:  # type: ignore[comparison-overlap]
                kwargs[f.name] = f.default_factory()  # type: ignore[misc]
                continue
            # Required field (LLMConfig.provider/model): pass None and let
            # validation surface a precise issue instead of a TypeError.
            kwargs[f.name] = None
            continue

        value = raw[f.name]
        annotation = hints.get(f.name)
        if annotation is not None and _is_composite(annotation):
            kwargs[f.name] = _build_composite(annotation, value, key)
            continue
        if annotation is not None and is_dataclass(annotation) and isinstance(annotation, type):
            kwargs[f.name] = _build_dataclass(annotation, value, key)
            continue

        # Fallback for unresolved hints: inspect the default value.
        sample = _default_sample(f)
        if f.default_factory is not MISSING:  # type: ignore[comparison-overlap]
            produced = f.default_factory()  # type: ignore[misc]
            if is_dataclass(produced) and not isinstance(produced, type):
                kwargs[f.name] = _build_dataclass(type(produced), value, key)
                continue
            sample = produced
        kwargs[f.name] = _coerce(value, _kind_for(cls, f, sample), key)
    return cls(**kwargs)


def app_from_dict(raw: Mapping[str, Any]) -> AppConfig:
    """Parse a YAML/JSON mapping into :class:`AppConfig` (v1 auto-migrates)."""
    if not isinstance(raw, Mapping):
        raise ConfigError("config root must be a mapping", key="", code="E_CONFIG_PARSE")
    # Imported lazily: migrations imports this module for its error type and
    # the version/default constants.
    from .migrations import migrate_config

    raw, _migrated = migrate_config(raw)
    data = dict(raw)

    version = data.pop("version", CONFIG_VERSION)
    if isinstance(version, bool) or not isinstance(version, int):
        raise ConfigError("config version must be an integer", key="version",
                          code="E_CONFIG_VERSION")
    if version != CONFIG_VERSION:
        raise ConfigError(
            f"unsupported config version {version}; expected {CONFIG_VERSION}",
            key="version", code="E_CONFIG_VERSION",
            hint=f"delete the file or rewrite it with version: {CONFIG_VERSION}",
        )

    known_top = {"version", "agent", "gateway", "storage", "logging", "ui"}
    # Clear errors for the two most likely mistakes: the removed legacy layout
    # and putting the per-conversation workspace into the global config.
    if "llm" in data or "llms" in data:
        key = "llm" if "llm" in data else "llms"
        raise ConfigError(
            f"legacy top-level {key!r} is not supported; use agent.profiles",
            key=key, code="E_CONFIG_LEGACY",
            hint="run `linteum config init --force` to write the new layout",
        )
    if "workspace" in data:
        raise ConfigError(
            "workspace is a per-session option, not a config key; "
            "pass it to session.create {workspace}",
            key="workspace", code="E_CONFIG_WORKSPACE",
        )
    extra = {key: value for key, value in data.items() if key not in known_top}
    sections = {key: value for key, value in data.items() if key in known_top}

    return AppConfig(
        version=version,
        agent=_build_dataclass(AgentSettings, sections.get("agent"), "agent"),
        gateway=_build_dataclass(GatewaySettings, sections.get("gateway"), "gateway"),
        storage=_build_dataclass(StorageSettings, sections.get("storage"), "storage"),
        logging=_build_dataclass(LogConfig, sections.get("logging"), "logging"),
        ui=_build_dataclass(UiSettings, sections.get("ui"), "ui"),
        extra=extra,
    )


def _to_dict(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _to_dict(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, tuple):
        return [_to_dict(item) for item in value]
    if isinstance(value, list):
        return [_to_dict(item) for item in value]
    if isinstance(value, Mapping):
        return {str(key): _to_dict(item) for key, item in value.items()}
    return value


def app_to_dict(config: AppConfig) -> dict:
    """Serialize :class:`AppConfig` into a plain YAML-friendly mapping."""
    data = {
        "version": config.version,
        "agent": _to_dict(config.agent),
        "gateway": _to_dict(config.gateway),
        "storage": _to_dict(config.storage),
        "logging": _to_dict(config.logging),
        "ui": _to_dict(config.ui),
    }
    for key, value in config.extra.items():
        data.setdefault(key, _to_dict(value))
    return data


def default_config() -> AppConfig:
    return AppConfig()


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _issue(issues: list[Issue], key: str, code: str, message: str,
           *, severity: str = "error", hint: str = "") -> None:
    issues.append(Issue(key=key, code=code, message=message,
                        severity=severity, hint=hint))


_PROFILE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_MODE_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_PLUGIN_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
#: Plugin secrets are only injected through an environment variable (§4.2).
_PLUGIN_SECRET_REF = re.compile(r"^env:[A-Za-z_][A-Za-z0-9_]*$")


def _check_llm(issues: list[Issue], key: str, llm: LLMConfig, *,
               effective: bool = False) -> None:
    try:
        validate_llm_config(llm)
    except ValueError as exc:
        _issue(issues, key, "E_CONFIG_LLM", str(exc))
    if llm.provider not in PROVIDER_DEFAULTS and not llm.resolved_base_url():
        _issue(issues, f"{key}.provider", "E_CONFIG_PROVIDER",
               f"unknown provider {llm.provider!r} requires {key}.base_url")
    if llm.timeout is not None and llm.timeout <= 0:
        _issue(issues, f"{key}.timeout", "E_CONFIG_RANGE", "timeout must be > 0")
    if llm.max_tokens <= 0:
        _issue(issues, f"{key}.max_tokens", "E_CONFIG_RANGE", "max_tokens must be > 0")
    if llm.context_window < 0:
        _issue(issues, f"{key}.context_window", "E_CONFIG_RANGE",
               "context_window must be >= 0")
    if llm.temperature is not None and not 0.0 <= llm.temperature <= 2.0:
        _issue(issues, f"{key}.temperature", "E_CONFIG_RANGE",
               "temperature must be within [0, 2]")
    if llm.top_p is not None and not 0.0 <= llm.top_p <= 1.0:
        _issue(issues, f"{key}.top_p", "E_CONFIG_RANGE", "top_p must be within [0, 1]")
    if effective and not llm.resolved_api_key():
        _issue(
            issues, f"{key}.api_key", "E_CONFIG_NO_API_KEY",
            f"no API key configured for {key}",
            severity="warning",
            hint="set the key, use ${ENV_VAR}, or export the provider's default key variable",
        )


def validate_config(
    config: AppConfig,
    *,
    effective: bool = False,
    window_resolver=None,
) -> list[Issue]:
    """Return all validation findings (errors and warnings)."""
    issues: list[Issue] = []

    if config.version != CONFIG_VERSION:
        _issue(issues, "version", "E_CONFIG_VERSION",
               f"unsupported config version {config.version}")

    # -- agent profiles + fallbacks -------------------------------------
    agent = config.agent
    if not agent.profiles:
        _issue(issues, "agent.profiles", "E_CONFIG_PROFILES_EMPTY",
               "at least one LLM profile is required",
               hint="define agent.profiles.<name> and point "
                    "agent.default_profile at it")

    if not _PROFILE_NAME.match(agent.default_profile):
        _issue(issues, "agent.default_profile", "E_CONFIG_PROFILE_NAME",
               f"invalid default profile name {agent.default_profile!r}")
    elif agent.default_profile not in agent.profiles:
        _issue(issues, "agent.default_profile", "E_CONFIG_PROFILE_NOT_FOUND",
               f"default profile {agent.default_profile!r} is not defined",
               hint=f"available profiles: {', '.join(agent.profile_names())}")

    for name, profile in agent.profiles.items():
        profile_key = f"agent.profiles.{name}"
        if not _PROFILE_NAME.match(name):
            _issue(issues, profile_key, "E_CONFIG_PROFILE_NAME",
                   f"invalid profile name {name!r}",
                   hint="use 1-64 characters from [A-Za-z0-9._-]")
        _check_llm(issues, profile_key, profile, effective=effective)

    for index, fallback in enumerate(agent.fallbacks):
        _check_llm(issues, f"agent.fallbacks.{index}", fallback, effective=effective)

    # A provider name is the protocol kind, not a single service: profiles and
    # fallbacks may share it while using different endpoints, credentials and
    # request defaults; each entry gets its own adapter (Task 11).

    # -- agent.context --------------------------------------------------
    # The schema reports friendly findings; ContextPolicy.__post_init__ is the
    # authoritative validator (spec §18 #5).  Both must agree.
    ctx = config.agent.context
    if ctx.policy not in ("passthrough", "compacting"):
        _issue(issues, "agent.context.policy", "E_CONFIG_ENUM",
               f"unknown context policy {ctx.policy!r}")
    if ctx.max_tokens < 0:
        _issue(issues, "agent.context.max_tokens", "E_CONFIG_RANGE", "must be >= 0")
    if ctx.window_tokens < 0:
        _issue(issues, "agent.context.window_tokens", "E_CONFIG_RANGE", "must be >= 0")
    if not 0 < ctx.trigger_ratio <= 1:
        _issue(issues, "agent.context.trigger_ratio", "E_CONFIG_RANGE",
               "must be within (0, 1]")
    if ctx.output_reserve_tokens < 0:
        _issue(issues, "agent.context.output_reserve_tokens", "E_CONFIG_RANGE",
               "must be >= 0")
    if ctx.safety_margin_tokens < 0:
        _issue(issues, "agent.context.safety_margin_tokens", "E_CONFIG_RANGE",
               "must be >= 0")
    if ctx.compact_to_tokens < 0:
        _issue(issues, "agent.context.compact_to_tokens", "E_CONFIG_RANGE", "must be >= 0")
    if ctx.keep_last_messages < 0:
        _issue(issues, "agent.context.keep_last_messages", "E_CONFIG_RANGE", "must be >= 0")
    if ctx.max_summary_tokens < 1:
        _issue(issues, "agent.context.max_summary_tokens", "E_CONFIG_RANGE", "must be >= 1")
    if ctx.tool_output_max_tokens and ctx.tool_output_max_tokens < 256:
        _issue(issues, "agent.context.tool_output_max_tokens", "E_CONFIG_RANGE",
               "must be 0 or >= 256")
    if ctx.tail_budget_tokens < 0:
        _issue(issues, "agent.context.tail_budget_tokens", "E_CONFIG_RANGE", "must be >= 0")
    if not 0 < ctx.summary_input_ratio <= 1:
        _issue(issues, "agent.context.summary_input_ratio", "E_CONFIG_RANGE",
               "must be within (0, 1]")
    if not 0 < ctx.chunk_input_ratio <= 1:
        _issue(issues, "agent.context.chunk_input_ratio", "E_CONFIG_RANGE",
               "must be within (0, 1]")
    if ctx.max_summary_chunks < 1:
        _issue(issues, "agent.context.max_summary_chunks", "E_CONFIG_RANGE", "must be >= 1")

    profile = agent.profiles.get(agent.default_profile)
    window_tokens = resolve_window_tokens(
        ctx.window_tokens,
        profile.context_window if profile is not None else 0,
        resolver=window_resolver,
        provider=profile.provider if profile is not None else "",
        model=profile.model if profile is not None else "",
    )
    output_reserve = resolve_output_reserve(
        ctx.output_reserve_tokens,
        window_tokens,
        profile.max_tokens if profile is not None else 0,
    )
    if window_tokens > 0 and output_reserve >= window_tokens:
        _issue(issues, "agent.context.output_reserve_tokens", "E_CONFIG_RANGE",
               "resolved output reserve must be < the resolved window_tokens")

    # Cross-field relations are validated by constructing the authoritative
    # value object; the schema only maps its ValueError to a friendly key
    # (spec §18 #5).  Scalar findings above keep their per-field keys.
    scalar_ok = (
        ctx.max_tokens >= 0
        and ctx.window_tokens >= 0
        and 0 < ctx.trigger_ratio <= 1
        and ctx.output_reserve_tokens >= 0
        and ctx.safety_margin_tokens >= 0
        and ctx.compact_to_tokens >= 0
        and ctx.max_summary_tokens >= 1
        and (ctx.tool_output_max_tokens == 0 or ctx.tool_output_max_tokens >= 256)
        and ctx.tail_budget_tokens >= 0
        and 0 < ctx.summary_input_ratio <= 1
        and 0 < ctx.chunk_input_ratio <= 1
        and ctx.max_summary_chunks >= 1
    )
    if ctx.policy == "compacting":
        if window_tokens <= 0 and ctx.max_tokens <= 0:
            _issue(issues, "agent.context", "E_CONFIG",
                   "compacting policy requires window_tokens or max_tokens > 0")
        elif scalar_ok and not (
            window_tokens > 0 and output_reserve >= window_tokens
        ):
            try:
                ContextPolicy(
                    max_tokens=ctx.max_tokens,
                    compact_to_tokens=ctx.compact_to_tokens,
                    keep_last_messages=ctx.keep_last_messages,
                    max_summary_tokens=ctx.max_summary_tokens,
                    window_tokens=window_tokens,
                    trigger_ratio=ctx.trigger_ratio,
                    output_reserve_tokens=output_reserve,
                    safety_margin_tokens=ctx.safety_margin_tokens,
                    tail_budget_tokens=ctx.tail_budget_tokens,
                    tool_output_max_tokens=ctx.tool_output_max_tokens,
                    summary_input_ratio=ctx.summary_input_ratio,
                    chunk_input_ratio=ctx.chunk_input_ratio,
                    max_summary_chunks=ctx.max_summary_chunks,
                    allow_fallback=ctx.allow_fallback,
                )
            except ValueError as exc:
                text = str(exc)
                key = "agent.context"
                for name in (
                    "max_summary_tokens", "compact_to_tokens", "trigger_ratio",
                    "output_reserve_tokens", "safety_margin_tokens",
                ):
                    if name in text:
                        key = f"agent.context.{name}"
                        break
                _issue(issues, key, "E_CONFIG_RANGE", text)

    # -- agent.instructions ---------------------------------------------
    instructions = agent.instructions
    if not 0 < instructions.max_bytes <= 64 * 1024:
        _issue(issues, "agent.instructions.max_bytes", "E_CONFIG_RANGE",
               "must be within (0, 65536]")
    if instructions.max_source_bytes <= 0:
        _issue(issues, "agent.instructions.max_source_bytes", "E_CONFIG_RANGE",
               "must be > 0")
    for field_name in (
        "instruction_file_candidates",
        "local_instruction_file_candidates",
    ):
        for index, name in enumerate(getattr(instructions, field_name)):
            if (
                not isinstance(name, str)
                or not name.strip()
                or "/" in name
                or "\\" in name
                or name in (".", "..")
            ):
                _issue(
                    issues,
                    f"agent.instructions.{field_name}",
                    "E_CONFIG_RANGE",
                    f"entry {index} must be a file name without path separators",
                )
    for index, marker in enumerate(instructions.project_root_markers):
        if (
            not isinstance(marker, str)
            or not marker.strip()
            or "/" in marker
            or "\\" in marker
        ):
            _issue(
                issues,
                "agent.instructions.project_root_markers",
                "E_CONFIG_RANGE",
                f"entry {index} must be a non-empty name without path separators",
            )

    # -- agent.tools ----------------------------------------------------
    if config.agent.tools.approval not in ("ask", "allow", "deny"):
        _issue(issues, "agent.tools.approval", "E_CONFIG_ENUM",
               f"unknown approval policy {config.agent.tools.approval!r}")
    for index, name in enumerate(config.agent.tools.auto_approve):
        if not isinstance(name, str) or not name.strip():
            _issue(issues, f"agent.tools.auto_approve.{index}", "E_CONFIG_RANGE",
                   "must be a non-empty string")
    if config.agent.tools.bash_timeout <= 0:
        _issue(issues, "agent.tools.bash_timeout", "E_CONFIG_RANGE", "must be > 0")

    # -- agent.images ---------------------------------------------------
    images = config.agent.images
    for name in (
        "max_bytes", "max_pixels", "max_side", "max_images_per_tool_result",
        "max_images_per_user_message", "max_user_message_image_bytes",
    ):
        value = getattr(images, name)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            _issue(issues, f"agent.images.{name}", "E_CONFIG_RANGE", "must be > 0")

    # -- agent.skills ---------------------------------------------------
    skills = config.agent.skills
    for name in (
        "max_index_bytes", "max_result_bytes", "max_skill_bytes",
        "max_resource_bytes", "max_resources_per_skill", "max_skills",
        "max_catalog_bytes",
    ):
        if getattr(skills, name) <= 0:
            _issue(issues, f"agent.skills.{name}", "E_CONFIG_RANGE", "must be > 0")
    if skills.max_index_bytes < 512:
        _issue(issues, "agent.skills.max_index_bytes", "E_CONFIG_RANGE",
               "must be >= 512 so the fixed index header can fit")
    if skills.max_result_bytes + 512 >= 8192:
        _issue(issues, "agent.skills.max_result_bytes", "E_CONFIG_RANGE",
               "must be < 7680 (ToolRuntime externalises output above 8 KiB)")
    project_dir = Path(skills.project_dir)
    if (not skills.project_dir or project_dir.is_absolute()
            or ".." in project_dir.parts):
        _issue(issues, "agent.skills.project_dir", "E_CONFIG_RANGE",
               "must be a relative path without '..'")
    for name in ("system_dirs", "extra_dirs"):
        for index, path in enumerate(getattr(skills, name)):
            if not isinstance(path, str) or not path.strip():
                _issue(issues, f"agent.skills.{name}.{index}", "E_CONFIG_RANGE",
                       "must be a non-empty string")

    # -- agent.subagents ------------------------------------------------
    subagents = config.agent.subagents
    if subagents.max_depth < 1:
        _issue(issues, "agent.subagents.max_depth", "E_CONFIG_RANGE", "must be >= 1")
    if subagents.max_concurrent_per_session < 1:
        _issue(issues, "agent.subagents.max_concurrent_per_session",
               "E_CONFIG_RANGE", "must be >= 1")
    if subagents.max_queued_per_session < 0:
        _issue(issues, "agent.subagents.max_queued_per_session",
               "E_CONFIG_RANGE", "must be >= 0")
    if subagents.default_timeout_ms <= 0:
        _issue(issues, "agent.subagents.default_timeout_ms",
               "E_CONFIG_RANGE", "must be > 0")
    if subagents.max_timeout_ms <= 0:
        _issue(issues, "agent.subagents.max_timeout_ms",
               "E_CONFIG_RANGE", "must be > 0")
    elif subagents.default_timeout_ms > subagents.max_timeout_ms:
        _issue(issues, "agent.subagents.default_timeout_ms", "E_CONFIG_RANGE",
               "must be <= max_timeout_ms")
    if subagents.cancel_grace_ms < 0:
        _issue(issues, "agent.subagents.cancel_grace_ms",
               "E_CONFIG_RANGE", "must be >= 0")
    if subagents.progress_interval_ms < 0:
        _issue(issues, "agent.subagents.progress_interval_ms",
               "E_CONFIG_RANGE", "must be >= 0")
    if subagents.max_prompt_bytes <= 0:
        _issue(issues, "agent.subagents.max_prompt_bytes",
               "E_CONFIG_RANGE", "must be > 0")
    elif subagents.max_prompt_bytes + 4096 > INLINE_LIMIT:
        _issue(issues, "agent.subagents.max_prompt_bytes", "E_CONFIG_RANGE",
               "must leave 4 KiB of inline headroom below INLINE_LIMIT")
    if subagents.max_summary_bytes <= 0 or subagents.max_summary_bytes >= INLINE_LIMIT:
        _issue(issues, "agent.subagents.max_summary_bytes", "E_CONFIG_RANGE",
               f"must be within (0, {INLINE_LIMIT})")
    if not isinstance(subagents.tool_name, str) or not subagents.tool_name.strip():
        _issue(issues, "agent.subagents.tool_name", "E_CONFIG_RANGE",
               "must be a non-empty string")
    if subagents.approval_policy not in ("allow", "deny", "inherit"):
        _issue(issues, "agent.subagents.approval_policy", "E_CONFIG_ENUM",
               f"unknown approval policy {subagents.approval_policy!r}")
    profile_names = agent.profile_names()
    if subagents.default_model_profile not in profile_names:
        _issue(issues, "agent.subagents.default_model_profile",
               "E_CONFIG_PROFILE_NOT_FOUND",
               f"profile {subagents.default_model_profile!r} is not defined",
               hint=f"available profiles: {', '.join(profile_names)}")
    for index, profile in enumerate(subagents.allowed_model_profiles):
        if profile not in profile_names:
            _issue(issues, f"agent.subagents.allowed_model_profiles.{index}",
                   "E_CONFIG_PROFILE_NOT_FOUND",
                   f"profile {profile!r} is not defined",
                   hint=f"available profiles: {', '.join(profile_names)}")
    if subagents.force_background and subagents.enabled \
            and subagents.tool_name not in config.agent.background.allow:
        _issue(
            issues,
            "agent.subagents.force_background",
            "E_CONFIG_FORCE_BACKGROUND_ALLOW",
            f"force_background requires {subagents.tool_name!r} in "
            "agent.background.allow",
            hint="add the subagent tool name to agent.background.allow",
        )
    for name in ("default_tools", "allowed_tools"):
        for index, tool in enumerate(getattr(subagents, name)):
            if not isinstance(tool, str) or not tool.strip():
                _issue(issues, f"agent.subagents.{name}.{index}",
                       "E_CONFIG_RANGE", "must be a non-empty string")
    for name in ("max_tokens", "max_rounds", "max_wall_ms"):
        if getattr(subagents, name) < 0:
            _issue(issues, f"agent.subagents.{name}", "E_CONFIG_RANGE",
                   "must be >= 0")
    if subagents.max_usd < 0:
        _issue(issues, "agent.subagents.max_usd", "E_CONFIG_RANGE", "must be >= 0")

    # -- agent.background -----------------------------------------------
    background = config.agent.background
    if background.max_running_per_session < 1:
        _issue(issues, "agent.background.max_running_per_session",
               "E_CONFIG_RANGE", "must be >= 1")
    if background.max_running_total < background.max_running_per_session:
        _issue(issues, "agent.background.max_running_total", "E_CONFIG_RANGE",
               "must be >= max_running_per_session")
    if background.max_queued_per_session < 0:
        _issue(issues, "agent.background.max_queued_per_session",
               "E_CONFIG_RANGE", "must be >= 0")
    if background.max_terminal_tasks < 1:
        _issue(issues, "agent.background.max_terminal_tasks",
               "E_CONFIG_RANGE", "must be >= 1")
    if background.default_timeout_s <= 0:
        _issue(issues, "agent.background.default_timeout_s",
               "E_CONFIG_RANGE", "must be > 0")
    if background.max_timeout_s < background.default_timeout_s:
        _issue(issues, "agent.background.max_timeout_s", "E_CONFIG_RANGE",
               "must be >= default_timeout_s")
    if background.stop_grace_ms < 0:
        _issue(issues, "agent.background.stop_grace_ms", "E_CONFIG_RANGE",
               "must be >= 0")
    if background.max_output_bytes <= 0:
        _issue(issues, "agent.background.max_output_bytes", "E_CONFIG_RANGE",
               "must be > 0")
    for index, name in enumerate(background.allow):
        if not isinstance(name, str) or not name.strip():
            _issue(issues, f"agent.background.allow.{index}",
                   "E_CONFIG_RANGE", "must be a non-empty string")

    # -- agent.budget ---------------------------------------------------
    budget = config.agent.budget
    for name in ("tokens", "wall_ms", "rounds"):
        if getattr(budget, name) < 0:
            _issue(issues, f"agent.budget.{name}", "E_CONFIG_RANGE", "must be >= 0")
    if budget.usd < 0:
        _issue(issues, "agent.budget.usd", "E_CONFIG_RANGE", "must be >= 0")

    # -- agent.session --------------------------------------------------
    session = config.agent.session
    if session.input_policy not in ("queue", "steer", "interrupt", "reject"):
        _issue(issues, "agent.session.input_policy", "E_CONFIG_ENUM",
               f"unknown input policy {session.input_policy!r}")
    if session.idle_ttl_ms < 0:
        _issue(issues, "agent.session.idle_ttl_ms", "E_CONFIG_RANGE", "must be >= 0")

    # -- agent.modes ----------------------------------------------------
    modes = config.agent.modes
    if not isinstance(modes.default, str) or not _MODE_NAME.match(modes.default):
        _issue(issues, "agent.modes.default", "E_CONFIG_MODE_NAME",
               f"invalid default mode name {modes.default!r}")
    if not 512 <= modes.max_mode_bytes <= 1024 * 1024:
        _issue(issues, "agent.modes.max_mode_bytes", "E_CONFIG_RANGE",
               "must be within [512, 1048576]")
    if not 1 <= modes.max_modes <= 1024:
        _issue(issues, "agent.modes.max_modes", "E_CONFIG_RANGE",
               "must be within [1, 1024]")

    # -- agent.plugins ---------------------------------------------------
    plugins = config.agent.plugins
    for index, path in enumerate(plugins.dirs):
        if not isinstance(path, str) or not path.strip():
            _issue(issues, f"agent.plugins.dirs.{index}", "E_CONFIG_RANGE",
                   "must be a non-empty string")
        elif "\x00" in path:
            _issue(issues, f"agent.plugins.dirs.{index}", "E_CONFIG_RANGE",
                   "must not contain NUL")
    seen_plugins: set[str] = set()
    for index, plugin_id in enumerate(plugins.allow):
        if not isinstance(plugin_id, str) or not _PLUGIN_ID.match(plugin_id):
            _issue(issues, f"agent.plugins.allow.{index}", "E_CONFIG_PLUGIN_ID",
                   f"invalid plugin id {plugin_id!r}")
            continue
        if plugin_id in seen_plugins:
            _issue(issues, f"agent.plugins.allow.{index}", "E_CONFIG_RANGE",
                   f"duplicate plugin id {plugin_id!r}")
        seen_plugins.add(plugin_id)
    if plugins.max_plugins <= 0:
        _issue(issues, "agent.plugins.max_plugins", "E_CONFIG_RANGE",
               "must be > 0")
    if plugins.max_tools_per_plugin <= 0:
        _issue(issues, "agent.plugins.max_tools_per_plugin", "E_CONFIG_RANGE",
               "must be > 0")
    if not 1024 <= plugins.max_manifest_bytes <= 1024 * 1024:
        _issue(issues, "agent.plugins.max_manifest_bytes", "E_CONFIG_RANGE",
               "must be within [1024, 1048576]")
    if plugins.load_timeout_ms <= 0:
        _issue(issues, "agent.plugins.load_timeout_ms", "E_CONFIG_RANGE",
               "must be > 0")
    if plugins.drain_grace_ms < 0:
        _issue(issues, "agent.plugins.drain_grace_ms", "E_CONFIG_RANGE",
               "must be >= 0")
    if plugins.unload_timeout_ms <= 0:
        _issue(issues, "agent.plugins.unload_timeout_ms", "E_CONFIG_RANGE",
               "must be > 0")
    # ``config`` / ``secrets`` are file maps (design v0.4 §4.2).  They are not
    # part of FIELD_META: a string env override of a nested map is ambiguous.
    for plugin_id, values in plugins.config.items():
        key = f"agent.plugins.config.{plugin_id}"
        if not isinstance(plugin_id, str) or not _PLUGIN_ID.match(plugin_id):
            _issue(issues, key, "E_CONFIG_PLUGIN_ID",
                   f"invalid plugin id {plugin_id!r}")
            continue
        if not isinstance(values, Mapping):
            _issue(issues, key, "E_CONFIG_TYPE",
                   "must be a mapping of config keys to JSON values")
    for plugin_id, values in plugins.secrets.items():
        key = f"agent.plugins.secrets.{plugin_id}"
        if not isinstance(plugin_id, str) or not _PLUGIN_ID.match(plugin_id):
            _issue(issues, key, "E_CONFIG_PLUGIN_ID",
                   f"invalid plugin id {plugin_id!r}")
            continue
        if not isinstance(values, Mapping):
            _issue(issues, key, "E_CONFIG_TYPE",
                   "must be a mapping of secret names to env:VAR references")
            continue
        for name, source in values.items():
            valid = (
                isinstance(source, str)
                and _PLUGIN_SECRET_REF.fullmatch(source)
            )
            if not valid:
                # Only the name is reported; the source/value is never echoed.
                _issue(issues, f"{key}.{name}", "E_CONFIG_RANGE",
                       "must be a string of the form env:VAR")

    # -- gateway --------------------------------------------------------
    gateway = config.gateway
    if gateway.transport not in ("auto", "inproc", "stdio", "websocket"):
        _issue(issues, "gateway.transport", "E_CONFIG_ENUM",
               f"unknown transport {gateway.transport!r}")
    if not gateway.websocket.host:
        _issue(issues, "gateway.websocket.host", "E_CONFIG_RANGE", "host must not be empty")
    if not 1 <= gateway.websocket.port <= 65535:
        _issue(issues, "gateway.websocket.port", "E_CONFIG_RANGE",
               "port must be within [1, 65535]")
    for name in ("client_queue_frames", "client_queue_bytes",
                 "max_command_bytes", "max_frame_bytes"):
        if getattr(gateway.limits, name) <= 0:
            _issue(issues, f"gateway.limits.{name}", "E_CONFIG_RANGE", "must be > 0")
    if gateway.delta.coalesce_window_ms < 0:
        _issue(issues, "gateway.delta.coalesce_window_ms", "E_CONFIG_RANGE", "must be >= 0")
    if gateway.history.page_size <= 0:
        _issue(issues, "gateway.history.page_size", "E_CONFIG_RANGE", "must be > 0")
    if gateway.history.max_page_bytes <= 0:
        _issue(issues, "gateway.history.max_page_bytes", "E_CONFIG_RANGE", "must be > 0")
    if not 0.0 <= gateway.backpressure.ephemeral_high_watermark <= 1.0:
        _issue(issues, "gateway.backpressure.ephemeral_high_watermark", "E_CONFIG_RANGE",
               "must be within [0, 1]")

    # -- storage --------------------------------------------------------
    if not config.storage.state_db:
        _issue(issues, "storage.state_db", "E_CONFIG_RANGE", "must not be empty")
    if not config.storage.artifacts:
        _issue(issues, "storage.artifacts", "E_CONFIG_RANGE", "must not be empty")
    if config.storage.checkpoints.keep < 0:
        _issue(issues, "storage.checkpoints.keep", "E_CONFIG_RANGE", "must be >= 0")
    if config.storage.checkpoints.every_n_events < 0:
        _issue(issues, "storage.checkpoints.every_n_events", "E_CONFIG_RANGE", "must be >= 0")

    # -- logging --------------------------------------------------------
    logging = config.logging
    if logging.level not in ("debug", "info", "warning", "error"):
        _issue(issues, "logging.level", "E_CONFIG_ENUM",
               f"unknown log level {logging.level!r}")
    if logging.format not in ("text", "json"):
        _issue(issues, "logging.format", "E_CONFIG_ENUM",
               f"unknown log format {logging.format!r}")
    if logging.max_bytes < 0:
        _issue(issues, "logging.max_bytes", "E_CONFIG_RANGE", "must be >= 0")
    if logging.backups < 0:
        _issue(issues, "logging.backups", "E_CONFIG_RANGE", "must be >= 0")

    # -- ui -------------------------------------------------------------
    if not config.ui.language:
        _issue(issues, "ui.language", "E_CONFIG_RANGE", "must not be empty")
    if config.ui.theme not in ("auto", "light", "dark"):
        _issue(issues, "ui.theme", "E_CONFIG_ENUM", f"unknown theme {config.ui.theme!r}")

    return issues


def raise_for_issues(issues: list[Issue]) -> None:
    """Raise the first error as :class:`ConfigError`; warnings are ignored."""
    for issue in issues:
        if issue.is_error:
            raise ConfigError(issue.message, key=issue.key,
                              code=issue.code, hint=issue.hint)


__all__ = [
    "CONFIG_VERSION",
    "DEFAULT_HOME",
    "DEFAULT_MODEL",
    "DEFAULT_PROVIDER",
    "AgentSettings",
    "AppConfig",
    "BackgroundSettings",
    "BackpressureSettings",
    "BudgetSettings",
    "CheckpointSettings",
    "ConfigError",
    "ContextSettings",
    "DeltaSettings",
    "GatewayLimits",
    "GatewaySettings",
    "HistorySettings",
    "Issue",
    "ModeSettings",
    "PluginSettings",
    "SessionSettings",
    "SkillsSettings",
    "StorageSettings",
    "ToolSettings",
    "UiSettings",
    "WebSocketSettings",
    "app_from_dict",
    "app_to_dict",
    "default_config",
    "raise_for_issues",
    "validate_config",
]
