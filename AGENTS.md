# AGENTS.md

This repository is the `linteum_agent` Python library: an event-driven agent
runtime. Change the library only.

## Project map

- `linteum_agent/bus/` — Event envelope, RCU router, per-origin WFQ, WAL,
  artifacts, backpressure/coalescing, namespace guards, metrics.
- `linteum_agent/runtime/agent/` — pure Agent reducer (public path
  `runtime.agent`; implementation in `agent/reducer.py`).
- `linteum_agent/runtime/background/` — `BackgroundTaskManager`: async ReAct
  `start`/`stop`/`list_tasks` lifecycle, approval handshake, recovery.
- `linteum_agent/runtime/state/` — AgentState, phase machine, checkpoints.
- `linteum_agent/runtime/context/` — derived ContextPlan, policy/selection,
  checkpoint frames, message/range helpers and compaction-history support.
- `linteum_agent/runtime/compaction.py` — deterministic context summary effect.
- `linteum_agent/storage/` — SQLite WAL/checkpoints, file artifacts, session history/context reads.
- `linteum_agent/runtime/tools/` — ToolSpec / Registry / Runtime / Sandbox / approval.
- `linteum_agent/runtime/plugins/` — capability plugins: manifest validation,
  two-phase load, quiesce/drain unload, lifecycle events, skill/mode sources.
- `linteum_agent/runtime/llm/` — canonical types, adapters, executor, router,
  breaker, cache, pricing.
- `linteum_agent/runtime/observability/` — run-log sidecar.

`bus` must not import `runtime`. `runtime` may import `bus`. Tools and adapters
are leaves: they must not reach into dispatch or state internals.

## Dev environment

- Python 3.12 (`.python-version`); uv project (`pyproject.toml`, `uv.lock`).
- `uv sync` — create `.venv` and install `anthropic`, `openai`, `pyyaml`.
- `uv run python -m compileall -q linteum_agent` — syntax/bytecode smoke check.
- `uv run python -c "import linteum_agent.bus, linteum_agent.runtime, linteum_agent.storage"` — import smoke check.
- `uv run ruff check linteum_agent` — lint (`E4/E7/E9/F`, including `F821` undefined names).
- SDK imports are deliberately lazy (`openai` / `anthropic` only inside adapter
  constructors). Keep it that way so bus/state/tool code can be imported without
  SDKs.

## Architecture rules (the bottom line)

These are not style preferences; they are the framework's invariants. If a
change requires breaking one, stop and redesign the change.

1. An `Event` is an immutable fact. Its payload must be pure JSON — no callables,
   sockets, file handles, clients, or bus references.
2. `origin` and `seq` are host/bus-owned. Never let a producer or plugin stamp
   them; plugin code can only publish `plugin.<id>.*`.
3. Publish order is fixed: externalise an oversized payload to an artifact,
   append to WAL, then enqueue for dispatch. Never dispatch before the WAL write.
4. The Agent is a pure reducer: no I/O, clock, random, or registry access. Its
   only side effect is publishing intent events (`llm.request`,
   `tool.call.requested`, `agent.completed`).
5. There is exactly one subscriber for each capability: `LLMExecutor` for
   `llm.request`, `ToolRuntime` for `tool.call.requested`. Do not add a second.
6. Tools and LLM adapters are leaves: they never publish, never subscribe, and
   never read `AgentState`.
7. Errors are data: convert failures to `*.failed` events with `error_info`.
   Never swallow `asyncio.CancelledError`; re-raise it after cleanup.
8. `*.delta` events are UI/streaming only; they must never enter
   `AgentState.messages`. Only final results and paired tool results do.
9. Every `tool.call.requested` must end in exactly one `tool.call.completed` or
   `tool.call.failed`. `phase == "idle"` implies `pending` is empty.
10. Per session, `seq` is strictly increasing with no gaps; `(session_id, seq)`
    is the ordering/idempotency key.
11. Context is a derived view with a deterministic `context.digest`; state holds
    references/summaries, full text stays in artifacts.
