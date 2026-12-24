"""AgentHost: one assembly point for bus, storage, LLM, tools and sessions (§7.8).

Every front-end used to rebuild this graph by hand (bus + WAL + executor +
tool runtime + agent + checkpointer), which made it easy for two front-ends to
disagree about model configuration, tool policy or recovery.  ``AgentHost`` is
the host-side counterpart of the pure reducer: it owns the impure configuration
and lifecycle concerns so ``bus`` / ``runtime`` stay replayable.

Responsibilities (§4.2 / §7):

* build the storage bundle (SQLite WAL + checkpoints + file artifacts);
* build the bus and its effect subscribers (LLM executor, tool runtime,
  compactor, interrupt controller) exactly once;
* resolve ``agent.profiles`` + ``agent.fallbacks`` into router aliases;
* keep one ``Agent`` per session (in-process single writer) and restore it from
  checkpoint + WAL;
* rebuild pending approvals from the WAL before re-subscribing the reducer, so a
  restart cannot silently drop a human-in-the-loop call (§6.7 / §7.5);
* snapshot the effective agent configuration into ``config_digest``.

It deliberately contains **no wire protocol**: ``linteum_agent.gateway`` sits on
top of it and translates commands/frames.  The host may import ``bus`` /
``storage``; neither imports the host.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import (
    Any,
    Callable,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    runtime_checkable,
)

from ..bus.artifact import NullArtifactStore, hydrate_events
from ..bus.bus import InMemoryEventBus
from ..bus.event import Event, uuid7
from ..bus.scheduler.cancel import CancelRegistry
from ..config.options import SessionOptions
from ..config.schema import AppConfig, ConfigError, InstructionSettings
from ..config.service import ConfigService, EffectiveConfig, env_var_for
from ..storage.artifacts import FileArtifactStore
from ..storage.base import SessionInfo, StorageBundle
from ..storage.service import SessionService
from ..storage.sqlite import SqliteStorage
from .agent import Agent, AgentBusy
from .background import (
    BACKGROUND_TOOL_NAMES,
    BackgroundTaskManager,
    LIST_TOOL,
    START_TOOL,
    STOP_TOOL,
    background_tool_schemas,
)
from .compaction import ContextCompactor
from .context import (
    CompactingContextBuilder,
    ContextPolicy,
    PassthroughContextBuilder,
    resolve_output_reserve,
    resolve_window_tokens,
)
from .interrupt import InterruptController
from .instructions import has_baseline_instructions, load_baseline_message
from .instructions.service import InstructionService
from .images import (
    ImageAttachmentService,
    ImageInvalidError,
    ImageTooLargeError,
    ImageUnsupportedError,
    validate_image_block,
)
from .llm.adapters import create_adapter
from .llm.executor import LLMExecutor
from .llm.registry import (
    AdapterRegistry,
    fallback_adapter_key,
    profile_adapter_key,
)
from .llm.router import LlmRouter
from .modes.catalog import load_mode_catalog
from .modes.errors import ModeError, ModeLimit
from .modes.model import (
    ModeCatalog,
    ModeLimits,
    ModeResolution,
    ModeSnapshot,
    ModeSource,
    ModeSummary,
)
from .modes.selection import resolve_mode
from .modes.source import BuiltinModeSource, PluginModeSource
from .observability.run_logger import RunLogger
from .recovery import find_unclosed_compactions, find_unclosed_reductions
from .reduction import ContextReducer
from .plugins.errors import (
    PluginConfigError,
    PluginManifestError,
    PluginNotFound,
    as_plugin_error,
)
from .plugins.host import PluginHost
from .plugins.model import (
    PLUGIN_ID_PATTERN,
    STATE_DISABLED,
    STATE_INVALID,
    PluginAllowResult,
    PluginLimits,
    PluginSummary,
)
from .plugins.sources import PluginSkillSource
from .skills.catalog import build_catalog, filter_catalog, load_catalog
from .skills.model import SkillCatalog, SkillLimits
from .skills.source import (
    PRIORITY_EXTRA,
    PRIORITY_PROJECT,
    PRIORITY_USER,
    SOURCE_EXTRA,
    SOURCE_PROJECT,
    SOURCE_USER,
    DirectorySkillSource,
    SkillSource,
)
from .skills.tools import make_skill_tools
from .state import phases
from .state.agent_state import Budget
from .tools.approval import ApprovalGate
from .tools.errors import ToolUnavailable, UnknownTool
from .tools.registry import ToolRegistry
from .tools.results import InMemoryResultStore
from .tools.runtime import DEFAULT_INLINE_LIMIT, ToolRuntime
from .tools.sandbox import Sandbox
from .tools.images import make_image_tools
from .tools.workspace import (
    Workspace,
    WorkspaceRegistry,
    WorkspaceToolRegistries,
    make_bash_tool,
    make_file_tools,
)

#: Error code used when a host call references an unknown session.
E_SESSION_NOT_FOUND = "E_SESSION_NOT_FOUND"
#: Error code used when a persisted workspace cannot be reused/opened.
E_SESSION_WORKSPACE = "E_SESSION_WORKSPACE"
#: Error code used when the requested profile does not exist.
E_PROFILE_NOT_FOUND = "E_CONFIG_PROFILE_NOT_FOUND"
E_PROFILE_BUSY = "E_PROFILE_BUSY"
E_PROFILE_UNAVAILABLE = "E_PROFILE_UNAVAILABLE"
#: Error code used when another process owns the session lease.
E_SESSION_LOCKED = "E_SESSION_LOCKED"

#: Metadata keys the host owns; client-supplied values are stripped on create.
_RESERVED_MODE_METADATA = frozenset({
    "mode",
    "mode_digest",
    "mode_source",
    "mode_snapshot",
    "mode_snapshot_inline",
    "mode_tools_count",
    "mode_skills_count",
})

#: Plugin inventory keys written by the host; clients cannot forge them (§14.3).
_RESERVED_PLUGIN_METADATA = frozenset({"plugins_digest", "plugins_count"})

#: Host-owned session metadata (mode + plugin inventory).
_RESERVED_METADATA = _RESERVED_MODE_METADATA | _RESERVED_PLUGIN_METADATA


@runtime_checkable
class LeaseManager(Protocol):
    """Structural cross-process lease surface used by :class:`AgentHost`.

    ``gateway.leases.FileLeaseManager`` implements it; keeping it structural
    means ``runtime`` never imports ``gateway`` (the dependency direction stays
    one-way).
    """

    heartbeat_interval: float

    async def acquire(self, session_id: str, *, endpoint: Optional[str] = None): ...

    async def heartbeat(self, session_id: str): ...

    def release(self, session_id: str) -> None: ...


class SessionNotFound(LookupError):
    """Raised by host lookups when a session is not in the catalogue."""

    code = E_SESSION_NOT_FOUND

    def __init__(self, session_id: str) -> None:
        super().__init__(f"session not found: {session_id!r}")
        self.session_id = session_id


class SessionLocked(RuntimeError):
    """Another process holds the session lease (§6.1)."""

    code = E_SESSION_LOCKED

    def __init__(self, session_id: str, owner: Optional[dict] = None) -> None:
        super().__init__(f"session {session_id!r} is owned by another process")
        self.session_id = session_id
        self.owner = dict(owner or {})


def session_profile_explicit(metadata: Mapping[str, Any]) -> bool:
    """True when a session's persisted profile was chosen explicitly (§3.3).

    v1 sessions have no ``profile_explicit`` flag; their old ``"default"``
    meant "the implicit default" and must follow ``agent.default_profile``.
    """
    flag = metadata.get("profile_explicit")
    if flag is not None:
        return bool(flag)
    return metadata.get("profile") not in (None, "default")


def profile_digest(profile: str, llm) -> str:
    """Deterministic digest of a session's resolved agent configuration.

    Secrets are deliberately excluded (rotating a key must not look like a
    configuration change), matching the codebase's ``context.digest`` style.
    """
    payload = {
        "profile": profile,
        "provider": llm.provider,
        "model": llm.model,
        "base_url": llm.resolved_base_url(),
        "openai_mode": llm.resolved_openai_mode(),
        "temperature": llm.temperature,
        "max_tokens": llm.max_tokens,
        "top_p": llm.top_p,
        "reasoning_effort": llm.reasoning_effort,
        "thinking": llm.thinking,
    }
    modalities = getattr(llm, "input_modalities", ())
    if modalities:
        payload["input_modalities"] = list(modalities)
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass
class ModeBinding:
    """Host object tying a resolution to its live registry/context surface.

    Contains callables and a live registry, so it never enters an event
    payload, WAL or ``AgentState``.
    """

    resolution: ModeResolution
    registry: ToolRegistry
    schemas: Callable[[], list[dict]]
    ctx_builder: Any
    context_policy: Optional[ContextPolicy]
    snapshot_ref: Optional[str] = None

    @property
    def digest(self) -> str:
        return self.resolution.digest


@dataclass
class SessionHandle:
    """The host's live view of one session (agent + bound workspace/tools)."""

    session_id: str
    agent: Agent
    workspace: Workspace
    registry: ToolRegistry
    profile: str
    config_digest: str
    warnings: tuple[str, ...] = field(default_factory=tuple)
    #: ``root`` (user session) or ``subagent`` (orchestrator child).
    kind: str = "root"
    #: False for children: the parent session's lease covers the whole tree.
    lease_owned: bool = True
    parent_session_id: Optional[str] = None
    #: JSON-able mode view (root and child) and the root's live binding.
    mode: Optional[ModeSummary] = None
    mode_binding: Optional[ModeBinding] = None