12. Large outputs are externalised before the result event references them.
13. A replay must never call a real provider, summariser, or retriever. If the
    recorded result is missing, report divergence; do not go to the network.
14. Provider differences belong in adapters only. Events and state must never
    contain provider-native fields.

## Where to make changes

- New event type: add it to `KNOWN_TYPES` in `bus/event.py`, confirm the namespace
  owner in `bus/namespace.py`, then add producer/subscriber. Update
  `bus/__init__.py` only if it is public API.
- New tool: define a `ToolSpec` (or use the decorator), register it in a
  `ToolRegistry` at assembly time. Do not pass a callable through the bus.
- New provider: subclass `BaseAdapter`, implement `capabilities`, `build_body`,
  and `astream`/`complete`; register through `AdapterRegistry`.
- New effect/subscriber: wire it in the host/bootstrap and publish result events.
  Do not call it directly from the Agent.
- New plugin capability field: extend `runtime/plugins/manifest.py` validation and
  `PluginHost` materialisation; keep `PluginContext` limited to
  `provide_tool`/`on_unload`/`log` (no bus/registry/state handles).
- State change: every new field must be JSON-serialisable, round-trip through
  `AgentState.to_dict/from_dict`, and be covered by `invariant_violations()`.
  Bump checkpoint compatibility if old snapshots cannot load.
- Bus change: preserve the `publish` step order in `bus/bus.py`; do not reorder
  dedup, WAL, or enqueue without redesigning the failure semantics.
- Logging: use `bus.add_log_sink` or `bus.on_any`; a log sink must never publish
  or raise into the bus.

## Style

- Python 3.12, `from __future__ import annotations`, type hints, dataclasses.
- Match the neighboring module; keep the existing English docstrings and `§`
  design references.
- Prefer `dataclass(frozen=True, slots=True)` for value objects; keep payloads
  plain JSON types.
- Add no third-party dependency without updating `pyproject.toml` and
  regenerating `uv.lock`.
- Use the existing error classes and `error_info`; do not invent string-only
  error paths.

## Known hazards (verify before building on them)

- `Agent.restore` is now async and closes an interrupted half-round; the host
  must still supply the same model/tool/context configuration before subscribing.
- Subagents: `SubagentOrchestrator` is the sole `subagent.spawn.requested`
  subscriber. Child sessions never acquire a lease (`lease_owned=False`), and
  `open_session`/`ensure_session` reject `kind="subagent"`; the root lease
  covers its child tree. Recovery/replay never creates a child or calls a
  provider, and a half-recorded spawn is paired as interrupted. The configured
  `agent.subagents.tool_name` is reserved at assembly and is never registered
  in a child's tool table (`max_depth=1`).
- Image input (Phase 1, tools loading only): `agent.images.enabled` defaults
  **off**; when enabled and the artifact store is available, `AgentHost`
  registers the reserved `read_image` tool. The tool table is static — a
  call-time route gate checks the pinned route (else the selected profile's
  primary adapter) for `Capabilities.input_modalities` containing `"image"`.
  Image bytes are validated by header/limits only (PNG/JPEG/WebP/GIF, no
  decode/resize) and stored in the existing content-addressed `ArtifactStore`
  (`art:<sha256>`); events/state/checkpoints carry only refs + metadata
  (`ToolContent` → `tool.call.completed.content`). `ToolRuntime` validates
  strict 64-hex refs, positive metadata, existence, and `INLINE_LIMIT`.
  `LLMExecutor` projects per candidate route (vision keeps; explicit text-only
  replaces a stable placeholder without reading bytes; undeclared/other-role
  images fail `UNSUPPORTED`), hydrates bytes only after a cache miss, and
  treats missing/corrupt attachments as terminal `llm.failed`
  (`E_IMAGE_UNAVAILABLE`/`E_IMAGE_INVALID`, no retry/fallback). Adapters are the
  only place that encode base64/data URIs: OpenAI/DeepSeek default to a
  request-local synthetic user image message after a tool batch unless
  `tool_result_images=True`; Anthropic defaults to native `tool_result` images.
  Image token pricing is the fixed shared `IMAGE_TOKEN_ESTIMATE = 512`.
  Phase 2 adds user-uploaded images (`attachments.user` feature):
  `attachment.admit` (single base64 image) and `attachment.upload`
  (client-chunked, connection/session-scoped in-memory uploads) admit through
  `AgentHost.admit_user_image`; `user.message` accepts `content` blocks
  (text+image, strict `art:` refs, no base64/paths) and stores user content
  lists in state; only `user`/`tool` roles may carry images (instruction
  messages rejected). Admission and user-message commit require the effective
  route not to be explicitly text-only; undeclared routes are allowed at
  admission and fail `UNSUPPORTED` at request projection. Adapters serialize
  user images inline (OpenAI Chat/Responses data URI, Anthropic base64).
  Limits: `max_images_per_user_message` / `max_user_message_image_bytes`;
  no new WAL event types or state fields, no local transform/scaling, no
  persistent offload, UI image display is limited to Web thumbnails via
  `artifact.read`, no attachment GC; startup/restore/replay never read bytes.