class AgentHost:
    """Assemble and own the event-driven runtime for one process."""

    def __init__(
        self,
        config: EffectiveConfig | AppConfig,
        *,
        config_service: Optional[ConfigService] = None,
        storage: Optional[StorageBundle] = None,
        bus: Optional[InMemoryEventBus] = None,
        adapters: Optional[Mapping[str, Any]] = None,
        result_store=None,
        approvals: Optional[ApprovalGate] = None,
        sandbox: Optional[Sandbox] = None,
        context_compactor: Optional[ContextCompactor] = None,
        context_reducer: Optional[ContextReducer] = None,
        summarizer=None,
        fallback_summarizer=None,
        summarizer_factory=None,
        interrupt_controller: Optional[InterruptController] = None,
        lease_manager: Optional[LeaseManager] = None,
        endpoint: Optional[str] = None,
        mode_sources: Optional[Sequence[ModeSource]] = None,
        window_resolver=None,
    ) -> None:
        self.config_service = config_service
        self._static_config = config.config if isinstance(config, EffectiveConfig) else config
        self.lease_manager = lease_manager
        self.endpoint = endpoint
        #: Optional ``(provider, model) -> window tokens`` capability hook; the
        #: config and the profile declaration always win (spec §5.2).
        self._window_resolver = window_resolver
        self._summarizer = summarizer
        self._summarizer_factory = summarizer_factory
        cfg = self._current_config()

        # -- storage --------------------------------------------------------
        self.storage = storage if storage is not None else self._default_storage(cfg)
        if not isinstance(self.storage, StorageBundle):  # allow InMemoryStorage
            self.storage = self.storage.bundle

        # -- bus ------------------------------------------------------------
        self.bus = bus if bus is not None else InMemoryEventBus(
            wal=self.storage.wal,
            artifacts=self.storage.artifacts,
            coalesce_window_ms=cfg.gateway.delta.coalesce_window_ms,
        )

        # -- image attachment service (Phase 1) ------------------------------
        self.image_service = None
        self._configure_images(cfg)

        # -- observability sidecar (§48) ------------------------------------
        # The run log is a bus observer, so it must be attached before the
        # dispatch loop starts.  It degrades to stderr if the configured path
        # is unwritable and never raises into the bus.
        self.run_logger = RunLogger.attach(self.bus, cfg.logging)

        # -- capability plugins (host-side; no bus subscription) -------------
        plugins_cfg = cfg.agent.plugins
        self.plugins = PluginHost(
            self.bus,
            dirs=[Path(item).expanduser() for item in plugins_cfg.dirs],
            allow=tuple(plugins_cfg.allow),
            limits=PluginLimits(
                max_plugins=plugins_cfg.max_plugins,
                max_tools_per_plugin=plugins_cfg.max_tools_per_plugin,
                max_manifest_bytes=plugins_cfg.max_manifest_bytes,
                load_timeout_ms=plugins_cfg.load_timeout_ms,
                drain_grace_ms=plugins_cfg.drain_grace_ms,
                unload_timeout_ms=plugins_cfg.unload_timeout_ms,
            ),
            enabled=plugins_cfg.enabled,
            reserved_tool_names=self._reserved_tool_names(cfg),
            on_drain=self._drain_plugin_tools,
            log=self._log,
            config=plugins_cfg.config,
            secrets=plugins_cfg.secrets,
            environ=os.environ,
        )
        self._started = False

        # -- effect layers (one subscriber per capability) ------------------
        self.cancel_registry = CancelRegistry()
        self._injected_adapters = dict(adapters or {})
        self._llm_signature: Optional[str] = None
        #: Sessions whose config-driven LLM update waits for the in-flight
        #: round; retried on their next ``agent.completed``.
        self._pending_llm_reapply: set[str] = set()
        self._llm_reconcile_inflight: set[str] = set()
        self._llm_unsub = None
        self.llm_registry = AdapterRegistry()
        self.router = LlmRouter(self.llm_registry)
        self._ensure_llm_routing(cfg)

        self.executor = LLMExecutor(
            self.bus, self.router, cancel=self.cancel_registry, hooks=self.plugins,
            images=self.image_service,
        )
        self.results = result_store if result_store is not None else InMemoryResultStore()
        self.sandbox = sandbox if sandbox is not None else Sandbox()
        self.approvals = approvals if approvals is not None else ApprovalGate(self.bus)
        self._workspace_by_session: dict[str, Workspace] = {}
        self._skill_catalogs: dict[str, SkillCatalog] = {}
        self._active_skill_catalogs: dict[str, SkillCatalog] = {}
        #: Extra discovery sources (tests/plugin host).  Builtin is always first.
        self._extra_mode_sources: tuple[ModeSource, ...] = tuple(mode_sources or ())
        self._mode_locks: dict[str, asyncio.Lock] = {}
        #: Subagent sessions may override the root approval policy (§7.3 / S11).
        self._approval_policies: dict[str, str] = {}
        #: Lazily built in :meth:`_ensure_orchestrator` (Task 8); ``None`` keeps
        #: hosts that never enable subagents free of the extra subscriptions.
        self.orchestrator = None
        #: Async ReAct lifecycle owner; ``None`` when the feature is disabled.
        self.background: Optional[BackgroundTaskManager] = None
        self.workspaces = WorkspaceRegistry(self._workspace_for)
        self._tool_factory_cfg = cfg
        self.tool_registries = WorkspaceToolRegistries(
            self.workspaces, factory=self._make_tools
        )
        self.instruction_service = InstructionService(
            self.bus,
            log=lambda record: self._log(record),
        )
        self.tool_runtime = ToolRuntime(
            self.bus,
            ToolRegistry(),                     # fallback; per-session registries win
            self.sandbox,
            self.results,
            self.approvals,
            registry_for=self.tool_registries.for_session,
            artifacts=self.storage.artifacts,
            approval_policy=cfg.agent.tools.approval,
            approval_policy_for=self.approval_policy_for,
            auto_approve=cfg.agent.tools.auto_approve,
            max_background_timeout=cfg.agent.background.max_timeout_s,
            after_tool_success=self.instruction_service.after_tool_success,
            max_images_per_tool_result=cfg.agent.images.max_images_per_tool_result,
        )
        if cfg.agent.background.enabled or cfg.agent.subagents.force_background:
            self._ensure_background_manager(cfg)
        context_cfg = cfg.agent.context
        self.compactor = context_compactor or ContextCompactor(
            self.bus,
            artifacts=self.storage.artifacts,
            # v1 defaults to the deterministic summarizer; a host can inject an
            # LLMSummarizer (summary_profile is interpreted by that host code).
            summarizer=self._build_summarizer(cfg),
            fallback_summarizer=fallback_summarizer,
            summary_input_ratio=context_cfg.summary_input_ratio,
            chunk_input_ratio=context_cfg.chunk_input_ratio,
            max_summary_chunks=context_cfg.max_summary_chunks,
            allow_fallback=context_cfg.allow_fallback,
        )
        self.reducer = context_reducer or ContextReducer(
            self.bus, artifacts=self.storage.artifacts
        )
        self.interrupt_controller = interrupt_controller or InterruptController(
            self.bus, self.cancel_registry
        )

        # -- session registry ----------------------------------------------
        self.service = SessionService(self.storage)
        self._handles: dict[str, SessionHandle] = {}
        self._registry_lock = asyncio.Lock()
        self._bus_task: Optional[asyncio.Task] = None
        self._heartbeat_task: Optional[asyncio.Task] = None
        self._closed = False

    # -- configuration ------------------------------------------------------
    def _configure_images(self, cfg: AppConfig) -> ImageAttachmentService:
        """Create or update the shared image attachment service in place."""
        settings = cfg.agent.images
        service = getattr(self, "image_service", None)
        if service is None:
            service = ImageAttachmentService(self.storage.artifacts, settings)
            self.image_service = service
        else:
            service.artifacts = self.storage.artifacts
            service.max_bytes = int(settings.max_bytes)
            service.max_pixels = int(settings.max_pixels)
            service.max_side = int(settings.max_side)
            service.max_images_per_tool_result = int(
                settings.max_images_per_tool_result
            )
            service.max_images_per_user_message = int(
                getattr(settings, "max_images_per_user_message", 8)
            )
            service.max_user_message_image_bytes = int(
                getattr(settings, "max_user_message_image_bytes", 16 * 1024 * 1024)
            )
        executor = getattr(self, "executor", None)
        if executor is not None:
            executor.images = service
        runtime = getattr(self, "tool_runtime", None)
        if runtime is not None:
            runtime.max_images_per_tool_result = int(
                settings.max_images_per_tool_result
            )
        return service

    def _current_config(self) -> AppConfig:
        if self.config_service is not None:
            return self.config_service.effective(strict=False).config
        return self._static_config

    def current_config(self) -> AppConfig:
        """The effective configuration as of this call (used by the gateway)."""
        return self._current_config()

    def context_policy(self):
        """The effective assembly-level context policy, or ``None``.

        Used by read-only endpoints (``session.context``) for closed sessions;
        an invalid policy is already visible at session assembly, so a read
        reports ``enabled=false`` instead of raising.
        """
        try:
            return self._context_settings(self._current_config())[1]
        except ConfigError:
            return None

    def _build_summarizer(self, cfg: AppConfig):
        """Resolve the primary summariser without importing provider code here.

        Priority: explicit factory > explicit summariser > the default
        ``summary_profile`` assembly.  An empty profile still yields ``None``
        so :class:`ContextCompactor` keeps the deterministic summariser.
        """
        if self._summarizer_factory is not None:
            return self._summarizer_factory(cfg)
        if self._summarizer is not None:
            return self._summarizer
        from .summarizer import build_default_summarizer

        return build_default_summarizer(
            cfg, self.router, window_resolver=self._window_resolver,
        )

    def apply_live_config(self) -> bool:
        """Re-apply config keys that have a live consumer. Never raises.

        Only the run logger consumes ``logging.*`` live today
        (web-config-phase4 §6.6.1).  Called from the config write thread.
        """
        if self.config_service is None:
            return False
        try:
            cfg = self._current_config()
            return self.run_logger.apply_config(cfg.logging)
        except Exception:  # noqa: BLE001 - live apply must not break the write
            return False

    @staticmethod
    def _default_storage(cfg: AppConfig) -> StorageBundle:
        path = str(Path(cfg.storage.state_db).expanduser())
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        store = SqliteStorage(
            path,
            keep=cfg.storage.checkpoints.keep,
            every_n_events=cfg.storage.checkpoints.every_n_events,
        )
        artifacts = FileArtifactStore(cfg.storage.artifacts)
        return StorageBundle(
            wal=store, checkpointer=store, artifacts=artifacts, catalog=store
        )

    def _adapter_configs(self, cfg: AppConfig) -> dict:
        """One LLMConfig per profile/fallback (same provider may repeat).

        A provider name is the protocol kind, not a single service: profiles
        and fallbacks may point at different endpoints or credentials while
        sharing it, so each gets its own adapter identity.
        """
        configs: dict = {}
        for name in cfg.agent.profile_names():
            configs[profile_adapter_key(name)] = cfg.agent.profile(name)
        for index, llm in enumerate(cfg.agent.fallbacks):
            configs[fallback_adapter_key(index)] = llm
        return configs

    @staticmethod
    def _secret_fingerprint(value: Optional[str]) -> str:
        """Hash a resolved secret for the internal adapter signature."""
        if not value:
            return "-"
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def _llm_adapter_signature(self, cfg: AppConfig) -> str:
        """Signature of everything an adapter is built from (secrets included).

        ``profile_digest`` deliberately excludes secrets so key rotation is not
        a session configuration change; adapter construction still has to react
        to it, so the rebuild signature adds a hash of the resolved key.
        """
        parts: list[str] = []
        for key, llm in self._adapter_configs(cfg).items():
            parts.append(key)
            parts.append(profile_digest(key, llm))
            parts.append("key:" + self._secret_fingerprint(llm.resolved_api_key()))
        return "|".join(parts)

    def _ensure_llm_routing(self, cfg: AppConfig) -> bool:
        """(Re)build adapters and one alias per profile; keep session pins.

        Returns True when the registry/router was actually rebuilt.
        """
        if hasattr(self, "storage"):
            self._configure_images(cfg)
        configs = self._adapter_configs(cfg)
        signature = self._llm_adapter_signature(cfg)
        if signature == self._llm_signature:
            # An adapter that could not be built earlier (missing key at
            # startup) may become usable later; retry it on session open.
            missing = [
                key for key in configs if not self.llm_registry.has(key)
            ]
            if not missing:
                return False

        registry = AdapterRegistry()
        for key, llm in configs.items():
            injected = self._injected_adapters.get(llm.provider)
            if injected is not None:
                apply_modalities = getattr(
                    injected, "apply_input_modalities", None,
                )
                if callable(apply_modalities):
                    apply_modalities(getattr(llm, "input_modalities", ()))
                registry.register(injected, key=key)
                continue
            try:
                adapter = create_adapter(llm)
            except Exception:  # noqa: BLE001 - no key/SDK: history still works
                continue  # the router filters adapters that are unavailable
            registry.register(adapter, key=key)

        for name in cfg.agent.profile_names():
            chain = [(profile_adapter_key(name), cfg.agent.profile(name).model)]
            chain.extend(
                (fallback_adapter_key(index), fallback.model)
                for index, fallback in enumerate(cfg.agent.fallbacks)
            )
            registry.alias(name, chain)

        router = LlmRouter(registry, breaker=self.router.breaker)
        router._pinned = dict(self.router._pinned)  # preserve I25 session pins
        self.llm_registry = registry
        self.router = router
        if getattr(self, "executor", None) is not None:
            self.executor.router = router
        self._llm_signature = signature
        return True

    @staticmethod
    def _config_target_profile(
        handle: SessionHandle, info: SessionInfo, cfg: AppConfig,
    ) -> tuple[str, bool]:
        """Resolve a session's live target after a config change.

        Explicit sessions keep their chosen profile name; implicit sessions
        follow the current ``agent.default_profile``.
        """
        if session_profile_explicit(info.metadata):
            profile = handle.profile or info.metadata.get("profile")
            if isinstance(profile, str) and profile:
                return profile, True
        return cfg.agent.default_profile, False

    def _session_idle(self, session_id: str, handle: SessionHandle) -> bool:
        state = handle.agent.state
        return (
            state.phase == phases.IDLE
            and not state.pending
            and state.pending_compaction is None
            and not state.interrupt_pending
            and not self.approvals.pending_ids(session_id)
        )

    async def apply_llm_config(self) -> bool:
        """Hot-apply the effective LLM config without restarting the host.

        Rebuilds provider adapters/aliases (credentials included), then
        re-resolves every idle root session: implicit sessions follow the
        current default, explicit sessions keep their profile name but adopt
        its current content.  Busy sessions keep their pin for the in-flight
        round and are retried after the next ``agent.completed``.
        """
        if self._closed:
            return False
        cfg = self._current_config()
        changed = self._ensure_llm_routing(cfg)
        for session_id, handle in list(self._handles.items()):
            if handle.kind != "root":
                continue
            info = await self.service.get_session(session_id)
            if info is None:
                self._pending_llm_reapply.discard(session_id)
                continue
            profile, explicit = self._config_target_profile(handle, info, cfg)
            try:
                llm = cfg.agent.profile(profile)
            except ConfigError:
                self._pending_llm_reapply.discard(session_id)
                continue
            if not self.llm_registry.has(profile_adapter_key(profile)):
                continue
            digest = profile_digest(profile, llm)
            if handle.profile == profile and handle.config_digest == digest:
                self._pending_llm_reapply.discard(session_id)
                continue
            if not self._session_idle(session_id, handle):
                self._pending_llm_reapply.add(session_id)
                continue
            lock = self._mode_locks.setdefault(session_id, asyncio.Lock())
            async with lock:
                handle = self._handles.get(session_id)
                if handle is None:
                    self._pending_llm_reapply.discard(session_id)
                    continue
                # Re-resolve under the lock: a concurrent switch or another
                # config write may have moved the target while we queued.
                cfg = self._current_config()
                self._ensure_llm_routing(cfg)
                info = await self.service.get_session(session_id)
                if info is None:
                    self._pending_llm_reapply.discard(session_id)
                    continue
                profile, explicit = self._config_target_profile(handle, info, cfg)
                try:
                    llm = cfg.agent.profile(profile)
                except ConfigError:
                    self._pending_llm_reapply.discard(session_id)
                    continue
                if not self.llm_registry.has(profile_adapter_key(profile)):
                    continue
                digest = profile_digest(profile, llm)
                if handle.profile == profile and handle.config_digest == digest:
                    self._pending_llm_reapply.discard(session_id)
                    continue
                if not self._session_idle(session_id, handle):
                    self._pending_llm_reapply.add(session_id)
                    continue
                try:
                    await self._replace_session_profile(
                        session_id, handle, profile=profile,
                        explicit=explicit, llm=llm, digest=digest,
                    )
                except (AgentBusy, SessionNotFound):
                    self._pending_llm_reapply.add(session_id)
                else:
                    self._pending_llm_reapply.discard(session_id)
                    changed = True
        return changed

    def _on_any_event(self, event: Event) -> None:
        """Retry deferred LLM updates when a session completes its round."""
        if getattr(event, "type", None) != "agent.completed":
            return
        session_id = getattr(event, "session_id", None)
        if not session_id or session_id not in self._pending_llm_reapply:
            return
        if session_id in self._llm_reconcile_inflight:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._llm_reconcile_inflight.add(session_id)

        async def reconcile() -> None:
            try:
                await self.apply_llm_config()
            except Exception as exc:  # noqa: BLE001 - observer must not raise
                with contextlib.suppress(Exception):
                    self._log({
                        "kind": "profile",
                        "level": "warning",
                        "msg": f"deferred LLM config apply failed: {exc}",
                        "ts": time.time(),
                        "session_id": session_id,
                    })
            finally:
                self._llm_reconcile_inflight.discard(session_id)

        try:
            loop.create_task(reconcile())
        except RuntimeError:
            self._llm_reconcile_inflight.discard(session_id)

    @staticmethod
    def _context_settings(
        cfg: AppConfig,
        skill_index: str = "",
        extra_blocks: Sequence[str] = (),
        *,
        system_prompt: str = "",
        environment_block: str = "",
        window_resolver=None,
    ):
        blocks = tuple(
            block for block in (
                environment_block, skill_index, *extra_blocks,
            ) if block
        )
        ctx = cfg.agent.context
        builder = CompactingContextBuilder(
            system_prompt=system_prompt or None,
            system_blocks=blocks,
        )
        if ctx.policy != "compacting":
            return PassthroughContextBuilder(
                system_prompt=system_prompt or None,
                system_blocks=blocks,
            ), None

        # v1 prices the configured default profile; profile rebinding happens on
        # the next session/mode assembly (spec §5.2).
        profile = cfg.agent.profiles.get(cfg.agent.default_profile)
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
        if window_tokens <= 0 and ctx.max_tokens <= 0:
            raise ConfigError(
                "compacting policy requires window_tokens or max_tokens > 0",
                key="agent.context",
                code="E_CONFIG",
            )
        try:
            policy = ContextPolicy(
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
            raise ConfigError(
                str(exc), key="agent.context", code="E_CONFIG_RANGE",
            ) from exc
        return builder, policy

    # -- modes --------------------------------------------------------------
    def _mode_sources(self, cfg: Optional[AppConfig] = None) -> tuple[ModeSource, ...]:
        cfg = cfg or self._current_config()
        sources: list[ModeSource] = [BuiltinModeSource()]
        if self.plugins.enabled:
            sources.append(PluginModeSource(self.plugins))
        sources.extend(self._extra_mode_sources)
        return tuple(sources)

    async def _build_mode_catalog(self, cfg: AppConfig) -> ModeCatalog:
        limits = ModeLimits(
            max_mode_bytes=cfg.agent.modes.max_mode_bytes,
            max_modes=cfg.agent.modes.max_modes,
        )
        return await load_mode_catalog(self._mode_sources(cfg), limits=limits)

    @staticmethod
    def _reserved_tool_names(cfg: AppConfig) -> frozenset[str]:
        """Host-owned tool names a plugin may never provide (§5.6)."""
        return frozenset({
            "read_file", "write_file", "edit_file", "list_dir", "bash",
            "read_image",
            "load_skill", "read_skill_resource",
            cfg.agent.subagents.tool_name,
            # Async ReAct reserved wrapper names (§5.5): plugins may never
            # occupy them even while the feature is disabled.
            *BACKGROUND_TOOL_NAMES,
        })

    def _base_tools(self, workspace: Workspace) -> list:
        cfg = self._tool_factory_cfg
        specs = [
            *make_file_tools(workspace),
            make_bash_tool(workspace, timeout=cfg.agent.tools.bash_timeout),
        ]
        if (
            cfg.agent.images.enabled
            and self.image_service is not None
            and self.image_service.available
        ):
            specs.extend(make_image_tools(
                workspace,
                self.image_service,
                cfg.agent.images,
                self._image_route_gate,
            ))
        specs.extend(self.plugins.tool_specs())
        return specs

    def _effective_route_modalities(self, session_id: str):
        """Return the effective route's declared modalities, or ``None``."""
        try:
            pinned = self.router.pinned(session_id)
            if pinned is not None:
                adapter_key, model = pinned
            else:
                cfg = self._current_config()
                handle = self._handles.get(session_id)
                profile = (
                    handle.profile
                    if handle is not None and handle.profile
                    else cfg.agent.default_profile
                )
                try:
                    llm = cfg.agent.profile(profile)
                except ConfigError:
                    return None
                adapter_key = profile_adapter_key(profile)
                model = llm.model
            if not self.llm_registry.has(adapter_key):
                return None
            adapter = self.llm_registry.get(adapter_key)
            capabilities = adapter.capabilities(model)
            return getattr(capabilities, "input_modalities", None)
        except Exception:  # noqa: BLE001 - a broken route is simply unsupported
            return None

    def _image_route_gate(self, session_id: str) -> bool:
        """True only when the session's effective exact route declares image input."""
        modalities = self._effective_route_modalities(session_id)
        return modalities is not None and "image" in modalities

    def _require_user_image_route(self, session_id: str) -> None:
        """Reject user image images only on explicitly text-only routes."""
        modalities = self._effective_route_modalities(session_id)
        if modalities is not None and "image" not in modalities:
            raise ImageUnsupportedError(
                "current model route does not accept image input; "
                "set input_modalities: [text, image] on the selected profile"
            )

    def user_images_enabled(self) -> bool:
        cfg = self._current_config()
        return bool(
            cfg.agent.images.enabled
            and self.image_service is not None
            and self.image_service.available
        )

    async def admit_user_image(
        self, session_id: str, data: bytes, *, name: Optional[str] = None,
    ) -> dict:
        """Validate, persist and return one user-uploaded image block."""
        if not self.user_images_enabled():
            raise ImageUnsupportedError(
                "image input is disabled or the attachment store is unavailable"
            )
        self._require_user_image_route(session_id)
        return await self.image_service.admit_bytes(
            data, filename_hint=name, session_id=session_id,
        )

    async def validate_user_image_blocks(
        self, session_id: str, blocks: Sequence[dict],
    ) -> list[dict]:
        """Validate user message image blocks against store limits and bytes."""
        if not self.user_images_enabled():
            raise ImageUnsupportedError(
                "image input is disabled or the attachment store is unavailable"
            )
        self._require_user_image_route(session_id)
        settings = self._current_config().agent.images
        if not isinstance(blocks, (list, tuple)) or not blocks:
            raise ImageInvalidError("at least one image block is required")
        if len(blocks) > int(settings.max_images_per_user_message):
            raise ImageTooLargeError(
                "too many images in user message: "
                f"{len(blocks)} > {settings.max_images_per_user_message}"
            )
        total = 0
        for block in blocks:
            if not isinstance(block, dict):
                raise ImageInvalidError("image block must be an object")
            problem = validate_image_block(
                block, require_metadata=True, strict_ref=True,
            )
            if problem is not None:
                raise ImageInvalidError(problem)
            total += int(block.get("bytes", 0))
        if total > int(settings.max_user_message_image_bytes):
            raise ImageTooLargeError(
                f"user message images total {total} bytes; "
                f"limit is {settings.max_user_message_image_bytes}"
            )
        normalised: list[dict] = []
        for block in blocks:
            _data, block_out = await self.image_service.resolve(block)
            normalised.append(block_out)
        return normalised

    # -- async ReAct assembly (§5.5 / §14) ---------------------------------
    def _background_targets(
        self, cfg: AppConfig, registry: ToolRegistry,
        subagent_tools: frozenset[str],
        *, workspace: Optional[Workspace] = None,
    ) -> list[str]:
        """Eligible ``start(tool, args)`` targets for one session's tool table.

        Eligibility is the intersection of the host authorization boundary
        (``agent.background.allow``), the live tool table, and the capability
        declaration ``ToolSpec.backgroundable``.  The configured subagent tool
        is eligible only when subagents are enabled **and** explicitly listed in
        ``allow`` (no implicit grant, §14.3).  A name that is neither in the
        live table nor a host-provided tool (mode-filtered) is a configuration
        typo: ``E_CONFIG_UNKNOWN_BACKGROUND_TOOL`` (§14.3).
        """
        settings = cfg.agent.background
        steering = cfg.agent.steering.enabled
        if not (settings.enabled or steering):
            return []
        subagent_name = cfg.agent.subagents.tool_name
        known: Optional[set[str]] = None
        if workspace is not None:
            known = {
                spec.name for spec in self._base_tools(workspace)
            }
            known.update(registry.names())
            # Skill loaders may be filtered out by the current mode; they are
            # still known host tools (and are not backgroundable).
            known.update({"load_skill", "read_skill_resource"})
            known.add(subagent_name)
        targets: list[str] = []
        for name in settings.allow:
            if name == subagent_name:
                if cfg.agent.subagents.enabled and name in subagent_tools:
                    targets.append(name)
                continue
            try:
                spec = registry.spec(name)
            except ToolUnavailable:
                continue
            except UnknownTool:
                if known is not None and name not in known:
                    if settings.enabled:
                        raise ConfigError(
                            f"unknown background tool {name!r}",
                            key="agent.background.allow",
                            code="E_CONFIG_UNKNOWN_BACKGROUND_TOOL",
                            hint="use a built-in backgroundable tool or the "
                                 "configured subagent tool name",
                        )
                    # Steering-only: the explicit ``start`` feature is off, so
                    # a stale allow entry is skipped instead of failing startup.
                    continue
                continue  # known tool filtered out by the current mode
            # v0.1 non-goal: plugin tools are not background targets, even if a
            # plugin spec sets the capability flag (§2.2 / §19 R6).
            if spec.backgroundable and spec.plugin_id is None:
                targets.append(name)
        return sorted(set(targets))

    def _compose_schemas(
        self, cfg: AppConfig, registry: ToolRegistry,
        subagent_tools: frozenset[str],
        *, workspace: Optional[Workspace] = None,
    ) -> tuple[Callable[[], list[dict]], frozenset[str], list[str]]:
        """Build the one schema provider used by every assembly/rebind path.

        Mode switches and rebinds must keep the background schemas; generating
        all three groups here is what prevents "the model suddenly cannot see
        its running tasks" after ``session.mode.set`` (§14.5).
        """
        subagent_name = cfg.agent.subagents.tool_name
        subagent_catalog = None
        if subagent_tools:
            from .subagents.catalog import SubagentCatalog
            if registry.has(subagent_name):
                raise ConfigError(
                    f"tool {subagent_name!r} is reserved for subagent "
                    "delegation and cannot be registered",
                    key="agent.subagents.tool_name",
                    code="E_CONFIG_TOOL_RESERVED",
                )
            registry.reserve(subagent_name)
            subagent_catalog = SubagentCatalog(cfg.agent.subagents)

        enabled = cfg.agent.background.enabled
        steering = cfg.agent.steering.enabled
        force_background = cfg.agent.subagents.force_background
        targets = self._background_targets(
            cfg, registry, subagent_tools, workspace=workspace,
        )
        # stop/list_tasks are management tools, not start targets: keep them
        # injected whenever either feature is on so a mode switch cannot strand
        # an already-running task (§14.5).  Explicit `start` still needs
        # ``background.enabled`` and a non-empty enum; steering creates tasks
        # on the model's behalf but does not expose the wrapper.
        include_start = enabled and bool(targets)
        include_manage = enabled or steering or force_background
        bg_schemas = (
            background_tool_schemas(
                targets if include_start else (),
                include_management=include_manage,
            )
            if include_manage else []
        )
        background_tools = (
            ({START_TOOL} if include_start else set())
            | ({STOP_TOOL, LIST_TOOL} if include_manage else set())
        )
        background_tools = frozenset(background_tools)

        def schemas() -> list[dict]:
            out = list(registry.schemas())
            if subagent_catalog is not None:
                out.append(subagent_catalog.schema())
            out.extend(bg_schemas)
            return out

        return schemas, background_tools, targets

    def _ensure_background_manager(
        self, cfg: AppConfig,
    ) -> Optional[BackgroundTaskManager]:
        """Build/refresh the manager when the feature is enabled (§8.1)."""
        settings = cfg.agent.background
        steering = cfg.agent.steering.enabled
        force_background = bool(cfg.agent.subagents.force_background)
        runtime = getattr(self, "tool_runtime", None)
        if runtime is not None:
            runtime.max_background_timeout = settings.max_timeout_s
        if not (settings.enabled or steering or force_background):
            if self.background is not None:
                self.background.settings_changed(settings, cfg.agent.subagents)
                self.background.steering_enabled = False
                self.background.force_background_subagents = False
            return self.background
        if self.background is None:
            manager = BackgroundTaskManager(
                self.bus,
                settings=settings,
                subagent_settings=cfg.agent.subagents,
                registry_for=self.tool_registries.for_session,
                session_kind=lambda session_id: (
                    self._handles[session_id].kind
                    if session_id in self._handles else None
                ),
                approvals=self.approvals,
                approval_policy=cfg.agent.tools.approval,
                approval_policy_for=self.approval_policy_for,
                auto_approve=cfg.agent.tools.auto_approve,
                artifacts=self.storage.artifacts,
                clock=time.time,
                subagent_settings_for=(
                    lambda: self._current_config().agent.subagents
                ),
                steering_enabled=steering,
                force_background_subagents=force_background,
            )
            manager.subscribe()
            self.background = manager
        else:
            self.background.settings_changed(settings, cfg.agent.subagents)
            self.background.steering_enabled = steering
            self.background.force_background_subagents = force_background
            self.background.approval_policy = cfg.agent.tools.approval
            self.background.auto_approve = frozenset(cfg.agent.tools.auto_approve)
        return self.background

    async def _drain_plugin_tools(
        self, plugin_id: str, names: tuple[str, ...], grace_ms: int,
    ) -> int:
        """Mark/quiesce plugin tools in every live registry, then drain (§8.5).

        Returns the total number of still-running calls across registries.
        Owner filtering is defensive: a quiescing plugin keeps its names until
        it is fully revoked, so ``owned`` should equal ``names``.
        """
        remaining = 0
        for session_id, handle in list(self._handles.items()):
            registry = handle.registry
            owned: list[str] = []
            for name in names:
                try:
                    spec = registry.spec(name)
                except (UnknownTool, ToolUnavailable):
                    continue
                if spec.plugin_id != plugin_id:
                    self._log({
                        "kind": "plugin",
                        "level": "warning",
                        "msg": f"plugin.tool_owner_mismatch: {name!r} in "
                               f"session {session_id!r} belongs to "
                               f"{spec.plugin_id!r}",
                        "ts": time.time(),
                        "session_id": session_id,
                    })
                    continue
                owned.append(name)
            if not owned:
                continue
            registry.mark_draining(owned)
            pending = await self.tool_runtime.drain(
                owned, timeout=max(0.0, grace_ms / 1000.0),
            )
            remaining += pending
            await registry.unregister_many(owned)
        return remaining

    @staticmethod
    def _mode_summary(
        resolution: ModeResolution, *, default: bool,
    ) -> ModeSummary:
        return ModeSummary(
            name=resolution.name,
            description=resolution.description,
            source_id=resolution.source_id,
            builtin=resolution.source_id == "builtin",
            default=default,
            digest=resolution.digest,
        )

    async def list_modes(self) -> list[ModeSummary]:
        """List available modes (builtin + enabled plugins), no prompt text."""
        cfg = self._current_config()
        catalog = await self._build_mode_catalog(cfg)
        default_name = cfg.agent.modes.default
        result: list[ModeSummary] = []
        for name in sorted(catalog.entries):
            entry = catalog.entries[name]
            result.append(ModeSummary(
                name=name,
                description=entry.definition.description,
                source_id=entry.source_id,
                builtin=entry.source_id == "builtin",
                default=name == default_name,
            ))
        return result

    async def mode_catalog(self) -> ModeCatalog:
        """The current catalog (used by Gateway ``mode.list`` diagnostics)."""
        return await self._build_mode_catalog(self._current_config())

    @staticmethod
    def _snapshot_digest(snapshot: ModeSnapshot) -> str:
        blob = json.dumps(
            snapshot.to_dict(), ensure_ascii=False, sort_keys=True,
            separators=(",", ":"),
        )
        return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()

    async def _mode_metadata(
        self,
        session_id: str,
        resolution: ModeResolution,
        cfg: AppConfig,
        metadata: dict,
    ) -> Optional[str]:
        """Write the mode snapshot artifact/inline and fill metadata.

        Returns the artifact ref (or ``None`` for the inline fallback).  The
        artifact write happens before the metadata upsert (I12).
        """
        payload = json.dumps(
            resolution.snapshot.to_dict(), ensure_ascii=False, sort_keys=True,
            separators=(",", ":"),
        )
        encoded = payload.encode("utf-8")
        cap = cfg.agent.modes.max_mode_bytes + 16 * 1024
        if len(encoded) > cap:
            raise ModeLimit(
                f"mode snapshot exceeds {cap} bytes",
                key="max_mode_bytes",
                context={"mode": resolution.name, "bytes": len(encoded)},
            )
        snapshot_ref: Optional[str] = None
        inline: Optional[str] = None
        artifacts = self.storage.artifacts
        if getattr(artifacts, "available", False):
            try:
                artifact = await artifacts.put(
                    encoded, mime="application/json", session_id=session_id,
                )
                snapshot_ref = artifact.ref
            except Exception as exc:  # noqa: BLE001 - inline fallback is valid
                inline = payload
                self._log({
                    "kind": "mode",
                    "level": "warning",
                    "msg": f"mode snapshot artifact failed; using inline: {exc}",
                    "ts": time.time(),
                    "session_id": session_id,
                })
        else:
            inline = payload
        metadata.update({
            "mode": resolution.name,
            "mode_digest": resolution.digest,
            "mode_source": resolution.source_id,
            "mode_snapshot": snapshot_ref,
            "mode_snapshot_inline": inline,
            "mode_tools_count": len(resolution.tool_specs),
            "mode_skills_count": len(resolution.filtered_skills),
        })
        return snapshot_ref

    async def _load_mode_snapshot(self, info: SessionInfo) -> Optional[ModeSnapshot]:
        metadata = dict(info.metadata or {})
        inline = metadata.get("mode_snapshot_inline")
        if inline:
            try:
                return ModeSnapshot.from_dict(json.loads(inline))
            except (TypeError, ValueError):
                return None
        ref = metadata.get("mode_snapshot")
        if not ref:
            return None
        artifacts = self.storage.artifacts
        if not getattr(artifacts, "available", False):
            return None
        key = ref[len("art:"):] if ref.startswith("art:") else ref
        try:
            data = await artifacts.get(key)
            return ModeSnapshot.from_dict(json.loads(data.decode("utf-8")))
        except Exception:  # noqa: BLE001 - missing/corrupt snapshot falls back
            return None

    def _resolution_from_snapshot(
        self,
        snapshot: ModeSnapshot,
        *,
        workspace: Workspace,
        full_skills: SkillCatalog,
        cfg: AppConfig,
        base_tools: Sequence,
    ) -> ModeResolution:
        """Rebuild a resolution from a session snapshot (§9.2)."""
        warnings: list[str] = []
        if snapshot.skills_enabled:
            filtered, skill_warnings = filter_catalog(
                full_skills,
                include=snapshot.skills_include,
                exclude=snapshot.skills_exclude,
            )
            warnings.extend(skill_warnings)
        else:
            filtered = build_catalog((), limits=full_skills.limits)

        loaders = {"load_skill", "read_skill_resource"}
        has_loaders = loaders.issubset(set(snapshot.resolved_tools))
        if filtered.entries and has_loaders:
            skill_specs = list(make_skill_tools(filtered))
        else:
            skill_specs = []
            if filtered.entries:
                warnings.append(
                    "skills loaders are not part of the snapshot; the index "
                    "is suppressed"
                )
                filtered = replace(filtered, index_text="")

        available = {spec.name: spec for spec in (*base_tools, *skill_specs)}
        selected = []
        for name in snapshot.resolved_tools:
            spec = available.get(name)
            if spec is None:
                warnings.append(f"mode tool {name!r} is no longer available")
                continue
            selected.append(spec)

        subagent_tools = (
            frozenset({cfg.agent.subagents.tool_name})
            if snapshot.subagent and cfg.agent.subagents.enabled
            else frozenset()
        )
        digest = self._snapshot_digest(snapshot)
        return ModeResolution(
            name=snapshot.name,
            description=snapshot.description,
            source_id=snapshot.source_id,
            digest=digest,
            snapshot=snapshot,
            system_prompt=snapshot.system_prompt,
            environment_block=snapshot.environment_block,
            tool_specs=tuple(selected),
            subagent_tools=subagent_tools,
            filtered_skills=filtered,
            tool_names=tuple(spec.name for spec in selected),
            skill_names=tuple(entry.name for entry in filtered.entries),
            warnings=tuple(warnings),
        )

    async def set_mode(
        self, session_id: str, mode: str, *, trace_id: Optional[str] = None,
    ) -> SessionHandle:
        """Switch one root session while it is idle (§9.3/§10)."""
        handle = self._handles.get(session_id)
        if handle is None:
            handle = await self.ensure_session(session_id)
        if handle.kind != "root":
            raise ConfigError(
                f"session {session_id!r} is a subagent session",
                key="session_id", code="E_SESSION_SUBAGENT",
            )

        cfg = self._current_config()
        lock = self._mode_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            handle = self._handles.get(session_id)
            if handle is None:
                raise SessionNotFound(session_id)
            state = handle.agent.state
            if (
                state.phase != phases.IDLE
                or state.pending
                or state.pending_compaction is not None
                or state.interrupt_pending
                or self.approvals.pending_ids(session_id)
            ):
                raise ConfigError(
                    f"session is busy (phase={state.phase!r}); wait for the "
                    "round to finish or interrupt it",
                    key="mode", code="E_MODE_BUSY",
                    hint="retry after the current round completes",
                )

            workspace = (
                self._workspace_by_session.get(session_id)
                or handle.workspace
            )
            full_skills = self._skill_catalogs.get(session_id)
            if full_skills is None:
                full_skills = await self._build_skill_catalog(cfg, workspace)
                self._skill_catalogs[session_id] = full_skills
            catalog = await self._build_mode_catalog(cfg)
            entry = catalog.get(mode)
            if entry is None:
                raise ConfigError(
                    f"mode {mode!r} not found",
                    key="mode", code="E_MODE_NOT_FOUND",
                    hint=(
                        "available modes: "
                        f"{', '.join(sorted(catalog.entries))}"
                    ),
                )
            try:
                resolution = resolve_mode(
                    entry.definition,
                    workspace=workspace,
                    full_skills=full_skills,
                    base_tools=self._base_tools(workspace),
                    subagent_enabled=cfg.agent.subagents.enabled,
                    subagent_tool_name=cfg.agent.subagents.tool_name,
                    limits=ModeLimits(
                        max_mode_bytes=cfg.agent.modes.max_mode_bytes,
                        max_modes=cfg.agent.modes.max_modes,
                    ),
                )
            except ModeError as exc:
                raise ConfigError(
                    str(exc), key=exc.key, code=exc.code, hint=exc.hint,
                ) from exc

            current = handle.mode_binding
            if current is not None and current.digest == resolution.digest:
                self._log({
                    "kind": "mode",
                    "level": "debug",
                    "msg": f"mode refresh is a no-op ({mode})",
                    "ts": time.time(),
                    "session_id": session_id,
                })
                return handle

            registry = ToolRegistry()
            await registry.register_many(resolution.tool_specs)
            builder, policy = self._context_settings(
                cfg,
                system_prompt=resolution.system_prompt,
                environment_block=resolution.environment_block,
                skill_index=resolution.filtered_skills.index_text,
                window_resolver=self._window_resolver,
            )
            subagent_tools = resolution.subagent_tools
            schemas, background_tools, targets = self._compose_schemas(
                cfg, registry, subagent_tools, workspace=workspace,
            )
            self._ensure_background_manager(cfg)
            if subagent_tools:
                self._ensure_orchestrator()
            subagent_name = cfg.agent.subagents.tool_name
            promotable_tools = (
                frozenset(
                    name for name in targets if name != subagent_name
                ) if cfg.agent.steering.enabled else frozenset()
            )

            info = await self.service.get_session(session_id)
            if info is None:
                raise SessionNotFound(session_id)
            metadata = dict(info.metadata or {})
            try:
                snapshot_ref = await self._mode_metadata(
                    session_id, resolution, cfg, metadata,
                )
            except ModeError as exc:
                raise ConfigError(
                    str(exc), key=exc.key, code=exc.code, hint=exc.hint,
                ) from exc
            updated_info = replace(info, metadata=metadata)

            from_digest = current.digest if current is not None else ""
            from_name = (
                current.resolution.name if current is not None
                else (handle.mode.name if handle.mode is not None else "")
            )

            async def commit() -> None:
                await self.storage.catalog.upsert_session(updated_info)
                self.tool_registries.install(session_id, registry)

            try:
                await handle.agent.rebind(
                    ctx_builder=builder,
                    context_policy=policy,
                    schemas=schemas,
                    subagent_tools=subagent_tools,
                    background_tools=background_tools,
                    steering=cfg.agent.steering.enabled,
                    promotable_tools=promotable_tools,
                    commit=commit,
                )
            except AgentBusy as exc:
                raise ConfigError(
                    str(exc), key="mode", code="E_MODE_BUSY",
                ) from exc
            except ModeError as exc:
                raise ConfigError(
                    str(exc), key=exc.key, code=exc.code, hint=exc.hint,
                ) from exc

            self._active_skill_catalogs[session_id] = (
                resolution.filtered_skills
            )
            mode_summary = self._mode_summary(
                resolution,
                default=(resolution.name == cfg.agent.modes.default),
            )
            binding = ModeBinding(
                resolution=resolution,
                registry=registry,
                schemas=schemas,
                ctx_builder=builder,
                context_policy=policy,
                snapshot_ref=snapshot_ref,
            )
            handle.registry = registry
            handle.mode = mode_summary
            handle.mode_binding = binding
            handle.warnings = resolution.warnings

            payload = {
                "from": from_name,
                "to": resolution.name,
                "from_digest": from_digest,
                "to_digest": resolution.digest,
                "source": resolution.source_id,
                "snapshot_ref": snapshot_ref,
                "refresh": resolution.name == from_name,
            }
            try:
                await self.bus.publish(Event.create(
                    "system.mode.changed",
                    payload,
                    session_id=session_id,
                    trace_id=trace_id,
                ))
            except Exception as exc:  # noqa: BLE001 - observability only
                self._log({
                    "kind": "mode",
                    "level": "warning",
                    "msg": f"system.mode.changed publish failed: {exc}",
                    "ts": time.time(),
                    "session_id": session_id,
                })
            return handle

    def _skill_sources(
        self, cfg: AppConfig, workspace: Workspace
    ) -> tuple[SkillSource, ...]:
        """Build the host-configured source list (the plugin seam is future)."""
        settings = cfg.agent.skills
        if not settings.enabled:
            return ()
        sources: list[SkillSource] = []
        for directory in settings.system_dirs:
            sources.append(DirectorySkillSource(
                Path(directory).expanduser(), SOURCE_USER, PRIORITY_USER,
                missing_ok=True,
            ))
        for directory in settings.extra_dirs:
            sources.append(DirectorySkillSource(
                Path(directory).expanduser(), SOURCE_EXTRA, PRIORITY_EXTRA,
                missing_ok=False,
            ))
        if settings.allow_project:
            sources.append(DirectorySkillSource(
                workspace.root / settings.project_dir,
                SOURCE_PROJECT, PRIORITY_PROJECT, missing_ok=True,
            ))
        if self.plugins.enabled:
            sources.append(PluginSkillSource(self.plugins))
        return tuple(sources)

    async def _build_skill_catalog(
        self, cfg: AppConfig, workspace: Workspace
    ) -> SkillCatalog:
        settings = cfg.agent.skills
        limits = SkillLimits(
            max_result_bytes=min(
                settings.max_result_bytes, DEFAULT_INLINE_LIMIT - 512
            ),
            max_skill_bytes=settings.max_skill_bytes,
            max_resource_bytes=settings.max_resource_bytes,
            max_resources_per_skill=settings.max_resources_per_skill,
            max_index_bytes=settings.max_index_bytes,
            max_skills=settings.max_skills,
            max_catalog_bytes=settings.max_catalog_bytes,
        )
        return await load_catalog(
            self._skill_sources(cfg, workspace),
            limits=limits,
            max_catalog_bytes=settings.max_catalog_bytes,
            max_index_bytes=settings.max_index_bytes,
            max_skills=settings.max_skills,
        )

    @staticmethod
    def _budget(cfg: AppConfig) -> Budget:
        budget = cfg.agent.budget
        return Budget(
            tokens=budget.tokens,
            usd=budget.usd,
            wall_ms=budget.wall_ms,
            rounds=budget.rounds,
            started_ms=time.time(),
        )

    def _make_tools(self, workspace: Workspace) -> list:
        specs = [*self._base_tools(workspace)]
        catalog = (
            self._active_skill_catalogs.get(workspace.session_id)
            or self._skill_catalogs.get(workspace.session_id)
        )
        if catalog:
            specs.extend(make_skill_tools(catalog))
        return specs

    def _workspace_for(self, session_id: str) -> Workspace:
        workspace = self._workspace_by_session.get(session_id)
        if workspace is None:
            raise SessionNotFound(session_id)
        return workspace

    def _log(self, record: dict) -> None:
        """Best-effort structured record (custom buses may not expose emit_log)."""
        emit = getattr(self.bus, "emit_log", None)
        if emit is not None:
            emit(record)

    def _warn_unclosed_context_transactions(
        self, session_id: str, events: Sequence[Event],
    ) -> None:
        """Log WAL start facts that never received a terminal (spec §13.3).

        This is recovery diagnostics, not a WAL fact: it never publishes, never
        mutates state, and never blocks a new transaction.  ``detected_at`` is
        host-owned because the reducer has no clock.
        """
        detected_at = time.time()
        for item in find_unclosed_compactions(events):
            self._log({
                "kind": "context.compaction",
                "level": "warning",
                "msg": "unclosed context compaction; the view is unchanged",
                "session_id": session_id,
                **item,
                "detected_at": detected_at,
            })
        for item in find_unclosed_reductions(events):
            self._log({
                "kind": "context.reduction",
                "level": "warning",
                "msg": "unclosed context reduction; the view is unchanged",
                "session_id": session_id,
                **item,
                "detected_at": detected_at,
            })

    # -- lifecycle ----------------------------------------------------------
    async def start(self) -> "AgentHost":
        """Start the bus dispatch loop, plugins and the lease heartbeat (idempotent)."""
        if self._llm_unsub is None:
            self._llm_unsub = self.bus.on_any(self._on_any_event)
        if self._bus_task is None:
            self._bus_task = asyncio.create_task(self.bus.run())
        if not self._started:
            # Plugins load before any session can be opened (§13.1).
            await self.plugins.start()
            self._started = True
        if self.lease_manager is not None and self._heartbeat_task is None:
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        return self

    async def _heartbeat_loop(self) -> None:
        """Renew every live session lease until shutdown."""
        interval = float(getattr(self.lease_manager, "heartbeat_interval", 10.0))
        while True:
            await asyncio.sleep(max(1.0, interval))
            for session_id, handle in list(self._handles.items()):
                if not handle.lease_owned:
                    continue  # a child is covered by the parent's lease
                try:
                    lease = await self.lease_manager.heartbeat(session_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - a lease blip must not kill the host
                    self._log({
                        "kind": "lease_heartbeat_error",
                        "level": "warning",
                        "msg": f"session {session_id}: {type(exc).__name__}: {exc}",
                        "ts": time.time(),
                        "session_id": session_id,
                    })
                    continue
                if lease is None:
                    # Someone else took over (stale takeover) or the record
                    # vanished; stop reducing immediately (§6.1 single writer).
                    self._log({
                        "kind": "lease_lost",
                        "level": "warning",
                        "msg": f"session {session_id}: lease is no longer owned by this process",
                        "ts": time.time(),
                        "session_id": session_id,
                    })
                    self.close_session(session_id)

    async def close(self) -> None:
        """Unsubscribe every agent, stop the bus and close the storage."""
        if self._closed:
            return
        self._closed = True
        if self._llm_unsub is not None:
            self._llm_unsub()
            self._llm_unsub = None
        self._pending_llm_reapply.clear()
        self._llm_reconcile_inflight.clear()
        heartbeat, self._heartbeat_task = self._heartbeat_task, None
        if heartbeat is not None:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
        if self.orchestrator is not None:
            await self.orchestrator.close()
        for session_id in list(self._handles):
            self.close_session(session_id)
        # Background tasks get one last best-effort terminal while the bus is
        # still alive, then the manager stops accepting starts (§8.11).
        if self.background is not None:
            await self.background.close()
        # Plugins unload while the bus can still carry lifecycle events (§13.5).
        await self.plugins.close()
        self.bus.stop()
        await self.bus.close()
        task, self._bus_task = self._bus_task, None
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self.run_logger.close()          # flush deltas after dispatch has drained
        if self.storage.wal is not self.bus.wal:
            with contextlib.suppress(Exception):
                await self.storage.wal.close()
        close = getattr(self.results, "close", None)
        if close is not None:
            result = close()
            if hasattr(result, "__await__"):
                with contextlib.suppress(Exception):
                    await result
        self.compactor.close()
        self.reducer.close()

    async def __aenter__(self) -> "AgentHost":
        return await self.start()

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    # -- session lifecycle --------------------------------------------------
    async def open_session(
        self, options: SessionOptions, *, profile: Optional[str] = None
    ) -> SessionHandle:
        """Open (or resume) one session and return its live handle.

        ``profile`` is the *explicit* choice from ``session.create``; ``None``
        means "use the persisted profile, else ``agent.default_profile``".
        Creating a session snapshots the current effective agent configuration.
        """
        cfg = self._current_config()
        self._ensure_llm_routing(cfg)
        self._tool_factory_cfg = cfg
        self.tool_runtime.approval_policy = cfg.agent.tools.approval
        self.tool_runtime.auto_approve = frozenset(cfg.agent.tools.auto_approve)
        self.tool_runtime.max_background_timeout = cfg.agent.background.max_timeout_s
        session_id = options.session_id or uuid7()

        async with self._registry_lock:
            handle = self._handles.get(session_id)
            if handle is not None:
                if handle.kind == "subagent":
                    raise ConfigError(
                        f"session {session_id!r} is a subagent session; "
                        "it is driven by its parent's orchestrator",
                        key="session_id", code="E_SESSION_SUBAGENT",
                    )
                return handle

            info = await self.service.get_session(session_id)
            if info is not None and info.kind == "subagent":
                raise ConfigError(
                    f"session {session_id!r} is a subagent session; "
                    "it is driven by its parent's orchestrator",
                    key="session_id", code="E_SESSION_SUBAGENT",
                )
            if info is None:
                explicit = profile or options.profile
                chosen = explicit or cfg.agent.default_profile
                try:
                    llm = cfg.agent.profile(chosen)
                except ConfigError as exc:
                    raise ConfigError(
                        str(exc), key="profile", code=E_PROFILE_NOT_FOUND,
                        hint=exc.hint,
                    ) from exc
                digest = profile_digest(chosen, llm)
                user_metadata = {
                    key: value
                    for key, value in dict(options.metadata).items()
                    if key not in _RESERVED_METADATA
                }
                metadata = {
                    **user_metadata,
                    "profile": chosen,
                    "profile_explicit": bool(explicit),
                    "config_digest": digest,
                }
                info = await self.service.create_session(
                    session_id,
                    title=options.title,
                    workspace=str(options.workspace),
                    metadata=metadata,
                )
                return await self._activate(
                    info, chosen, cfg, digest, (), mode=options.mode,
                    created_here=True,
                )

            # -- resume: workspace and profile are session-scoped facts -----
            warnings: list[str] = []
            persisted = info.workspace
            if not persisted:
                raise ConfigError(
                    f"session {session_id!r} has no workspace",
                    key="workspace", code=E_SESSION_WORKSPACE,
                )
            if Path(persisted) != Path(options.workspace):
                warnings.append(
                    f"ignoring workspace {str(options.workspace)!r}; "
                    f"session is bound to {persisted!r}"
                )
            # Implicit sessions follow the *current* agent.default_profile;
            # explicit ones stay on the profile they chose.  Legacy sessions
            # without the flag: old "default" was implicit, other names were
            # explicit (§3.3).
            explicit = profile or options.profile
            persisted = info.metadata.get("profile")
            persisted_explicit = info.metadata.get("profile_explicit")
            if explicit:
                chosen, explicit_flag = explicit, True
            elif persisted_explicit is False:
                chosen, explicit_flag = cfg.agent.default_profile, False
            elif persisted and persisted_explicit is None and persisted == "default":
                chosen, explicit_flag = cfg.agent.default_profile, False
            elif persisted:
                chosen, explicit_flag = persisted, True
            else:
                chosen, explicit_flag = cfg.agent.default_profile, False
            try:
                llm = cfg.agent.profile(chosen)
            except ConfigError as exc:
                raise ConfigError(
                    str(exc), key="profile", code=E_PROFILE_NOT_FOUND,
                    hint=exc.hint,
                ) from exc
            digest = profile_digest(chosen, llm)
            stored_digest = info.metadata.get("config_digest")
            previous_profile = persisted
            if previous_profile is not None:
                previous_profile = str(previous_profile)
            # Upgrading a legacy session's missing ``profile_explicit`` flag is
            # bookkeeping, not a profile change: only the alias decides whether
            # a contents-change warning is meaningful.  Keeping the two
            # separate is what restores that warning for legacy explicit
            # sessions on their first resume.
            profile_changed = persisted != chosen
            explicit_upgraded = persisted_explicit is not explicit_flag
            if stored_digest and stored_digest != digest and not profile_changed:
                # Same pin, different contents.  Only then is a warning true:
                # an implicit session following a moved default neither keeps
                # a pin nor needs one reported as changed.
                if explicit_flag:
                    warnings.append(
                        "agent configuration changed since the session was "
                        f"created ({stored_digest} -> {digest}); the "
                        "provider/model pin is kept"
                    )
                else:
                    warnings.append(
                        "agent configuration changed since the session was "
                        f"created ({stored_digest} -> {digest}); the session "
                        "follows the updated default"
                    )
            if profile_changed or explicit_upgraded or stored_digest != digest:
                # Metadata records what this activation actually resolved
                # (the pin and the contents behind it), so the next resume
                # starts from a consistent digest.
                info = replace(info, metadata={
                    **info.metadata,
                    "profile": chosen,
                    "profile_explicit": explicit_flag,
                    "config_digest": digest,
                })
                await self.storage.catalog.upsert_session(info)
            persisted_mode = info.metadata.get("mode")
            if (
                options.mode is not None
                and persisted_mode is not None
                and options.mode != persisted_mode
            ):
                raise ConfigError(
                    f"session mode is {persisted_mode!r}; open the session, "
                    "then call session.mode.set",
                    key="mode",
                    code="E_MODE_IMMUTABLE",
                )
            handle = await self._activate(
                info, chosen, cfg, digest, tuple(warnings), mode=options.mode,
            )
            if previous_profile != chosen or stored_digest != digest:
                # The resume may have changed the binding without a switch
                # command: an explicit override on an existing id, a moved
                # default for an implicit session, or edited profile contents.
                # Replay-based clients only see ``system.profile.changed``, so
                # record it or they would keep the older WAL value (M5).
                await self._publish_profile_changed(
                    session_id,
                    previous=previous_profile,
                    profile=chosen,
                    previous_digest=(
                        stored_digest if isinstance(stored_digest, str) else None
                    ),
                    digest=digest,
                    llm=llm,
                )
            return handle

    async def ensure_session(
        self, session_id: str, *, profile: Optional[str] = None
    ) -> SessionHandle:
        """Open an existing session from its persisted workspace."""
        handle = self._handles.get(session_id)
        if handle is not None:
            if handle.kind == "subagent":
                raise ConfigError(
                    f"session {session_id!r} is a subagent session; "
                    "it is driven by its parent's orchestrator",
                    key="session_id", code="E_SESSION_SUBAGENT",
                )
            return handle
        info = await self.service.get_session(session_id)
        if info is None:
            raise SessionNotFound(session_id)
        if info.kind == "subagent":
            raise ConfigError(
                f"session {session_id!r} is a subagent session; "
                "it is driven by its parent's orchestrator",
                key="session_id", code="E_SESSION_SUBAGENT",
            )
        if not info.workspace:
            raise ConfigError(
                f"session {session_id!r} has no workspace",
                key="workspace", code=E_SESSION_WORKSPACE,
            )
        options = SessionOptions(
            session_id=session_id,
            workspace=info.workspace,
            profile=None,
            title=info.title,
            metadata=info.metadata,
        )
        return await self.open_session(options, profile=profile)

    async def _replace_session_profile(
        self,
        session_id: str,
        handle: SessionHandle,
        *,
        profile: str,
        explicit: bool,
        llm,
        digest: str,
        trace_id: Optional[str] = None,
    ) -> None:
        """Rewrite one idle session's profile surface; caller holds the lock."""
        previous = handle.profile
        previous_digest = handle.config_digest
        info = await self.service.get_session(session_id)
        if info is None:
            raise SessionNotFound(session_id)
        info = replace(info, metadata={
            **info.metadata,
            "profile": profile,
            "profile_explicit": explicit,
            "config_digest": digest,
        })

        async def commit() -> None:
            await self.storage.catalog.upsert_session(info)

        await handle.agent.rebind(model=profile, commit=commit)
        self.router.transplant(
            session_id, profile_adapter_key(profile), llm.model,
        )
        handle.profile = profile
        handle.config_digest = digest
        handle.agent.state.config_digest = digest
        try:
            # Persist the digest immediately: a resume restores the last
            # checkpoint, and a stale one would warn "config_digest
            # differs" forever even though the metadata is current.
            self.storage.checkpointer.maybe_snapshot(
                handle.agent.state, force=True,
            )
        except Exception as exc:  # noqa: BLE001 - observability only
            self._log({
                "kind": "profile",
                "level": "warning",
                "msg": f"profile switch checkpoint failed: {exc}",
                "ts": time.time(),
                "session_id": session_id,
            })

        await self._publish_profile_changed(
            session_id,
            previous=previous,
            profile=profile,
            previous_digest=previous_digest,
            digest=digest,
            llm=llm,
            trace_id=trace_id,
        )

    async def _publish_profile_changed(
        self,
        session_id: str,
        *,
        previous: Optional[str],
        profile: str,
        previous_digest: Optional[str],
        digest: str,
        llm,
        trace_id: Optional[str] = None,
    ) -> None:
        """Record a binding change in the session log; failure is not fatal.

        Replay-based clients derive ``profile`` from this event, so any path
        that rewrites the binding (an explicit switch, a hot apply, or a
        resume override) must go through here.
        """
        try:
            await self.bus.publish(Event.create(
                "system.profile.changed",
                {
                    "from": previous,
                    "to": profile,
                    "from_digest": previous_digest,
                    "to_digest": digest,
                    "provider": llm.provider,
                    "model": llm.model,
                },
                session_id=session_id,
                trace_id=trace_id,
            ))
        except Exception as exc:  # noqa: BLE001 - observability only
            self._log({
                "kind": "profile",
                "level": "warning",
                "msg": f"system.profile.changed publish failed: {exc}",
                "ts": time.time(),
                "session_id": session_id,
            })

    async def switch_session_profile(
        self, session_id: str, profile: str, *,
        trace_id: Optional[str] = None,
    ) -> SessionHandle:
        """Explicitly switch one idle root session's provider/model (I25).

        This is the one user-driven alternative to the config-level
        ``agent.default_profile`` pointer: the new alias applies from the next
        turn, the router pin moves via :meth:`LlmRouter.transplant`, and the
        session is marked ``profile_explicit`` so resume keeps the choice.
        """
        handle = self._handles.get(session_id)
        if handle is None:
            handle = await self.ensure_session(session_id)
        if handle.kind != "root":
            raise ConfigError(
                f"session {session_id!r} is a subagent session",
                key="session_id", code="E_SESSION_SUBAGENT",
            )

        cfg = self._current_config()
        self._ensure_llm_routing(cfg)
        try:
            llm = cfg.agent.profile(profile)
        except ConfigError as exc:
            raise ConfigError(
                str(exc), key="profile", code=E_PROFILE_NOT_FOUND,
                hint=exc.hint,
            ) from exc
        if not self.llm_registry.has(profile_adapter_key(profile)):
            raise ConfigError(
                f"provider {llm.provider!r} for profile {profile!r} is not "
                "available (missing API key or SDK)",
                key="profile", code=E_PROFILE_UNAVAILABLE,
                hint="configure the provider's API key, then retry",
            )
        digest = profile_digest(profile, llm)

        # Reuse the mode lock: mode and profile switches rewrite the same
        # host-owned surface and must not interleave.
        lock = self._mode_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            handle = self._handles.get(session_id)
            if handle is None:
                raise SessionNotFound(session_id)
            previous = handle.profile
            previous_digest = handle.config_digest
            if previous == profile and previous_digest == digest:
                return handle
            if not self._session_idle(session_id, handle):
                state = handle.agent.state
                raise ConfigError(
                    f"session is busy (phase={state.phase!r}); wait for the "
                    "round to finish or interrupt it",
                    key="profile", code=E_PROFILE_BUSY,
                    hint="retry after the current round completes",
                )

            try:
                await self._replace_session_profile(
                    session_id, handle, profile=profile, explicit=True,
                    llm=llm, digest=digest, trace_id=trace_id,
                )
            except AgentBusy as exc:
                raise ConfigError(
                    str(exc), key="profile", code=E_PROFILE_BUSY,
                ) from exc
            return handle

    async def _acquire_lease(self, session_id: str):
        """Take the cross-process writer lease (or raise :class:`SessionLocked`)."""
        if self.lease_manager is None:
            return None
        try:
            return await self.lease_manager.acquire(session_id, endpoint=self.endpoint)
        except Exception as exc:  # noqa: BLE001 - structural lease errors
            owner = getattr(exc, "lease", None)
            if owner is not None:
                raise SessionLocked(
                    session_id,
                    owner.to_dict() if hasattr(owner, "to_dict") else None,
                ) from exc
            raise

    def _release_lease(self, session_id: str) -> None:
        if self.lease_manager is None:
            return
        with contextlib.suppress(Exception):
            self.lease_manager.release(session_id)

    async def acquire_session_lease(self, session_id: str) -> None:
        """Take the writer lease without activating the session's agent."""
        await self._acquire_lease(session_id)

    def release_session_lease(self, session_id: str) -> None:
        """Release a lease taken by :meth:`acquire_session_lease` (idempotent)."""
        self._release_lease(session_id)

    async def _activate(
        self,
        info: SessionInfo,
        profile: str,
        cfg: AppConfig,
        digest: str,
        warnings: tuple[str, ...],
        *,
        mode: Optional[str] = None,
        created_here: bool = False,
    ) -> SessionHandle:
        if info.kind == "subagent":
            raise ConfigError(
                f"session {info.session_id!r} is a subagent session",
                key="session_id", code="E_SESSION_SUBAGENT",
            )
        # ★ One live reducer per session, process-wide and machine-wide (§6.1).
        await self._acquire_lease(info.session_id)
        try:
            # Only the lease owner may mutate the child catalogue; doing this
            # before the lease could mark another process's live children as
            # interrupted.
            await self.reconcile_children(info.session_id)
            workspace = Workspace(root=info.workspace, session_id=info.session_id)
            self._workspace_by_session[info.session_id] = workspace
            catalog = await self._build_skill_catalog(cfg, workspace)
            self._skill_catalogs[info.session_id] = catalog

            mode_catalog = await self._build_mode_catalog(cfg)
            metadata = dict(info.metadata or {})
            if created_here:
                for key in _RESERVED_METADATA:
                    metadata.pop(key, None)
                persisted_mode = None
                snapshot = None
            else:
                persisted_mode = metadata.get("mode")
                snapshot = await self._load_mode_snapshot(info)
            if (
                mode is not None
                and persisted_mode is not None
                and mode != persisted_mode
            ):
                raise ConfigError(
                    f"session mode is {persisted_mode!r}; open the session, "
                    "then call session.mode.set",
                    key="mode", code="E_MODE_IMMUTABLE",
                )
            mode_name = mode or persisted_mode or cfg.agent.modes.default
            if mode is None and persisted_mode is None:
                warnings = (
                    *warnings,
                    f"legacy session: mode defaulted to {mode_name!r}",
                )
            if snapshot is not None:
                resolution = self._resolution_from_snapshot(
                    snapshot,
                    workspace=workspace,
                    full_skills=catalog,
                    cfg=cfg,
                    base_tools=self._base_tools(workspace),
                )
            else:
                entry = mode_catalog.get(mode_name)
                if entry is None:
                    invalid = next(
                        (issue for issue in mode_catalog.invalid
                         if issue.name == mode_name),
                        None,
                    )
                    detail = (
                        f" ({invalid.code}: {invalid.error})"
                        if invalid is not None else ""
                    )
                    raise ConfigError(
                        f"mode {mode_name!r} not found{detail}",
                        key="mode", code="E_MODE_NOT_FOUND",
                        hint=(
                            "available modes: "
                            f"{', '.join(sorted(mode_catalog.entries))}"
                        ),
                    )
                resolution = resolve_mode(
                    entry.definition,
                    workspace=workspace,
                    full_skills=catalog,
                    base_tools=self._base_tools(workspace),
                    subagent_enabled=cfg.agent.subagents.enabled,
                    subagent_tool_name=cfg.agent.subagents.tool_name,
                    limits=ModeLimits(
                        max_mode_bytes=cfg.agent.modes.max_mode_bytes,
                        max_modes=cfg.agent.modes.max_modes,
                    ),
                )
                stored_mode_digest = metadata.get("mode_digest")
                if (
                    stored_mode_digest
                    and stored_mode_digest != resolution.digest
                ):
                    warnings = (
                        *warnings,
                        "mode changed since the session was created; the "
                        "current definition is used",
                    )

            warnings = (*warnings, *catalog.warnings, *resolution.warnings)
            for warning in catalog.warnings:
                self._log({
                    "kind": "skills_catalog",
                    "level": "warning",
                    "msg": warning,
                    "ts": time.time(),
                    "session_id": info.session_id,
                })

            registry = ToolRegistry()
            await registry.register_many(resolution.tool_specs)
            self.tool_registries.install(info.session_id, registry)
            self._active_skill_catalogs[info.session_id] = (
                resolution.filtered_skills
            )
            builder, policy = self._context_settings(
                cfg,
                system_prompt=resolution.system_prompt,
                environment_block=resolution.environment_block,
                skill_index=resolution.filtered_skills.index_text,
                window_resolver=self._window_resolver,
            )

            current_digest = catalog.digest if catalog.entries else ""
            stored_digest = metadata.get("skills_digest")
            if stored_digest is not None and stored_digest != current_digest:
                warnings = (*warnings,
                            "skills changed since the session was created "
                            f"({str(stored_digest)[:12] or 'none'} -> "
                            f"{current_digest[:12] or 'none'}); the new snapshot is used")
            metadata["skills_digest"] = current_digest
            metadata["skills_count"] = len(catalog)
            plugins_digest = self.plugins.inventory_digest()
            stored_plugins = metadata.get("plugins_digest")
            if stored_plugins is not None and stored_plugins != plugins_digest:
                warnings = (*warnings,
                            "plugin.inventory_changed: active plugins differ "
                            "from the session snapshot; the current set is used")
            metadata["plugins_digest"] = plugins_digest
            metadata["plugins_count"] = len(self.plugins.inventory())
            snapshot_ref = await self._mode_metadata(
                info.session_id, resolution, cfg, metadata,
            )
            info = replace(info, metadata=metadata)
            await self.storage.catalog.upsert_session(info)

            budget = self._budget(cfg)
            subagent_tools = resolution.subagent_tools
            subagent_settings = cfg.agent.subagents
            schemas, background_tools, targets = self._compose_schemas(
                cfg, registry, subagent_tools, workspace=workspace,
            )
            background_cfg = cfg.agent.background
            steering_cfg = cfg.agent.steering
            subagent_name = cfg.agent.subagents.tool_name
            promotable_tools = (
                frozenset(
                    name for name in targets if name != subagent_name
                ) if steering_cfg.enabled else frozenset()
            )
            # The manager must exist before the first start event can be
            # published; an enabled feature with no eligible target simply
            # injects no schema (§5.5).
            manager = self._ensure_background_manager(cfg)
            kwargs = {
                "model": profile,
                "schemas": schemas,
                "budget": budget,
                "ctx_builder": builder,
                "context_policy": policy,
                "subagent_tools": subagent_tools,
                "background_tools": background_tools,
                "steering": steering_cfg.enabled,
                "force_background_subagents":
                    cfg.agent.subagents.force_background,
                "promotable_tools": promotable_tools,
                "auto_continue": background_cfg.auto_continue,
                "cancel_on_interrupt": background_cfg.cancel_on_interrupt,
            }

            # Restore approvals before closing/reducing the half-round: the calls
            # the gate still owns must be excluded from the "interrupted" sweep.
            events = await self.bus.replay(session_id=info.session_id)
            artifacts = self.storage.artifacts
            if artifacts is None:
                artifacts = NullArtifactStore()
            # Both the gate and the manager inspect call_id/args at the payload
            # top level; the bus replaces an oversized payload with an artifact
            # envelope, so hydrate once and reuse (§8.10 / §9.6).
            events = await hydrate_events(events, artifacts)
            self.approvals.restore(info.session_id, events)
            pending = self.approvals.pending_ids(info.session_id)

            checkpoint = self.storage.checkpointer.latest(info.session_id)
            if checkpoint is not None or events:
                agent = await Agent.restore(
                    self.bus,
                    self.storage.checkpointer,
                    session_id=info.session_id,
                    pending_approvals=pending,
                    **kwargs,
                )
                if agent.state.config_digest and agent.state.config_digest != digest:
                    if metadata.get("config_digest") == digest:
                        # The metadata is already at the current configuration
                        # (a switch persisted it, or a checkpoint written
                        # before that fix): adopt it instead of warning
                        # forever, and persist so the next resume is clean.
                        agent.state.config_digest = digest
                        try:
                            self.storage.checkpointer.maybe_snapshot(
                                agent.state, force=True,
                            )
                        except Exception as exc:  # noqa: BLE001 - observability only
                            self._log({
                                "kind": "session",
                                "level": "warning",
                                "msg": (
                                    f"config digest adoption checkpoint "
                                    f"failed: {exc}"
                                ),
                                "ts": time.time(),
                                "session_id": info.session_id,
                            })
                    else:
                        warnings = (*warnings,
                                    "checkpoint config_digest differs from the current configuration")
                elif not agent.state.config_digest:
                    agent.state.config_digest = digest
            else:
                agent = Agent(
                    self.bus,
                    session_id=info.session_id,
                    checkpointer=self.storage.checkpointer,
                    auto_subscribe=False,
                    **kwargs,
                )
                agent.state.config_digest = digest
                agent.subscribe()

            # Recovery never re-runs a transaction; an orphaned start fact is
            # visible as a divergence warning instead (spec §13.3).
            self._warn_unclosed_context_transactions(info.session_id, events)

            mode_summary = self._mode_summary(
                resolution, default=(resolution.name == cfg.agent.modes.default),
            )
            binding = ModeBinding(
                resolution=resolution,
                registry=registry,
                schemas=schemas,
                ctx_builder=builder,
                context_policy=policy,
                snapshot_ref=snapshot_ref,
            )
            handle = SessionHandle(
                session_id=info.session_id,
                agent=agent,
                workspace=workspace,
                registry=registry,
                profile=profile,
                config_digest=digest,
                warnings=warnings,
                mode=mode_summary,
                mode_binding=binding,
            )
            self._handles[info.session_id] = handle
            if manager is not None:
                # Reconcile against the *full* hydrated WAL: a task that started
                # before the checkpoint must still be reported, never re-run
                # (§8.10 / T6).
                await manager.recover(
                    info.session_id, events, pending_start_ids=pending,
                )
            if subagent_settings.enabled:
                self._ensure_orchestrator()
            if cfg.agent.instructions.enabled:
                self.instruction_service.bind_session(
                    session_id=info.session_id,
                    workspace=workspace,
                    agent=agent,
                    settings=cfg.agent.instructions,
                )
                await self.instruction_service.on_session_activated(
                    info.session_id,
                )
            return handle
        except ModeError as exc:
            self._rollback_activation(info.session_id)
            if created_here:
                await self._delete_failed_create(info.session_id)
            raise ConfigError(
                str(exc), key=exc.key, code=exc.code, hint=exc.hint,
            ) from exc
        except BaseException:
            self._rollback_activation(info.session_id)
            if created_here:
                await self._delete_failed_create(info.session_id)
            raise

    async def _delete_failed_create(self, session_id: str) -> None:
        """Remove a row created by a failed activation (§9.1)."""
        try:
            info = await self.service.get_session(session_id)
            if info is None:
                return
            if info.last_seq == 0 and self.storage.checkpointer.latest(
                session_id
            ) is None:
                await self.service.delete_session(session_id)
        except Exception as exc:  # noqa: BLE001 - best effort cleanup
            self._log({
                "kind": "mode",
                "level": "warning",
                "msg": f"failed to delete half-created session: {exc}",
                "ts": time.time(),
                "session_id": session_id,
            })

    def _rollback_activation(self, session_id: str) -> None:
        self.instruction_service.unbind_session(session_id)
        handle = self._handles.pop(session_id, None)
        if handle is not None:
            handle.agent.close()
        self._release_lease(session_id)
        self._workspace_by_session.pop(session_id, None)
        self._skill_catalogs.pop(session_id, None)
        self._active_skill_catalogs.pop(session_id, None)
        self._mode_locks.pop(session_id, None)
        self.workspaces.drop(session_id)
        self.tool_registries.drop(session_id)

    def session(self, session_id: str) -> Optional[SessionHandle]:
        return self._handles.get(session_id)

    def agents(self) -> dict:
        return {session_id: handle.agent for session_id, handle in self._handles.items()}

    async def compact_session(
        self, session_id: str, *, reason: str = "manual",
    ) -> dict:
        """Start a manual compaction on an idle root session (spec §14.2).

        The Agent owns the precondition checks and returns the structured
        acceptance result; this layer only enforces root-session ownership (a
        child's parent lease owns its lifecycle) and maps a missing live agent
        to ``E_INTERNAL``.
        """
        handle = self._handles.get(session_id)
        if handle is None:
            raise SessionNotFound(session_id)
        if handle.kind != "root":
            raise ConfigError(
                "context compaction is only available on root sessions",
                key="session_id",
                code="E_CONTEXT_COMPACTION_BUSY",
            )
        agent = getattr(handle, "agent", None)
        if agent is None:
            raise ConfigError(
                "session has no live agent",
                key="session_id",
                code="E_INTERNAL",
            )
        return await agent.request_compaction(reason=reason or "manual")

    async def remove_last_compaction(
        self, session_id: str, *, request_id: Optional[str] = None,
    ) -> dict:
        """Undo the latest compaction record on an idle root session.

        The Agent owns the precondition checks and the atomic delete/publish
        step; this layer enforces root-session ownership and maps a missing
        live agent to ``E_INTERNAL`` (phase-3 design §4.7).
        """
        handle = self._handles.get(session_id)
        if handle is None:
            raise SessionNotFound(session_id)
        if handle.kind != "root":
            raise ConfigError(
                "context compaction is only available on root sessions",
                key="session_id",
                code="E_CONTEXT_COMPACTION_BUSY",
            )
        agent = getattr(handle, "agent", None)
        if agent is None:
            raise ConfigError(
                "session has no live agent",
                key="session_id",
                code="E_INTERNAL",
            )
        return await agent.request_compaction_removal(request_id=request_id)

    def close_session(self, session_id: str) -> None:
        """Detach a session's reducer; durable history stays in the WAL.

        Closing a root cancels its orchestrator work and closes every child
        handle first; children never release a lease of their own (§8.5).
        """
        # Background tasks belong to the process, not the durable session: stop
        # them before the reducer is detached.  This is synchronous and
        # best-effort by design (§8.11).
        if self.background is not None:
            self.background.cancel_session(session_id)
        if self.orchestrator is not None:
            self.orchestrator.cancel_parent(session_id)
        self.instruction_service.unbind_session(session_id)
        handle = self._handles.pop(session_id, None)
        if handle is not None:
            handle.agent.close()
        self._pending_llm_reapply.discard(session_id)
        self._llm_reconcile_inflight.discard(session_id)
        self._workspace_by_session.pop(session_id, None)
        self._skill_catalogs.pop(session_id, None)
        self._active_skill_catalogs.pop(session_id, None)
        self._mode_locks.pop(session_id, None)
        self.workspaces.drop(session_id)   # a reused id must re-resolve its root
        self.tool_registries.drop(session_id)
        self._approval_policies.pop(session_id, None)
        self.approvals.cancel(session_id=session_id)
        if handle is None or handle.lease_owned:
            self._release_lease(session_id)  # another process may now take over
        if handle is not None and handle.kind == "root":
            children = [
                child_id for child_id, child in list(self._handles.items())
                if child.parent_session_id == session_id
            ]
            for child_id in children:
                self.close_session(child_id)

    async def delete_session(
        self, session_id: str, *, lease_already_held: bool = False,
    ) -> None:
        """Close and erase a session and its child catalogue/checkpoint rows.

        Restoring the agent is deliberately not part of deletion: a legacy
        session must stay deletable even though its checkpoint cannot load.
        """
        if not lease_already_held:
            await self._acquire_lease(session_id)
        try:
            self.close_session(session_id)
            for child in await self.service.list_children(session_id):
                await self.delete_session(child.session_id)
            await self.service.delete_session(session_id)
        finally:
            self._release_lease(session_id)

    async def reconcile_children(self, parent_session_id: str) -> None:
        """Mark orphaned children interrupted without calling a provider (§7.8).

        Recovery must never re-run a delegated task or synthesise a terminal:
        the parent's half-round closer already pairs the calls as interrupted.
        """
        for child in await self.service.list_children(parent_session_id):
            status = (child.metadata or {}).get("subagent_status")
            if status not in ("spawned", "running"):
                continue
            metadata = {**child.metadata, "subagent_status": "interrupted"}
            await self.storage.catalog.upsert_session(
                replace(child, metadata=metadata)
            )
            self.close_session(child.session_id)

    # -- subagent assembly --------------------------------------------------
    def _ensure_orchestrator(self):
        """Build the effect layer once, without a host<->subagents import cycle.

        A config reload must affect new sessions (§9.3): refresh the settings
        and catalog in place.  Running children keep the ``SubagentPolicy``
        they captured at spawn time.
        """
        settings = self._current_config().agent.subagents
        if self.orchestrator is None:
            from .subagents.orchestrator import SubagentOrchestrator
            self.orchestrator = SubagentOrchestrator(
                self.bus, self, settings, artifacts=self.storage.artifacts,
            )
        elif self.orchestrator.settings != settings:
            from .subagents.catalog import SubagentCatalog
            self.orchestrator.settings = settings
            self.orchestrator.catalog = SubagentCatalog(settings)
        return self.orchestrator

    def approval_policy_for(self, session_id: str) -> Optional[str]:
        """Per-session approval policy consumed by :class:`ToolRuntime`.

        ``None`` means "use the host-wide policy"; a child's ``inherit`` is
        resolved against the current root policy on every call.
        """
        policy = self._approval_policies.get(session_id)
        if policy == "inherit":
            return self._current_config().agent.tools.approval
        if policy in ("allow", "deny"):
            return policy
        return None

    def subagent_tool_specs(self, parent_session_id: str) -> dict[str, str]:
        """``name -> side_effect`` for the parent's live, non-spawn tools."""
        handle = self._handles.get(parent_session_id)
        registry = (
            handle.registry if handle is not None
            else self.tool_registries.built(parent_session_id)
        )
        if registry is None:
            return {}
        reserved = self._current_config().agent.subagents.tool_name
        return {
            name: registry.spec(name).side_effect
            for name in registry.names()
            if name != reserved
        }

    async def open_subagent_session(
        self,
        *,
        parent_session_id: str,
        call_id: str,
        task_title: str,
        trace_id: str,
        workspace_root: str,
        tools: Sequence[str],
        model_profile: str,
        system_blocks: Sequence[str],
        budget: Budget,
        read_only: bool,
        approval_policy: str,
        metadata: Mapping[str, Any],
    ) -> SessionHandle:
        """Assemble one isolated child session (design §7.4).

        The child shares the parent workspace root (optionally read-only), gets
        its own ``session_id`` / state / WAL / checkpoint / registry, and does
        **not** acquire a lease or receive the reserved spawn schema.
        """
        from .subagents.errors import (
            E_SUBAGENT_CANCELLED,
            E_SUBAGENT_DEPTH,
            E_SUBAGENT_SPAWN,
            SubagentError,
        )

        parent = self._handles.get(parent_session_id)
        if parent is None:
            raise SubagentError(
                E_SUBAGENT_SPAWN, "parent session is not open",
                context={"parent_session_id": parent_session_id,
                         "call_id": call_id},
            )
        if parent.kind != "root":
            raise SubagentError(
                E_SUBAGENT_DEPTH, "subagents cannot spawn subagents",
                context={"parent_session_id": parent_session_id,
                         "call_id": call_id},
            )
        if self._closed:
            raise SubagentError(
                E_SUBAGENT_SPAWN, "host is closed",
                context={"parent_session_id": parent_session_id,
                         "call_id": call_id},
            )

        cfg = self._current_config()
        self._ensure_llm_routing(cfg)
        self._tool_factory_cfg = cfg
        spawn_name = cfg.agent.subagents.tool_name
        child_id = uuid7()
        workspace = Workspace(
            root=workspace_root, session_id=child_id, read_only=read_only,
        )
        parent_catalog = self._skill_catalogs.get(parent_session_id)
        parent_active = self._active_skill_catalogs.get(parent_session_id)
        inherit_skills = cfg.agent.subagents.inherit_skills
        skill_index = (
            parent_active.index_text
            if inherit_skills and parent_active is not None else ""
        )

        agent = None
        try:
            self._workspace_by_session[child_id] = workspace
            if inherit_skills and parent_catalog is not None:
                self._skill_catalogs[child_id] = parent_catalog
            if inherit_skills and parent_active is not None:
                self._active_skill_catalogs[child_id] = parent_active

            # D15: a child inherits the parent's live, mode-filtered tool table
            # (including plugin tools), minus the reserved spawn name.  Rebuilding
            # from ``_make_tools`` would bypass the parent's mode selection.
            # Builtin file/bash specs are re-bound to the child workspace so a
            # read-only child still cannot write through the parent's closure.
            child_specs = [
                *make_file_tools(workspace),
                make_bash_tool(
                    workspace, timeout=cfg.agent.tools.bash_timeout,
                ),
            ]
            if (
                cfg.agent.images.enabled
                and self.image_service is not None
                and self.image_service.available
            ):
                child_specs.extend(make_image_tools(
                    workspace,
                    self.image_service,
                    cfg.agent.images,
                    self._image_route_gate,
                ))
            child_builtins = {spec.name: spec for spec in child_specs}
            parent_registry = parent.registry
            available = {}
            for name in parent_registry.names():
                if name == spawn_name or not parent_registry.has(name):
                    continue
                spec = parent_registry.spec(name)
                available[name] = child_builtins.get(name, spec)
            selected = []
            for name in tools:
                if name == spawn_name:
                    raise SubagentError(
                        E_SUBAGENT_DEPTH,
                        f"{name!r} would exceed "
                        f"max_depth={cfg.agent.subagents.max_depth}",
                        context={"parent_session_id": parent_session_id,
                                 "call_id": call_id},
                    )
                spec = available.get(name)
                if spec is None:
                    raise SubagentError(
                        E_SUBAGENT_SPAWN,
                        f"tool {name!r} is not available for a child session",
                        context={"parent_session_id": parent_session_id,
                                 "call_id": call_id,
                                 "requested_tools": list(tools),
                                 "available_tools": sorted(available)},
                    )
                selected.append(spec)

            registry = ToolRegistry()
            await registry.register_many(selected)
            self.tool_registries.install(child_id, registry)

            builder, policy = self._context_settings(
                cfg, skill_index=skill_index, extra_blocks=system_blocks,
                window_resolver=self._window_resolver,
            )
            child_budget = Budget(
                tokens=budget.tokens,
                usd=budget.usd,
                wall_ms=budget.wall_ms,
                rounds=budget.rounds,
                started_ms=time.time(),
            )
            agent = Agent(
                self.bus,
                session_id=child_id,
                model=model_profile,
                schemas=registry.schemas,
                checkpointer=self.storage.checkpointer,
                budget=child_budget,
                ctx_builder=builder,
                context_policy=policy,
                subagent_tools=frozenset(),   # max_depth=1 at the capability layer
                auto_subscribe=False,
            )
            agent.state.trace_id = trace_id
            agent.state.config_digest = profile_digest(
                model_profile, cfg.agent.profile(model_profile)
            )
            agent.subscribe()

            # The parent may have closed while we awaited registry/storage
            # work; never publish a child for a session this host no longer
            # owns.
            if self._closed or parent_session_id not in self._handles:
                raise SubagentError(
                    E_SUBAGENT_CANCELLED,
                    "parent session closed while spawning the child",
                    context={"parent_session_id": parent_session_id,
                             "call_id": call_id},
                )

            now = time.time()
            row_metadata = {
                "parent_session_id": parent_session_id,
                "call_id": call_id,
                "subagent_type": "spawn_subagent",
                "subagent_status": "spawned",
                "model_profile": model_profile,
                "tools": list(tools),
                "read_only": bool(read_only),
                **dict(metadata),
            }
            info = SessionInfo(
                session_id=child_id,
                created_at=now,
                updated_at=now,
                title=(task_title or "subagent")[:120],
                workspace=str(workspace_root),
                metadata=row_metadata,
                parent_session_id=parent_session_id,
                kind="subagent",
            )
            await self.storage.catalog.upsert_session(info)
        except BaseException:
            if agent is not None:
                agent.close()
            self._workspace_by_session.pop(child_id, None)
            self._skill_catalogs.pop(child_id, None)
            self._active_skill_catalogs.pop(child_id, None)
            self.tool_registries.drop(child_id)
            raise

        self._approval_policies[child_id] = approval_policy
        handle = SessionHandle(
            session_id=child_id,
            agent=agent,
            workspace=workspace,
            registry=registry,
            profile=model_profile,
            config_digest=agent.state.config_digest,
            parent_session_id=parent_session_id,
            kind="subagent",
            lease_owned=False,
            mode=parent.mode,
            mode_binding=None,
        )
        self._handles[child_id] = handle
        try:
            if cfg.agent.instructions.enabled:
                self.instruction_service.bind_session(
                    session_id=child_id,
                    workspace=workspace,
                    agent=agent,
                    settings=cfg.agent.instructions,
                )
                await self.instruction_service.on_session_activated(child_id)
        except BaseException:
            self.instruction_service.unbind_session(child_id)
            self._handles.pop(child_id, None)
            self._approval_policies.pop(child_id, None)
            self._workspace_by_session.pop(child_id, None)
            self._skill_catalogs.pop(child_id, None)
            self._active_skill_catalogs.pop(child_id, None)
            self.tool_registries.drop(child_id)
            agent.close()
            await self._delete_failed_create(child_id)
            raise
        return handle

    async def _inject_baseline_instructions(
        self,
        *,
        session_id: str,
        workspace_root: Path,
        agent: Agent,
        settings: InstructionSettings,
    ) -> None:
        """Publish the workspace-instruction baseline once per session."""
        if not settings.enabled:
            return
        if has_baseline_instructions(agent.state):
            return
        try:
            result = await load_baseline_message(workspace_root, settings)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - opening must not be blocked
            self._log({
                "kind": "instructions",
                "level": "warning",
                "msg": f"failed to load workspace instructions: {exc}",
                "ts": time.time(),
                "session_id": session_id,
            })
            return
        for warning in result.warnings:
            self._log({
                "kind": "instructions",
                "level": "warning",
                "msg": warning,
                "ts": time.time(),
                "session_id": session_id,
            })
        if result.message is None:
            return
        messages = list(getattr(result, "messages", ()) or ())
        if not messages and result.message is not None:
            messages = [result.message]
        if not messages:
            return
        payload = (
            {"message": messages[0]}
            if len(messages) == 1
            else {"messages": messages}
        )
        try:
            committed = await self.bus.publish(Event.create(
                "context.instructions.injected",
                payload,
                session_id=session_id,
                trace_id=agent.state.trace_id,
            ))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - degradation only logs
            self._log({
                "kind": "instructions",
                "level": "warning",
                "msg": f"failed to publish workspace instructions: {exc}",
                "ts": time.time(),
                "session_id": session_id,
            })
            return
        if committed is None:
            self._log({
                "kind": "instructions",
                "level": "warning",
                "msg": "baseline injection was not committed",
                "ts": time.time(),
                "session_id": session_id,
            })

    # -- reads --------------------------------------------------------------
    async def list_sessions(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        workspace: Optional[str] = None,
        include_subagents: bool = False,
        parent_session_id: Optional[str] = None,
    ) -> list[SessionInfo]:
        return await self.service.list_sessions(
            limit=limit,
            offset=offset,
            workspace=workspace,
            include_subagents=include_subagents,
            parent_session_id=parent_session_id,
        )

    async def list_children(
        self, parent_session_id: str, *, limit: int = 50, offset: int = 0,
    ) -> list[SessionInfo]:
        return await self.service.list_children(
            parent_session_id, limit=limit, offset=offset,
        )

    async def get_session_info(self, session_id: str) -> Optional[SessionInfo]:
        return await self.service.get_session(session_id)

    # -- plugins ------------------------------------------------------------
    async def list_plugins(self) -> list[PluginSummary]:
        """Read-only plugin listing; never imports or changes plugin state."""
        return self.plugins.summaries()

    def plugin_warnings(self) -> tuple[str, ...]:
        """Discovery-level warnings (allow entries not found, duplicates…)."""
        return self.plugins.catalog_warnings()

    async def refresh_plugins(self) -> list[PluginSummary]:
        """Re-scan plugin containers without importing or touching active plugins."""
        await self.plugins.refresh()
        return self.plugins.summaries()

    async def set_plugin_allowed(
        self, ids: Sequence[str], *, mode: str = "deferred",
    ) -> PluginAllowResult:
        """Persist and apply the runtime allowlist, then audit (§5.4 / §5.8).

        Validation is atomic and happens before any write: the mode, id
        shape/uniqueness, the presence of a :class:`ConfigService`, every
        *added* id's record and manifest state, and an environment override of
        ``agent.plugins.allow`` are all checked first.  The allowlist is then persisted with the
        current revision, and only after a successful write is
        ``PluginHost.set_allowed`` applied — a persistence failure never
        changes the runtime allow.  Exactly one
        ``system.plugin.management`` audit event is published on the host
        partition; an audit failure never changes the result.
        """
        start = time.monotonic()
        if mode not in ("deferred", "apply"):
            raise PluginConfigError(
                f"invalid set_allowed mode: {mode!r}",
                key="mode", hint="expected 'deferred' or 'apply'",
            )
        requested = tuple(ids)
        for plugin_id in requested:
            if (
                not isinstance(plugin_id, str)
                or PLUGIN_ID_PATTERN.fullmatch(plugin_id) is None
            ):
                raise PluginManifestError(
                    f"invalid plugin id: {plugin_id!r}",
                    key="agent.plugins.allow",
                )
        if len(set(requested)) != len(requested):
            raise PluginManifestError(
                "duplicate plugin id in the allow list",
                key="agent.plugins.allow",
            )
        service = self.config_service
        if service is None:
            raise PluginConfigError(
                "configuration service is not available",
                key="agent.plugins.allow",
                hint="plugin management requires a persisted configuration",
            )
        # Only *added* ids must be discovered and parseable (§5.3/§5.4); an
        # id the runtime allow already contains may be stale (container
        # deleted) or invalid, and must never block management.
        added = [
            plugin_id for plugin_id in requested
            if plugin_id not in set(self.plugins.allow)
        ]
        for plugin_id in added:
            summary = self.plugins.get(plugin_id)
            if summary is None:
                raise PluginNotFound(
                    f"plugin not found: {plugin_id!r}", key="plugin_id",
                )
            if summary.state == STATE_INVALID:
                error = summary.error or {}
                raise PluginManifestError(
                    error.get("message")
                    or f"plugin {plugin_id!r} has an invalid manifest",
                    key="plugin.yaml",
                    hint=error.get("hint", ""),
                )
        try:
            effective = service.effective(strict=False)
        except ConfigError as exc:
            hint = ""
            if exc.key == "agent.plugins.allow":
                hint = (
                    f"unset or fix {env_var_for('agent.plugins.allow')} "
                    "and restart the gateway"
                )
            raise PluginConfigError(
                "cannot read the effective configuration",
                key="agent.plugins.allow",
                hint=hint,
                context={"code": exc.code},
                detail=str(exc),
            ) from exc
        if effective.sources.get("agent.plugins.allow") == "env":
            raise PluginConfigError(
                "agent.plugins.allow is overridden by the environment",
                key="agent.plugins.allow",
                hint=(
                    f"unset {env_var_for('agent.plugins.allow')} "
                    "and restart the gateway"
                ),
            )
        try:
            service.set(
                "agent.plugins.allow", list(requested),
                expected_revision=service.revision(),
            )
        except ConfigError as exc:
            raise PluginConfigError(
                "cannot update agent.plugins.allow",
                key="agent.plugins.allow",
                context={"code": exc.code},
                detail=str(exc),
            ) from exc
        result = await self.plugins.set_allowed(requested, mode=mode)
        await self._audit_plugin(
            "set_allowed",
            ids=requested,
            changes=[change.to_dict() for change in result.changes],
            mode=mode,
            persisted=True,
            restart_required=result.restart_required,
            duration_ms=int((time.monotonic() - start) * 1000),
        )
        return result

    async def _audit_plugin(
        self,
        action: str,
        *,
        ids: Sequence[str],
        changes: Sequence[dict],
        mode: Optional[str] = None,
        persisted: bool = False,
        restart_required: bool = False,
        duration_ms: int,
    ) -> None:
        """Publish one ``system.plugin.management`` audit event (§5.8).

        Best-effort observation on the reserved host partition: a publish or
        log failure is recorded and never changes the management result, and
        ``CancelledError`` always propagates.
        """
        payload = {
            "action": action,
            "mode": mode,
            "ids": list(ids),
            "changes": [dict(change) for change in changes],
            "persisted": persisted,
            "restart_required": restart_required,
            "duration_ms": duration_ms,
        }
        try:
            await self.bus.publish(Event.create(
                "system.plugin.management", payload,
                session_id=self.plugins.host_partition,
            ))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - audit is observation, not state
            self._log({
                "kind": "plugin", "level": "warning",
                "msg": (
                    "system.plugin.management publish failed: "
                    f"{type(exc).__name__}: {exc}"
                ),
                "ts": time.time(),
            })
        record = {
            "kind": "plugin", "level": "info", "action": action,
            "ids": list(ids),
            "result": (
                "failed"
                if any(item.get("action") == "failed" for item in changes)
                else "ok"
            ),
            "duration_ms": duration_ms, "ts": time.time(),
        }
        if len(ids) == 1:
            record["id"] = ids[0]
        self._log(record)

    def _plugin_state(self, plugin_id: str) -> str:
        """Current record state, or ``disabled`` for a never-discovered id."""
        summary = self.plugins.get(plugin_id)
        return summary.state if summary is not None else STATE_DISABLED

    async def load_plugin(self, plugin_id: str) -> PluginSummary:
        """Load an allowed plugin for this process, then audit (host API only, D12)."""
        start = time.monotonic()
        try:
            summary = await self.plugins.load(plugin_id)
        except BaseException as exc:
            await self._audit_plugin(
                "load", ids=[plugin_id],
                changes=[{
                    "id": plugin_id,
                    "action": "failed",
                    "state": self._plugin_state(plugin_id),
                    "error": as_plugin_error(exc).to_dict(),
                }],
                restart_required=False,
                duration_ms=int((time.monotonic() - start) * 1000),
            )
            raise
        await self._audit_plugin(
            "load", ids=[plugin_id],
            changes=[{
                "id": plugin_id,
                "action": "load",
                "state": summary.state,
                "error": None,
            }],
            restart_required=False,
            duration_ms=int((time.monotonic() - start) * 1000),
        )
        return summary

    async def unload_plugin(
        self, plugin_id: str, *, grace_ms: Optional[int] = None,
    ) -> PluginSummary:
        """Quiesce, drain and revoke an active plugin, then audit (§8.5)."""
        start = time.monotonic()
        try:
            summary = await self.plugins.unload(plugin_id, grace_ms=grace_ms)
        except BaseException as exc:
            await self._audit_plugin(
                "unload", ids=[plugin_id],
                changes=[{
                    "id": plugin_id,
                    "action": "failed",
                    "state": self._plugin_state(plugin_id),
                    "error": as_plugin_error(exc).to_dict(),
                }],
                restart_required=True,
                duration_ms=int((time.monotonic() - start) * 1000),
            )
            raise
        await self._audit_plugin(
            "unload", ids=[plugin_id],
            changes=[{
                "id": plugin_id,
                "action": "unload",
                "state": summary.state,
                "error": None,
            }],
            restart_required=False,
            duration_ms=int((time.monotonic() - start) * 1000),
        )
        return summary

    async def history(self, session_id: str, *, include_inflight: bool = True) -> list[dict]:
        return await self.service.history(
            session_id, include_inflight=include_inflight
        )

    async def replay(self, session_id: str, *, after_seq: int = 0) -> list:
        """Hydrated committed events after ``after_seq`` (resume cursor).

        The WAL stores oversized payloads as ``_offloaded`` artifact envelopes;
        replay hydrates them by default so projectors and support checks see the
        complete fact instead of mistaking the envelope for a legacy shape.
        """
        events = await self.bus.replay(session_id=session_id, after_seq=after_seq)
        artifacts = self.storage.artifacts
        if artifacts is None:
            artifacts = NullArtifactStore()
        return await hydrate_events(events, artifacts)

    async def assert_session_supported(self, session_id: str) -> None:
        """Session support gate used by every read-only / replay path."""
        await self.service.assert_supported_state(session_id)

    async def last_seq(self, session_id: str) -> int:
        return await self.storage.wal.last_seq(session_id)


__all__ = [
    "AgentHost",
    "LeaseManager",
    "PluginAllowResult",
    "PluginSummary",
    "SessionHandle",
    "SessionLocked",
    "SessionNotFound",
    "profile_digest",
    "session_profile_explicit",
    "E_PROFILE_BUSY",
    "E_PROFILE_NOT_FOUND",
    "E_PROFILE_UNAVAILABLE",
    "E_SESSION_LOCKED",
    "E_SESSION_NOT_FOUND",
    "E_SESSION_WORKSPACE",
]