- Context compaction: unsupported compaction state is rejected, never migrated
  or silently degraded. A checkpoint with `schema=1` or no `schema` raises
  `LegacyCompactionStateError`; a WAL with unsupported compaction events fails
  `assert_supported_compaction_history`; both map to
  `E_CONTEXT_COMPACTION_LEGACY_STATE`. Only the current `schema=2` record is
  supported. Unsupported events produce no projector frames.
  `STATE_SCHEMA_VERSION` is 3 and `from_dict` accepts envelopes 2/3/missing;
  the compaction-record `schema==2` gate is separate from the envelope. Gateway
  replay hydrates oversized payloads by default. `session.delete` takes the
  lease but never restores the Agent, so an unsupported session stays
  deletable.
- Context compaction API (`context.compact`): `session.compact` returns
  `request_id`/`stage`/`context_tokens`; a manual reduction that ends with no
  safe range publishes `context.compaction.failed{stage:"select",
  code:"E_CONTEXT_COMPACTION_NO_RANGE"}` correlated to the reduction id. Manual
  terminals flush `step_inbox` and, when it was non-empty, publish exactly one
  `llm.request` continuation. `session.compactions` (limit<=100) and the
  read-only `session.context.compaction` block are history/read surfaces only.
  Reduction progress is projected as `reduction.started`/`reduction.applied`
  (plus the existing `reduction.failed`); no new WAL events. Large summaries
  keep the full text inline in the event/state record and add a
  `text/markdown` `summary_artifact` only for transport (state records never
  store the artifact ref); `session.compactions` list/detail reads return a
  4 KiB preview plus the artifact when the body exceeds that preview.
- Compaction management API (`context.compact.manage`, phase 3):
  `session.compaction.delete_last` removes only the latest
  `state.compactions` record and publishes `context.compaction.removed`
  (`payload.request_id/from_index/to_index/reason="user"`). It never rolls
  back `state.reductions`, never edits `state.messages`, and never changes
  `phase`; the client-visible view is "reduced, pre-compaction". The Agent
  deletes inside `_reducer_lock`, publishes, and only then ticks; a `BusError`
  or `None` from `publish` restores the record (`publish_failed`), and
  `CancelledError` restores it and re-raises. The live handler is an
  idempotent confirmation: if the whole `state.compactions` list lacks the
  `request_id` and `compaction_terminals` has it, observe and ignore; if the
  record exists but is not the last one (or the range differs), report a
  divergence and never pop. `compaction_terminals[request_id]` stays
  `"applied"` so a late/replayed `context.compaction.applied` cannot recreate
  the record. The projector emits `compaction.removed` without changing phase;
  CLI/Web/TUI gate the entry on feature + root + idle + latest applied and
  must state that trimmed tool output stays trimmed. Web/TUI keep a transient
  removed-id set so replayed or late start/applied frames do not resurrect a
  card; `session.compactions` remains the authoritative read after a
  `not_latest`/`none` result.
  `agent.context.summary_profile` builds an
  `LLMSummarizer` through the router without publishing `llm.request`;
  deterministic fallback stays the default. The compactor declares its own
  600 s budget for `context.compaction.requested` (the generic bus watchdog is
  5 s); if that budget still fires, it publishes a correlated
  `context.compaction.failed{code:"E_TIMEOUT"}` from the cancelled handler so
  `pending_compaction` is cleared. Without both, an LLM-backed summary is
  dead-lettered mid-call and the session stays stuck "compacting". A user
  interrupt during a context-prepare transaction must not set
  `interrupt_pending`: the compaction/reduction has no Agent-owned
  `llm.request` completion to clear it, and `_manual_ready` would then reject
  every later `/compact` as busy. `on_interrupt` sets the flag only for a real
  LLM request and clears it when cancelling a prepare transaction;
  `_close_half_round` clears a stale IDLE flag on restore (no provider stream
  survives a restart to deliver the late completion).
- Context injection (`agent.instructions`, default on):
  `AgentHost._activate` / `open_subagent_session` bind an
  `InstructionService`, reconcile user-global (`LINTEUM_HOME`,
  `LINTEUM_AGENTS_HOME`) and project-chain `AGENTS.md`/`CLAUDE.md` baselines
  before returning the handle, and publish `context.instructions.injected`
  (core-owned). The Agent reducer only appends source-tagged user messages
  (`source.kind="workspace-instructions"`, idle: `messages`; busy:
  `step_inbox`), never changes phase or publishes `llm.request`;
  `normalise_message` drops `source`, `_boundary_kind` returns `"other"` and
  `_has_user_input` ignores it. The renderer uses per-chain `max_bytes`
  (default/cap 64 KiB), batch-independent budgets, and splits an oversized
  batch into consecutive messages within `INLINE_LIMIT - 512`. Compaction
  reinjection copies instruction messages in the new record range to the
  tail with `reinjected_after` (baseline copy uses the replacement intro); no
  new WAL event and no disk read. Replay/restore never read files; live
  activation reconciles disk state and may publish a replacement baseline,
  reset text, or remove/replace updates. Phase 2: `ToolRuntime` invokes the
  optional `after_tool_success` hook before a successful terminal for
  `read_file`/`write_file`/`edit_file`; `InstructionService` serializes
  per-session reconcile with an in-memory overlay, probes baseline and
  touched/visible candidate groups, treats group read errors as atomic
  rollbacks and oversized files as temporarily unavailable, and publishes
  baseline-range changes separately from workspace-subfolder batches.
  Malformed injected payloads are observed with a warning, never stored.
- `OpenAIAdapter.astream` (and every subclass, including the DeepSeek adapter)
  forces `stream=True` on the wire even when `LlmRequest.stream` is false:
  `BaseAdapter.acomplete` is implemented as "a stream of one". A non-streaming
  request sent with `stream=False` makes the SDK return a bare
  `ChatCompletion`, and the accumulator's `async for` raises `TypeError`. The
  P2 `LLMSummarizer` is the non-streaming caller.
- `bus.publish` marks the event deduped and assigns `seq` before the WAL append
  (`bus/bus.py`). A WAL failure can drop a retry or leave a `seq` gap. On a
  reopened store the bus seeds `seq`/dedup from the WAL before the first publish.
- `WorkerPool` has two per-session lanes: `dispatch` (event handlers, default 4)
  and `execution` (`ToolRuntime` workers, default 4). They use independent
  semaphores, so a blocked tool cannot starve event dispatch; both still count
  toward `wait_until_idle()`. Background-task admission
  (`max_running_per_session`) caps execution independently.
- Capability plugins (`runtime/plugins`) are implemented for tools/skills/modes;
  hooks, adapters, transport plugins, plugin KV and remote install remain
  unimplemented. Plugins run **in-process** and are trusted like the host.
  `agent.plugins.allow` is the authorization boundary; an empty allowlist never
  imports plugin code. Loading a plugin does not change already-open tool
  tables (next `session.mode.set` or new session); unloading quiesces, drains
  in-flight calls, then revokes. Lifecycle events use the reserved per-process
  `session_id="host:<uuid>"` partition, so clients must not create `host` /
  `host:*` sessions. Replay/restore never import plugins or call `setup`.
- Persistent plugin management (`plugin.enable`/`plugin.disable`) is off unless
  `gateway.plugins.manage=true`; the flag is captured when `GatewayServer`
  starts. The commands only rewrite `agent.plugins.allow` through
  `ConfigService.set` — never hot-load/unload, never restart, never import plugin
  code. An allowlist supplied by an environment override is rejected with
  `E_PLUGIN_CONFIG`. The TUI gates `Ctrl+E`/`Ctrl+D` on both the
  `plugins.manage` feature and `plugin.list.manage`.
- Async ReAct / background tasks (`agent.background.enabled`, default **off**):
  `start`/`stop`/`list_tasks` are host-reserved names routed by the Agent, not
  `ToolSpec` entries. `BackgroundTaskManager` is the sole `background.*`
  subscriber; `ToolRuntime` and `SubagentOrchestrator` stay the sole subscribers
  of their own intent events and only echo `background`/`start_call_id`.
  Background work is process-local: restart recovery publishes `lost`, never
  re-executes. `state.pending_background` holds only start/stop/list call ids;
  `state.background` holds references only. Task terminals are user-role
  notification messages (never `tool` messages), and `state.step_inbox` defers
  user messages/notifications until the current step's tool results are paired.
  A start beyond `max_running_per_session` / `max_running_total` is accepted as
  `queued` (up to `max_queued_per_session`) instead of failing; promotion
  re-emits `background.started{status:"running"}` for the same task_id and must
  **not** pair the start call a second time. Only a full queue fails with
  `E_BACKGROUND_LIMIT`. `on_user` while busy buffers instead of pre-empting.
  Replay is WAL-derived: `replay_state` never needs `background_tools` or
  `auto_continue`.
- Turn steering / adoption (`agent.steering.enabled`, default **on**;
  `agent.session.input_policy` default `"steer"`): a `user.message` arriving
  mid-turn goes to `step_inbox`; adoptable foreground calls are offered to the
  manager as `background.adopt.requested`. Manager↔ToolRuntime is a two-phase
  handshake (`tool.call.adopt.requested` → `tool.call.adopted|rejected` →
  `background.started{adopted}` / `background.adopt.failed`); ToolRuntime is the
  authority and rejects approval-pending calls. Pairing is gated by
  `call_id in pending` + `adopted:true`, not by `promote_pending`; a real
  terminal that wins the race removes the id and the late Started is ignored.
  `promote_pending` must be cleared on every path that removes a call from
  `pending`. Non-adoptable calls continue to block the turn. A steering-routed
  `background.start.requested{steering:true}` that fails falls back to a
  foreground `tool.call.requested` with the same call_id, except `E_DENIED` /
  cancelled. Adopted calls keep the original model call id; the manager maps it
  through `_by_call` and the projector through `adopted_calls` so
  `tool.output.delta` still streams. Subagent adoption is **not** implemented.
  Recovery publishes `background.adopt.failed` for unmatched adopt requests and
  `lost` for started tasks without a terminal; it never re-executes.
- Cross-session memory, retrieval/RAG and CQRS projections beyond the session
  catalogue are not implemented yet. Do not assume their APIs exist.

## PR / commit

- Run the compile/import/ruff checks above before committing.
- Commit style from history: `feat(bus): ...`, `fix(runtime): ...`,
  `refactor!: ...`, `docs: ...`.
- Keep commits scoped. Never commit `.venv`, `__pycache__`, `.kilo/`,
  `config.yaml`, or generated `dist/` artifacts.
- If a public export changes, update `bus/__init__.py` or `runtime/__init__.py`.
- Only commit when asked.
