"""The Agent: a pure, event-driven reducer (§19).

The agent owns **no I/O**.  Every method here is a
``reduce(state, event) -> (new_state, [intent events])`` step: it appends final
results to ``messages`` (never ``delta`` — I4), maintains the ``pending`` barrier
(§18.2), advances the phase machine (§17) and publishes *intents* (``llm.request``
/ ``tool.call.requested`` / ``agent.completed``) for the effect layers to act on.

Two structural properties fall out of this shape:

* **P1/P11** — no ``await`` on a provider, no clock, no registry lookup: the
  reducer is replayable and the context is a derived view built on demand.
* **§18.2 barrier** — tools fan out concurrently but the loop only advances once
  ``pending`` is empty, which is how "session serial / tools parallel" is enacted.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
from typing import Optional, Sequence

from ...bus.artifact import NullArtifactStore, hydrate_events
from ...bus.errors import BusError, ErrorCode
from ...bus.event import INLINE_LIMIT, Event, uuid7
from ..context import (
    CommitCheck,
    ContextBuilder,
    ContextPolicy,
    PassthroughContextBuilder,
    build_compaction_snapshot,
    content_hash,
    decide,
    estimate_content_tokens,
    select_range,
    validate_compaction_commit,
)
from ..errors import ErrorSource, error_info
from ..instructions.payload import (
    is_instruction_message,
    validate_instruction_payload,
)
from ..instructions.reinject import reinject_compacted_instructions
from ..recovery import assert_supported_compaction_history
from ..reduction import has_reducible_text
from ..state import AgentState, Budget, phases
from ..state.checkpoint import Checkpointer

#: Marker appended to a message whose round the user interrupted (§16.3).  It is
#: written into ``content`` (so it survives into the provider context) and paired
#: with an ``interrupted`` flag host UIs can read.
INTERRUPT_TAG = "[interrupted by user]"

#: Sentinel for ``rebind`` arguments whose ``None`` is a meaningful value.
_UNSET = object()


class AgentBusy(RuntimeError):
    """The reducer surface cannot be replaced in the current phase."""

    def __init__(self, message: str = "agent is busy", *, phase=None) -> None:
        super().__init__(message)
        self.phase = phase


def _tag_interrupt(content) -> str:
    """Return ``content`` as text with :data:`INTERRUPT_TAG` appended.

    Accepts either a plain string or the canonical ``content`` part list and
    never leaves the tag off (an empty partial still yields the bare tag).
    """
    if isinstance(content, list):
        text = "".join(part.get("text", "") for part in content
                       if isinstance(part, dict) and part.get("type") == "text")
    else:
        text = content or ""
    text = (text or "").rstrip()
    return f"{text}\n\n{INTERRUPT_TAG}" if text else INTERRUPT_TAG


class Agent:
    def __init__(
        self,
        bus,
        *,
        session_id: str,
        model: str = "default",
        schemas=None,
        tools_schema=(),
        checkpointer: Optional[Checkpointer] = None,
        budget: Optional[Budget] = None,
        ctx_builder: Optional[ContextBuilder] = None,
        context_policy: Optional[ContextPolicy] = None,
        subagent_tools: frozenset[str] = frozenset(),
        background_tools: frozenset[str] = frozenset(),
        steering: bool = False,
        force_background_subagents: bool = False,
        promotable_tools: frozenset[str] = frozenset(),
        auto_continue: bool = True,
        cancel_on_interrupt: bool = False,
        auto_subscribe: bool = True,
        replay: bool = False,
        serialize: bool = True,
    ) -> None:
        self.bus = bus
        self.session_id = session_id
        self.model = model
        #: Reserved tool names the reducer routes to ``subagent.spawn.requested``
        #: instead of ``tool.call.requested`` (subagent design §3.1 / §6.1).
        #: Empty for child sessions, which is how ``max_depth=1`` is enforced.
        self._subagent_tools = frozenset(subagent_tools)
        #: Reserved names routed to ``background.*`` intents (``start`` / ``stop``
        #: / ``list_tasks``).  Empty for child sessions and when the feature is
        #: disabled, preserving today's behaviour exactly (D10/D11).
        self._background_tools = frozenset(background_tools)
        #: Turn steering: adopt in-flight foreground calls at a turn boundary
        #: and route new calls to the background while user input is pending.
        self._steering = bool(steering)
        #: ``agent.subagents.force_background`` — route every reserved
        #: ``spawn_subagent`` call straight to the background manager.
        self._force_background_subagents = bool(force_background_subagents)
        #: Ordinary tool names eligible for background routing/adoption.
        self._promotable_tools = frozenset(promotable_tools)
        #: ``agent.background.auto_continue`` — whether an idle session opens a
        #: new step when a completed/failed task terminal arrives (D8).
        self._auto_continue = bool(auto_continue)
        #: ``agent.background.cancel_on_interrupt`` — whether a user interrupt
        #: also cancels already-running background tasks (§7.8).
        self._cancel_on_interrupt = bool(cancel_on_interrupt)
        self.state = AgentState(session_id=session_id, trace_id=uuid7(), budget=budget or Budget())
        self.checkpointer = checkpointer
        self.ctx_builder = ctx_builder or PassthroughContextBuilder()
        self.context_policy = context_policy
        self._replaying = replay
        #: Serialise this session's reducer handlers (``WorkerPool`` permits up to
        #: four concurrent handlers per session; the reducer itself is not
        #: re-entrant).  A host that already provides its own lane can opt out.
        self._serialize = serialize
        self._reducer_lock = asyncio.Lock()
        #: Per-request-cycle suppression marks (spec §7.4).  Transient by
        #: design: they never enter state, checkpoints or the WAL, and replay
        #: neither reads nor writes them.
        self._reduction_attempted = False
        self._compaction_failed_this_cycle = False
        self._manual_cycle = False
        self._manual_decision = None
        #: Request id of the reduction accepted by the manual command, used to
        #: correlate a later ``failed{stage:"select"}`` terminal (P2 §8.1).
        self._manual_reduction_request_id: Optional[str] = None
        self._overflow_origin: Optional[dict] = None
        self._overflow_recovery_used = False
        #: Live subscriptions; ``close()`` removes them (needed for session
        #: eviction / host shutdown — the bus otherwise keeps the agent alive).
        self._unsubs: list = []
        if context_policy is not None and context_policy.enabled:
            missing = [
                name for name in ("view_message", "render_prefix")
                if not hasattr(self.ctx_builder, name)
            ]
            if missing:
                raise ValueError(
                    "context_policy requires a ContextBuilder with "
                    + " / ".join(missing)
                )
        self._schemas_provider = schemas          # callable -> list[dict] (ToolRegistry.schemas)
        self._static_schemas = tuple(tools_schema)
        if auto_subscribe:
            self.subscribe()

    # -- subscription -------------------------------------------------------
    def subscribe(self) -> None:
        """Attach the reducer handlers to the bus (idempotent).

        Every handler is wrapped in the per-session reducer lock.  The bus
        deliberately allows several handlers per session to run concurrently
        (§6.2 / ``bus/scheduler/pool.py``), which is fine for effect layers but
        would let two reducer events interleave on the same ``AgentState``.
        """
        if self._unsubs or self.bus is None:
            return
        bus = self.bus
        for pattern, handler in (
            ("user.message", self.on_user),
            ("context.instructions.injected", self.on_instructions_injected),
            ("user.interrupt", self.on_interrupt),
            ("llm.completed", self.on_llm),
            ("llm.failed", self.on_llm_failed),
            ("tool.call.completed", self.on_tool_done),
            ("tool.call.failed", self.on_tool_done),
            ("subagent.completed", self.on_subagent_done),
            ("subagent.failed", self.on_subagent_done),
            ("subagent.started", self.on_subagent_notice),
            ("subagent.progress", self.on_subagent_notice),
            ("approval.granted", self.on_approval),
            ("agent.resumed", self.on_resumed),
            ("context.compaction.applied", self.on_compaction_applied),
            ("context.compaction.failed", self.on_compaction_failed),
            ("context.compaction.removed", self.on_compaction_removed),
            # Persistent tool-output reductions (spec §8.3).
            ("context.reduction.applied", self.on_reduction_applied),
            ("context.reduction.failed", self.on_reduction_failed),
            ("system.plugin.loaded", self.on_tools_changed),
            ("system.plugin.unloaded", self.on_tools_changed),
            # async ReAct: the Agent pairs start/stop/list calls and reduces
            # task terminals into notifications (§7.1).
            ("background.started", self.on_background_started),
            ("background.start.failed", self.on_background_start_failed),
            ("background.adopt.failed", self.on_background_adopt_failed),
            ("background.stop.completed", self.on_background_stop_done),
            ("background.stop.failed", self.on_background_stop_done),
            ("background.list.completed", self.on_background_list_done),
            ("background.completed", self.on_background_terminal),
            ("background.failed", self.on_background_terminal),
            ("background.stopped", self.on_background_terminal),
            ("background.lost", self.on_background_terminal),
        ):
            self._unsubs.append(bus.on(pattern, self._serialized(handler)))

    def _serialized(self, handler):
        """Wrap ``handler`` so reducer events for this session never overlap."""
        if not self._serialize:
            return handler

        async def serialized(ev: Event) -> None:
            async with self._reducer_lock:
                await handler(ev)

        serialized.__name__ = getattr(handler, "__name__", "handler")
        serialized.__qualname__ = f"Agent.{serialized.__name__}"
        return serialized

    def unsubscribe(self) -> None:
        """Detach every handler (idempotent); the agent becomes inert."""
        for unsubscribe in self._unsubs:
            unsubscribe()
        self._unsubs.clear()

    async def rebind(
        self,
        *,
        ctx_builder: Optional[ContextBuilder] = None,
        context_policy=_UNSET,
        schemas=_UNSET,
        subagent_tools: Optional[frozenset[str]] = None,
        background_tools: Optional[frozenset[str]] = None,
        promotable_tools: Optional[frozenset[str]] = None,
        steering: Optional[bool] = None,
        model: Optional[str] = None,
        commit=None,
    ) -> None:
        """Replace the host-owned surface under the reducer lock (§10.2).

        Only ``idle`` sessions with no pending call, approval, compaction or
        interrupt may be rebound.  ``commit`` runs *before* the swap so a
        metadata/registry failure leaves the old surface intact.
        """
        async with self._reducer_lock:
            if (
                self.state.phase != phases.IDLE
                or self.state.pending
                or self.state.pending_compaction is not None
                or self.state.pending_reduction is not None
                or self.state.interrupt_pending
            ):
                raise AgentBusy(
                    f"cannot rebind while phase={self.state.phase!r}",
                    phase=self.state.phase,
                )

            new_builder = (
                ctx_builder if ctx_builder is not None else self.ctx_builder
            )
            new_policy = (
                self.context_policy
                if context_policy is _UNSET else context_policy
            )
            if new_policy is not None and getattr(new_policy, "enabled", False):
                missing = [
                    name for name in ("view_message", "render_prefix")
                    if not hasattr(new_builder, name)
                ]
                if missing:
                    raise ValueError(
                        "context_policy requires a ContextBuilder with "
                        + " / ".join(missing)
                    )

            if commit is not None:
                result = commit()
                if inspect.isawaitable(result):
                    await result

            self.ctx_builder = new_builder
            self.context_policy = new_policy
            if schemas is not _UNSET:
                self._schemas_provider = schemas
                if schemas is None:
                    self._static_schemas = ()
            if subagent_tools is not None:
                self._subagent_tools = frozenset(subagent_tools)
            if background_tools is not None:
                self._background_tools = frozenset(background_tools)
            if promotable_tools is not None:
                self._promotable_tools = frozenset(promotable_tools)
            if steering is not None:
                self._steering = bool(steering)
            if model is not None:
                # The model alias is host-owned; switching it here keeps the
                # swap under the same reducer lock as the rest of the surface.
                self.model = model

    async def request_compaction(self, *, reason: str = "manual") -> dict:
        """Start one manual compaction on an idle session (spec §7.7).

        The command is accepted as soon as the transaction is frozen: summary
        work continues in ``ContextCompactor`` and its outcome arrives as a
        ``context.compaction.applied`` / ``failed`` fact.  The returned dict
        therefore reports preconditions (``busy`` / ``disabled`` / ``replay``),
        acceptance (``stage``), or a synchronous failure (no safe range /
        publish failure), never the summary result.

        The whole check-and-start sequence runs under the reducer lock so a
        bus handler cannot interleave a ``user.message`` between the idle check
        and the THINKING transition.
        """
        async with self._reducer_lock:
            return await self._request_compaction(reason=reason or "manual")

    def _manual_ready(self) -> bool:
        """All preconditions for a manual transaction (spec §7.7)."""
        return (
            self.state.phase == phases.IDLE
            and not self.state.pending
            and not self.state.pending_subagents
            and not self.state.pending_background
            and not self.state.promote_pending
            and self.state.pending_compaction is None
            and self.state.pending_reduction is None
            and not self.state.interrupt_pending
            and not self.state.step_inbox
        )

    def _abort_manual_compaction(self) -> None:
        """Clear this attempt's transient marks and return to IDLE.

        Only used when the transaction never started (build/snapshot failure or
        cancellation); an accepted transaction is closed by its terminal fact,
        which owns the lock and the manual marks.
        """
        self._manual_cycle = False
        self._manual_decision = None
        self._manual_reduction_request_id = None
        self._reset_cycle_marks()
        self.state.pending_compaction = None
        self.state.pending_reduction = None
        self._flush_inbox()
        if phases.can_transition(self.state.phase, phases.IDLE):
            self.state.set_phase(phases.IDLE)
        self._tick()

    async def _request_compaction(self, *, reason: str) -> dict:
        policy = self.context_policy
        if self._replaying:
            return {"requested": False, "reason": "replay", "context_tokens": 0}
        if policy is None or not policy.enabled:
            return {"requested": False, "reason": "disabled", "context_tokens": 0}
        if not self._manual_ready():
            return {"requested": False, "reason": "busy", "context_tokens": 0}

        # Manual compaction always records the "manual" decision reason: it
        # selects the largest safe range and stability is checked on the raw
        # range alone (design §2.2.4 / §3.4).  The caller's optional label is
        # command-surface metadata and is not part of the event contract.
        self.state.set_phase(phases.THINKING)
        self._tick()
        try:
            plan = await self.ctx_builder.build(
                self.state, ev=None, tools=self.tools_schema,
            )
            plan_tokens = plan.estimated_tokens()
        except asyncio.CancelledError:
            self._abort_manual_compaction()
            raise
        except Exception:  # noqa: BLE001 - an unpriceable state is data
            decision = decide(0, policy, reason="manual", force=True)
            self._abort_manual_compaction()
            self._warn_context(
                decision, 0, "E_CONTEXT_COMPACTION_INVALID",
            )
            return {
                "requested": False,
                "reason": "invalid_state",
                "context_tokens": 0,
            }

        decision = decide(plan_tokens, policy, reason="manual", force=True)
        self._manual_cycle = True
        self._manual_decision = decision
        self._reduction_attempted = False
        self._compaction_failed_this_cycle = False
        try:
            # A. The manual path includes the reduction sub-step: try once,
            # then select on the rebuilt view (spec §7.7 step 3).
            if policy.tool_output_max_tokens > 0:
                candidate = self._pick_reduction_candidate(plan)
                if candidate is not None:
                    self._reduction_attempted = True
                    if await self._request_reduction(
                        None, plan, candidate, "manual",
                        inbox_flushed=False,
                    ):
                        request_id = (
                            (self.state.pending_reduction or {}).get(
                                "request_id", ""
                            )
                        )
                        self._manual_reduction_request_id = request_id or None
                        return {
                            "requested": True,
                            "stage": "reduction",
                            "request_id": request_id,
                            "context_tokens": plan_tokens,
                        }

            # B. Select immediately when there is no reduction to await.
            try:
                selection = select_range(
                    self.state, plan_tokens, policy, decision,
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - malformed state is data
                self._abort_manual_compaction()
                self._warn_context(
                    decision, plan_tokens, "E_CONTEXT_COMPACTION_INVALID",
                )
                return {
                    "requested": False,
                    "reason": "invalid_state",
                    "context_tokens": plan_tokens,
                }
            if selection is None:
                # No start fact exists, so there is nothing to fail: report
                # the structured result and leave the view unchanged.
                await self._compaction_prepare_failed(
                    None, plan, decision,
                )
                return {
                    "requested": False,
                    "reason": "nothing_to_compact",
                    "context_tokens": plan_tokens,
                }

            started = await self._start_compaction(
                None, plan, selection, decision, inbox_flushed=False,
            )
            if not started:
                # ``_start_compaction`` already cleared the lock and restored
                # IDLE; a publish failure is the only synchronous reason the
                # spec asks the command result to distinguish.
                return {
                    "requested": False,
                    "reason": "publish_failed",
                    "context_tokens": plan_tokens,
                }
            return {
                "requested": True,
                "stage": "compaction",
                "request_id": (
                    (self.state.pending_compaction or {}).get("request_id", "")
                ),
                "from_index": selection.from_index,
                "to_index": selection.to_index,
                "context_tokens": plan_tokens,
            }
        except asyncio.CancelledError:
            if self._manual_cycle:
                self._abort_manual_compaction()
            raise

    async def request_compaction_removal(
        self, request_id: Optional[str] = None,
    ) -> dict:
        """Undo the latest compaction record (phase-3 design §5.1).

        The record is removed under the reducer lock and only then published as
        ``context.compaction.removed``.  The post-publish ``_tick`` is the first
        snapshot point: a checkpoint must never capture the deletion before the
        WAL fact that explains it exists.  On any publish failure the record is
        restored and the state version/seq stay unchanged.
        """
        async with self._reducer_lock:
            if self._replaying:
                return {"removed": False, "reason": "replay"}
            if not self._manual_ready():
                return {"removed": False, "reason": "busy"}
            if not self.state.compactions:
                return {"removed": False, "reason": "none"}

            last = self.state.compactions[-1]
            if not isinstance(last, dict):
                return {"removed": False, "reason": "none"}
            latest_id = last.get("request_id")
            if not isinstance(latest_id, str) or not latest_id:
                return {"removed": False, "reason": "none"}
            if request_id is not None:
                if (
                    not isinstance(request_id, str)
                    or not request_id
                    or request_id != latest_id
                ):
                    return {
                        "removed": False,
                        "reason": "not_latest",
                        "latest": latest_id,
                    }

            record = dict(last)
            target_id = latest_id
            self.state.compactions.pop()
            event = Event.create(
                "context.compaction.removed",
                {
                    "request_id": target_id,
                    "from_index": record.get("from_index"),
                    "to_index": record.get("to_index"),
                    "reason": "user",
                },
                session_id=self.session_id,
                trace_id=self.state.trace_id,
            )
            try:
                committed = await self.bus.publish(event)
            except asyncio.CancelledError:
                self.state.compactions.append(record)
                raise
            except BusError:
                self.state.compactions.append(record)
                return {"removed": False, "reason": "publish_failed"}
            except BaseException:
                # Unexpected publish failures must not leave a popped record
                # with no WAL fact explaining it.
                self.state.compactions.append(record)
                raise
            if committed is None:
                self.state.compactions.append(record)
                return {"removed": False, "reason": "publish_failed"}

            self.state.observe(committed)
            self.state.note_compaction_terminal(target_id, "applied")
            self._tick()
            return {
                "removed": True,
                "request_id": target_id,
                "from_index": record.get("from_index"),
                "to_index": record.get("to_index"),
            }

    def close(self) -> None:
        """Release the bus subscriptions (alias of :meth:`unsubscribe`)."""
        self.unsubscribe()

    @property
    def tools_schema(self) -> list:
        if self._schemas_provider is not None:
            return list(self._schemas_provider())
        return list(self._static_schemas)

    def _mine(self, ev: Event) -> bool:
        """This agent only reduces its own session's events (§11 partitioning)."""
        return ev.session_id == self.session_id

    # ══════════════ pure reducer steps ══════════════

    async def on_user(self, ev: Event) -> None:
        if not self._mine(ev):
            return
        self.state.observe(ev)
        raw_content = ev.payload.get("content")
        if isinstance(raw_content, list) and raw_content:
            content = copy.deepcopy(raw_content)
        else:
            content = ev.payload.get("text", "")
        message = {"role": "user", "content": content}
        if self.state.phase == phases.IDLE:
            self._reset_turn_marks()
            # A new turn supersedes an unfinished context-prepare transaction
            # and any correlation with the previous request.  Without this, a
            # late completion for the old request could be accepted while a
            # reduction defers publishing the new one (spec §7.6).
            self.state.pending_compaction = None
            self.state.pending_reduction = None
            self.state.inflight_request_id = None
            self.state.interrupt_pending = False
            self.state.messages.append(message)
            self.state.set_phase(phases.THINKING)
            self._tick()
            await self._intent("llm.request", ev)
            return
        # A turn is already in flight: buffer the input and do not disturb the
        # provider stream.  It lands in ``messages`` at the turn boundary (D7 /
        # §7.7).  A running compaction is deliberately not cancelled: it will
        # finish and ``_intent`` flushes this message.
        self.state.step_inbox.append(message)
        self._tick()
        if self._steering and self.state.phase in (
            phases.ACTING, phases.AWAITING_TOOLS,
        ):
            await self._promote_inflight(ev)

    async def on_instructions_injected(self, ev: Event) -> None:
        """Append one workspace-instructions baseline/increment message.

        Pure state append: no phase change, no intent, no I/O.  The body must
        stay await-free so a published baseline reduces before any later
        ``user.message`` handler can acquire the reducer lock.
        """
        if not self._mine(ev):
            return
        problem = validate_instruction_payload(ev.payload)
        if problem is not None:
            self._instructions_warning(ev, problem)
            self.state.observe(ev)
            return
        self.state.observe(ev)
        messages = (
            ev.payload["messages"]
            if "messages" in ev.payload
            else [ev.payload["message"]]
        )
        stored_messages = [
            {
                "role": "user",
                "content": message["content"],
                "source": copy.deepcopy(message["source"]),
            }
            for message in messages
        ]
        if self.state.phase == phases.IDLE:
            self.state.messages.extend(stored_messages)
        else:
            self.state.step_inbox.extend(stored_messages)
        self._tick()

    def _instructions_warning(self, ev: Event, detail: str) -> None:
        self._log_instructions_warning(
            detail,
            msg="invalid workspace instructions event",
            event_id=getattr(ev, "id", ""),
            seq=getattr(ev, "seq", 0),
        )

    def _reinject_warning(self, detail: str) -> None:
        self._log_instructions_warning(
            detail,
            msg="workspace instruction reinjection skipped",
        )

    def _log_instructions_warning(
        self,
        detail: str,
        *,
        msg: str,
        event_id: str = "",
        seq: int = 0,
    ) -> None:
        emit = getattr(self.bus, "emit_log", None)
        if emit is None:
            return
        try:
            emit({
                "kind": "instructions",
                "level": "warning",
                "msg": msg,
                "session_id": self.session_id,
                "event_id": event_id,
                "seq": seq,
                "detail": detail,
            })
        except Exception:  # noqa: BLE001 - a log sink must never break the reducer
            pass

    def _call_name(self, call_id: str) -> Optional[str]:
        """Find the model's tool name for ``call_id`` in recorded messages."""
        for message in reversed(self.state.messages):
            for call in message.get("tool_calls") or ():
                if (call.get("call_id") or call.get("id")) == call_id:
                    return call.get("name")
        return None

    def _call_args(self, call_id: str) -> dict:
        for message in reversed(self.state.messages):
            for call in message.get("tool_calls") or ():
                if (call.get("call_id") or call.get("id")) != call_id:
                    continue
                args = call.get("args")
                if not isinstance(args, dict):
                    args = call.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except (TypeError, ValueError):
                        args = {}
                return dict(args) if isinstance(args, dict) else {}
        return {}

    def _has_user_input(self) -> bool:
        return any(
            not message.get("background_notification")
            and not is_instruction_message(message)
            for message in self.state.step_inbox
        )

    async def _promote_inflight(self, parent: Event) -> None:
        """Ask the manager to adopt each adoptable foreground call.

        Bookkeeping only: pairing is gated by ``call_id in pending`` when the
        manager's ``background.started{adopted}`` arrives (§6.6).
        """
        candidates = (
            self.state.pending
            - self.state.pending_background
            - self.state.cancelled
            - self.state.promote_pending
        )
        for call_id in sorted(candidates):
            name = self._call_name(call_id)
            if name is None or name not in self._promotable_tools:
                continue
            if call_id in self.state.pending_subagents:
                continue  # phase 1: tools only
            self.state.promote_pending.add(call_id)
            self._tick()
            try:
                await self._publish(parent.child("background.adopt.requested", {
                    "call_id": call_id,
                    "tool": name,
                    "kind": "tool",
                    "reason": "user message",
                }))
            except BusError:
                # Not committed: the call keeps running foreground and its
                # real terminal will close the turn.
                self.state.promote_pending.discard(call_id)
                self._tick()

    async def on_llm(self, ev: Event) -> None:
        if not self._mine(ev):
            return
        interrupted = bool(ev.payload.get("interrupted"))
        # Correlation: only the completion of the request we are waiting on is
        # live.  ``None`` means "no outstanding request", not a wildcard — a
        # new turn may be waiting on a reduction before it publishes.
        if ev.cause_id != self.state.inflight_request_id:
            return
        if not interrupted and self.state.interrupt_pending:
            interrupted = True  # fallback: no cancel wiring, tag the late completion anyway
        if not interrupted and self.state.phase != phases.THINKING:
            return  # late completion for a round that is no longer live (§16.3)
        self.state.observe(ev)

        message = dict(ev.payload["message"])
        # Keep the canonical tool_calls on the assistant message even when a
        # test/adapter only supplied the top-level ``tool_calls`` list.  The
        # executor normally already includes them; this is defensive.
        payload_calls = ev.payload.get("tool_calls") or []
        if payload_calls and not message.get("tool_calls"):
            message["tool_calls"] = [
                {
                    "id": call.get("call_id") or call.get("id"),
                    "name": call.get("name"),
                    "arguments": call.get("args") or call.get("arguments") or {},
                }
                for call in payload_calls
            ]
        if interrupted:
            # keep what the model produced before the interrupt, tag it, and do
            # NOT act on any partial tool call — the round is over (§16.3).
            message.pop("tool_calls", None)
            message["content"] = _tag_interrupt(message.get("content"))
            message["interrupted"] = True
            self.state.interrupt_pending = False
        self.state.messages.append(message)

        usage = ev.payload.get("usage") or {}
        cost = ev.payload.get("cost") or {}
        self.state.add_usage(
            input_tokens=usage.get("input_tokens", 0),
            output_tokens=usage.get("output_tokens", 0),
            usd=cost.get("total_usd", 0.0),
        )
        provider, actual = ev.payload.get("provider"), ev.payload.get("model_actual")
        if provider and actual:
            self.state.bound_model = f"{provider}/{actual}"  # record the pinned model (I25)

        if interrupted:                                     # round ends, tagged, no tools
            self._flush_inbox()                             # T5: never leave inbox behind
            if phases.can_transition(self.state.phase, phases.IDLE):
                self.state.set_phase(phases.IDLE)
            self._reset_turn_marks()
            self._tick()
            return

        calls = ev.payload.get("tool_calls") or []
        if not calls:
            if self.state.step_inbox:
                # Inputs/notifications arrived during this step: consume them in
                # a new step instead of ending the turn (§7.9).
                self.state.round += 1
                self._tick()
                await self._intent("llm.request", ev)
                return
            self.state.set_phase(phases.IDLE)  # thinking -> idle
            self._reset_turn_marks()
            self._tick()
            await self._publish(ev.child(
                "agent.completed", self._completed_payload(),
            ))
            return

        # fan out: register pending *before* publishing to avoid a race (§19).
        # Three disjoint routes: reserved background names, reserved subagent
        # names, and ordinary tools.  The model still speaks tool calls; only
        # the runtime fact differs (async ReAct design v0.1 §7.2).
        names = {call.get("call_id"): call.get("name") for call in calls}
        background_calls = [
            call for call in calls
            if names.get(call.get("call_id")) in self._background_tools
        ]
        subagent_calls = [
            call for call in calls
            if names.get(call.get("call_id")) in self._subagent_tools
        ]
        tool_calls = [
            call for call in calls
            if names.get(call.get("call_id")) not in self._background_tools
            and names.get(call.get("call_id")) not in self._subagent_tools
        ]
        forced_ids: set[str] = set()
        if self._force_background_subagents and subagent_calls:
            # Forced mode is an entry policy, not adoption: the call is a
            # background task from its first event and never enters
            # ``pending_subagents`` (force-background design D1/D2).
            forced_ids = {c["call_id"] for c in subagent_calls}
            background_calls = [*background_calls, *subagent_calls]
            subagent_calls = []
        # Turn steering: if user input is already waiting, route eligible new
        # ordinary calls straight to the background instead of starting them
        # foreground and immediately adopting them (§6.5).
        steering_calls = []
        if self._steering and self._has_user_input():
            steering_calls = [
                call for call in tool_calls
                if names.get(call.get("call_id")) in self._promotable_tools
            ]
            routed = {call["call_id"] for call in steering_calls}
            tool_calls = [
                call for call in tool_calls if call["call_id"] not in routed
            ]
        background_calls = [*background_calls, *steering_calls]
        steering_ids = {call["call_id"] for call in steering_calls}

        self.state.set_phase(phases.ACTING)                 # thinking -> acting
        self.state.pending = {c["call_id"] for c in calls}
        self.state.pending_subagents = {c["call_id"] for c in subagent_calls}
        self.state.pending_background = {c["call_id"] for c in background_calls}
        self.state.set_phase(phases.AWAITING_TOOLS)         # acting -> awaiting_tools
        self._tick()
        for call in subagent_calls:
            # ``background`` / ``start_call_id`` are host/manager-owned routing
            # keys: a model must not be able to smuggle them through its tool
            # args and turn a foreground spawn into a manager-owned child.
            args = {
                key: value
                for key, value in dict(call.get("args") or {}).items()
                if key not in ("background", "start_call_id")
            }
            await self._publish(ev.child("subagent.spawn.requested", {
                **args,
                "call_id": call["call_id"],     # host-owned, never model-overridable
            }))
        for call in background_calls:
            if call["call_id"] in forced_ids:
                await self._publish(ev.child("background.start.requested", {
                    "call_id": call["call_id"],
                    "tool": call.get("name"),
                    "args": call.get("args") or {},
                    "forced": True,
                    "reason": "subagents are background-only",
                }))
                continue
            if call["call_id"] in steering_ids:
                # An ordinary tool routed by steering, not the reserved
                # ``start`` wrapper.
                await self._publish(ev.child("background.start.requested", {
                    "call_id": call["call_id"],
                    "tool": call["name"],
                    "args": call.get("args") or {},
                    "steering": True,
                    "reason": "user input pending",
                }))
                continue
            await self._publish(ev.child(
                *self._background_intent(call),
            ))
        for call in tool_calls:
            await self._publish(ev.child("tool.call.requested", {
                "name": call["name"],
                "args": call.get("args") or {},
                "call_id": call["call_id"],
            }))

    async def on_tool_done(self, ev: Event) -> None:
        if not self._mine(ev):
            return
        if ev.payload.get("background"):
            # A background tool terminal is the manager's input, never a
            # foreground pairing (T4).  Observe only; no messages, no barrier.
            self.state.observe(ev)
            return
        call_id = ev.payload["call_id"]
        if call_id in self.state.cancelled:
            return  # result voided by an interrupt: never enters history (§16.3)
        if call_id not in self.state.pending:
            # Late/duplicate terminal, or an adopted call already paired via
            # ``background.started{adopted}``: never write a second tool result.
            self.state.observe(ev)
            return
        self.state.observe(ev)
        failed = not ev.payload.get("ok", True)
        raw_content = ev.payload.get("content")
        if isinstance(raw_content, list) and raw_content:
            content = list(raw_content)
        else:
            output = ev.payload.get("output")
            if output is None:
                output = ev.payload.get("error", "")
            content = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
            if failed and ev.payload.get("safety"):        # safety policy blocked this call
                info = ev.payload.get("error_info") or {}
                kind = (info.get("context") or {}).get("kind", "policy")
                content = f"[blocked by safety policy: {kind}] {content}"
        message = {"role": "tool", "tool_call_id": call_id, "content": content}
        if ev.payload.get("output_ref") is not None:
            message["output_ref"] = ev.payload["output_ref"]
        if ev.payload.get("output_tokens") is not None:
            message["output_tokens"] = ev.payload["output_tokens"]
        self.state.messages.append(message)
        self.state.pending.discard(call_id)
        self.state.pending_subagents.discard(call_id)  # defensive replay cleanup
        self.state.pending_background.discard(call_id)
        self.state.promote_pending.discard(call_id)
        await self._barrier(ev)

    async def on_subagent_notice(self, ev: Event) -> None:
        """Observe ``started`` / ``progress`` without touching messages or phase.

        These are UI/audit metadata.  Reducing them keeps ``last_ts`` and the
        replay anchor identical between a live run and ``replay_state`` (§6.1).
        """
        if not self._mine(ev):
            return
        self.state.observe(ev)

    async def on_subagent_done(self, ev: Event) -> None:
        """Pair one ``subagent.completed`` / ``subagent.failed`` (design §6.4).

        Usage is accounted **before** the cancellation/pending guards: a child
        that already spent tokens must hit the parent budget even when the
        result itself is voided by an interrupt.  ``subagent_usage_accounted``
        makes that at-most-once across duplicates, late events and replay.
        """
        if not self._mine(ev):
            return
        call_id = ev.payload.get("call_id")
        self.state.observe(ev)
        if ev.payload.get("background"):
            # Usage for a background child is accounted exactly once by
            # ``on_background_terminal`` (background_usage_accounted).  Doing it
            # here too would double-count the parent budget (§9.5 regression).
            return

        if call_id and call_id not in self.state.subagent_usage_accounted:
            usage = ev.payload.get("usage") or {}
            self.state.add_usage(
                input_tokens=usage.get("input_tokens", 0),
                output_tokens=usage.get("output_tokens", 0),
                usd=usage.get("usd", 0.0),
            )
            self.state.subagent_usage_accounted.add(call_id)

        if not call_id or call_id in self.state.cancelled:
            return  # voided by an interrupt: never enters history
        if call_id not in self.state.pending:
            return  # duplicate / late / post-restore terminal: never double-pair

        ok = bool(ev.payload.get("ok"))
        summary = ev.payload.get("summary") or ev.payload.get("error") or ""
        if not isinstance(summary, str):
            summary = json.dumps(summary, ensure_ascii=False)
        if not ok:
            code = ev.payload.get("code") or "E_SUBAGENT_FAILED"
            summary = f"[subagent failed: {code}] {summary}".rstrip()

        message = {
            "role": "tool",
            "tool_call_id": call_id,
            "content": summary,
            "subagent_session_id": ev.payload.get("child_session_id"),
        }
        if ev.payload.get("summary_ref") is not None:
            message["output_ref"] = ev.payload["summary_ref"]
        self.state.messages.append(message)
        self.state.pending.discard(call_id)
        self.state.pending_subagents.discard(call_id)
        self.state.pending_background.discard(call_id)
        self.state.promote_pending.discard(call_id)

        # ★ the barrier covers tools and subagents alike (design §3.4)
        await self._barrier(ev)

    async def on_llm_failed(self, ev: Event) -> None:
        if not self._mine(ev):
            return
        if ev.cause_id != self.state.inflight_request_id:
            return  # failure of a superseded request (or none outstanding)
        if self.state.phase != phases.THINKING:
            return  # late failure for a round that is no longer live (§16.3)
        self.state.observe(ev)
        code = ev.payload.get("code")
        if code != "E_CONTEXT_OVERFLOW":
            await self._end_round_with_error(
                ev, code=code, detail=ev.payload.get("error_info"),
            )
            return

        # Overflow is a recovery path, not a retry: one forced compaction and
        # one new request per turn (spec §7.6).  Replay reduces only recorded
        # facts, so it never decides or calls the builder here (P9).
        if self._replaying:
            return
        if self._overflow_recovery_used:
            await self._end_round_with_error(
                ev, code=code, detail=ev.payload.get("error_info"),
            )
            return
        policy = self.context_policy
        if policy is None or not policy.enabled:
            await self._end_round_with_error(
                ev, code=code, detail=ev.payload.get("error_info"),
            )
            return

        self._overflow_recovery_used = True
        self._overflow_origin = {
            "code": code,
            "error_info": ev.payload.get("error_info"),
            "request_id": self.state.inflight_request_id,
        }
        # Stay THINKING: the replacement must land before this round continues.
        built = await self._build_plan(ev)
        if built is None:
            return  # _build_plan preserved the original provider error
        plan, plan_tokens = built
        self._overflow_origin["context_digest"] = plan.digest
        self._overflow_origin["estimated_tokens"] = plan_tokens
        decision = decide(plan_tokens, policy, reason="overflow", force=True)
        await self._prepare_compaction(
            ev, plan, decision, inbox_flushed=False,
        )

    async def on_interrupt(self, ev: Event) -> None:
        if not self._mine(ev):
            return
        self.state.observe(ev)
        # cancelled round: stop in-flight tools and write a paired, interrupted
        # tool result for each one, so the assistant's tool_calls stay complete
        # and the model can see the round was cut short (§16.3).
        if self.state.pending:
            # Publish cancellation before writing the paired messages: the
            # orchestrator must never publish a terminal into the window where
            # the parent would pair it twice (design §6.5).
            if self.state.pending_subagents:
                await self._publish(ev.child("subagent.cancel.requested", {
                    "call_ids": sorted(self.state.pending_subagents),
                }))
            # ``pending_background`` also contains stop/list call ids; the
            # manager matches its own start handshakes and ignores the rest
            # (§7.8).  This closes a start that has not produced Started yet.
            if self.state.pending_background:
                await self._publish(ev.child("background.cancel.requested", {
                    "call_ids": sorted(self.state.pending_background),
                    "requested_by": "agent",
                }))
            foreground = (
                self.state.pending
                - self.state.pending_subagents
                - self.state.pending_background
            )
            if foreground:
                await self._publish(ev.child("tool.cancel.requested", {
                    "scope": "foreground",
                }))
            for call_id in sorted(self.state.pending):
                self.state.messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": INTERRUPT_TAG,
                    "interrupted": True,
                })
            self.state.cancelled |= self.state.pending   # drop the late real results
        elif (
            self.state.phase == phases.THINKING
            and self.state.pending_compaction is None
            and self.state.pending_reduction is None
        ):
            # LLM in flight: remember to tag its (partial) completion when it
            # arrives.  A context-prepare transaction is not an ``llm.request``
            # and has no Agent-owned completion; setting this flag there would
            # leave the session permanently "busy" for the next /compact.
            self.state.interrupt_pending = True

        # Background tasks are not killed by a user interrupt by default: they
        # are already asynchronous.  Opt-in via ``cancel_on_interrupt`` (§7.8).
        if self._cancel_on_interrupt and self.state.background:
            running = self.state.background_running_ids()
            if running:
                await self._publish(ev.child("background.cancel.requested", {
                    "task_ids": running,
                    "reason": "user interrupt",
                    "requested_by": "agent",
                }))

        # An in-flight context-prepare transaction must leave a terminal fact,
        # otherwise a late reducer result would be live-ignored but replayed
        # (spec §13.2 / T13).  The compaction terminal is published before the
        # lock is cleared by ``_reset_turn_marks`` below.
        pending_compaction = self.state.pending_compaction
        if pending_compaction is not None:
            request_id = pending_compaction.get("request_id", "")
            info = error_info(
                "E_CANCELLED",
                source=ErrorSource.AGENT.value,
                location="linteum_agent.runtime.agent.Agent.on_interrupt",
                message="context compaction cancelled by user interrupt",
                enters_history=False,
            ).to_dict()
            await self._publish(Event.create(
                "context.compaction.failed",
                {
                    "request_id": request_id,
                    "from_index": pending_compaction.get("from_index", -1),
                    "to_index": pending_compaction.get("to_index", -1),
                    "source_digest": pending_compaction.get("source_digest", ""),
                    "range_digest": pending_compaction.get("range_digest", ""),
                    "reason": pending_compaction.get("reason", ""),
                    "stability": pending_compaction.get("stability", ""),
                    "stage": "cancel",
                    "code": "E_CANCELLED",
                    "error_info": info,
                    "retryable": False,
                    "view_changed": False,
                },
                session_id=self.session_id,
                trace_id=self.state.trace_id,
                cause_id=request_id,
            ))
            self.state.note_compaction_terminal(request_id, "failed")

        if self.state.pending_reduction is not None:
            pending = self.state.pending_reduction
            info = error_info(
                "E_CANCELLED",
                source=ErrorSource.AGENT.value,
                location="linteum_agent.runtime.agent.Agent.on_interrupt",
                message="context reduction cancelled by user interrupt",
                enters_history=False,
            ).to_dict()
            # The envelope contract points terminators at the ``requested``
            # event, not at the interrupt that cancelled it (spec §3.1).
            await self._publish(Event.create(
                "context.reduction.failed",
                {
                    "request_id": pending.get("request_id", ""),
                    "message_index": pending.get("message_index", -1),
                    "tool_call_id": pending.get("tool_call_id"),
                    "stage": "cancel",
                    "code": "E_CANCELLED",
                    "error_info": info,
                    "retryable": False,
                    "view_changed": False,
                },
                session_id=self.session_id,
                trace_id=self.state.trace_id,
                cause_id=pending.get("request_id"),
            ))

        # A cancelled context-prepare transaction has no Agent-owned completion
        # that could clear the flag; do not strand the session as busy.
        self.state.interrupt_pending = False
        self.state.pending.clear()
        self.state.pending_subagents.clear()
        self.state.pending_background.clear()
        self.state.promote_pending.clear()
        self._flush_inbox()  # T5: idle implies an empty step inbox
        if phases.can_transition(self.state.phase, phases.IDLE):
            self.state.set_phase(phases.IDLE)
        self._reset_turn_marks()
        self._tick()

    async def on_compaction_applied(self, ev: Event) -> None:
        """Validate and commit one ``applied`` candidate (spec §6.5 / §11.2)."""
        if not self._mine(ev):
            return
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        request_id = payload.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            # No request correlation: an unsupported terminal is not a fact
            # this reducer can accept.  Report it; never write a record or
            # terminal.
            self._divergence(ev, "applied terminal has no request_id")
            self.state.observe(ev)
            return
        if self._replaying:
            self._replay_compaction_applied(ev, payload, request_id)
            return

        terminal = self.state.compaction_terminals.get(request_id)
        if terminal == "applied":
            self.state.observe(ev)  # idempotent duplicate
            return
        if terminal == "failed":
            self._divergence(ev, "applied after a failed terminal")
            self.state.observe(ev)
            return

        pending = self.state.pending_compaction
        if pending is None:
            return  # live late/superseded result: never mutates the view
        if request_id != pending.get("request_id"):
            self._divergence(ev, "terminal belongs to another transaction")
            return

        check = self._commit_check(payload, pending, request_id)
        if check.duplicate:
            self.state.pending_compaction = None
            self.state.note_compaction_terminal(request_id, "applied")
            self._tick()
            await self._after_compaction_success(ev, pending)
            return
        if not check.ok:
            # The compactor's applied is only a candidate.  A rejected candidate
            # becomes an Agent-authored visible failure terminal (spec §6.4).
            self.state.pending_compaction = None
            self.state.note_compaction_terminal(request_id, "failed")
            self._tick()
            info = error_info(
                check.code,
                source=ErrorSource.CONTEXT.value,
                location=(
                    "linteum_agent.runtime.agent.Agent.on_compaction_applied"
                ),
                message=check.message,
                retryable=False,
                enters_history=False,
            ).to_dict()
            try:
                await self._publish_compaction_failed(
                    pending, stage="validate", code=check.code, info=info,
                )
            except asyncio.CancelledError:
                raise
            except BusError:
                pass  # the lock is already cleared; continue the turn
            await self._after_compaction_failure(
                ev, pending, code=check.code, message=check.message,
            )
            return

        self.state.observe(ev)
        record = self._compaction_record(payload, request_id=request_id)
        self.state.compactions.append(record)
        self.state.pending_compaction = None
        self.state.note_compaction_terminal(request_id, "applied")
        reinject_compacted_instructions(
            self.state, record, warn=self._reinject_warning
        )
        self._tick()
        await self._after_compaction_success(ev, pending)

    def _replay_compaction_applied(
        self, ev: Event, payload: dict, request_id: str,
    ) -> None:
        """Replay one ``applied`` with the same pure check as live (K10)."""
        self.state.observe(ev)
        pending = self.state.pending_compaction
        if pending is not None and pending.get("request_id") == request_id:
            self.state.pending_compaction = None
        terminal = self.state.compaction_terminals.get(request_id)
        if terminal == "applied":
            return
        if terminal == "failed":
            self._divergence(ev, "applied after a failed terminal")
            return
        check = self._commit_check(payload, None, request_id)
        if check.duplicate:
            self.state.note_compaction_terminal(request_id, "applied")
            return
        if not check.ok:
            # Replay never publishes; the recovery scan reports the missing
            # Agent-authored failed terminal later (spec §11.2).
            self.state.note_compaction_terminal(request_id, "failed")
            return
        record = self._compaction_record(payload, request_id=request_id)
        self.state.compactions.append(record)
        self.state.note_compaction_terminal(request_id, "applied")
        reinject_compacted_instructions(
            self.state, record, warn=self._reinject_warning
        )
        if str(payload.get("reason") or "") == "manual":
            self._flush_inbox()
            if self.state.phase != phases.IDLE and phases.can_transition(
                self.state.phase, phases.IDLE
            ):
                self.state.set_phase(phases.IDLE)

    @staticmethod
    def _removal_index(value) -> Optional[int]:
        """Parse one removal range endpoint; bools and junk are mismatches."""
        if isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _compaction_record_by_id(self, request_id: str) -> Optional[dict]:
        for record in self.state.compactions:
            if isinstance(record, dict) and record.get("request_id") == request_id:
                return record
        return None

    def _removal_range_matches(self, payload: dict, record: dict) -> bool:
        return (
            self._removal_index(payload.get("from_index"))
            == self._removal_index(record.get("from_index"))
            and self._removal_index(payload.get("to_index"))
            == self._removal_index(record.get("to_index"))
        )

    async def on_compaction_removed(self, ev: Event) -> None:
        """Apply one ``context.compaction.removed`` fact (phase-3 §5.2/§5.3).

        The command path already deleted the record and recorded the terminal,
        so the live delivery usually only confirms it.  A directly published
        event (or a WAL replay) takes the same checks and performs the delete
        itself.  Only the latest record may be removed: deleting a middle range
        would break the continuity invariant.
        """
        if not self._mine(ev):
            return
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        request_id = payload.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            self._divergence(ev, "removal has no request_id")
            self.state.observe(ev)
            return
        if self._replaying:
            self._replay_compaction_removed(ev, payload, request_id)
            return

        record = self._compaction_record_by_id(request_id)
        if record is None:
            if request_id in self.state.compaction_terminals:
                # Command path already deleted it, or a WAL tail duplicate:
                # this is an idempotent confirmation, not a divergence.
                self.state.observe(ev)
                return
            self._divergence(ev, "removal has no matching compaction record")
            return

        last = self.state.compactions[-1] if self.state.compactions else None
        if last is None or last.get("request_id") != request_id:
            self._divergence(ev, "removal targets a non-latest record")
            return
        if not self._removal_range_matches(payload, record):
            self._divergence(ev, "removal range does not match the record")
            return

        self.state.observe(ev)
        self.state.compactions.pop()
        # Keep the terminal as "applied": a late duplicate ``applied`` must not
        # recreate the record in either live or replay mode.
        self.state.note_compaction_terminal(request_id, "applied")

    def _replay_compaction_removed(
        self, ev: Event, payload: dict, request_id: str,
    ) -> None:
        """Replay one removal with the same logical checks as live."""
        self.state.observe(ev)
        record = self._compaction_record_by_id(request_id)
        if record is None:
            if request_id in self.state.compaction_terminals:
                return  # checkpoint already includes the deletion
            self._divergence(ev, "removal has no matching compaction record")
            return

        last = self.state.compactions[-1] if self.state.compactions else None
        if last is None or last.get("request_id") != request_id:
            self._divergence(ev, "removal targets a non-latest record")
            return
        if not self._removal_range_matches(payload, record):
            self._divergence(ev, "removal range does not match the record")
            return

        self.state.compactions.pop()
        self.state.note_compaction_terminal(request_id, "applied")

    async def on_compaction_failed(self, ev: Event) -> None:
        """Reduce a failed terminal: clear the matching lock, then continue."""
        if not self._mine(ev):
            return
        self.state.observe(ev)
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        request_id = payload.get("request_id")
        if not isinstance(request_id, str) or not request_id:
            # An unsupported failure has no request correlation and therefore
            # cannot clear a lock or write a terminal.
            self._divergence(ev, "failed terminal has no request_id")
            return
        terminal = self.state.compaction_terminals.get(request_id)
        if terminal == "applied":
            self._divergence(ev, "failed after an accepted applied")
            return
        if terminal == "failed":
            return  # idempotent duplicate / own validate terminal
        pending = self.state.pending_compaction
        self.state.note_compaction_terminal(request_id, "failed")
        if pending is None or request_id != pending.get("request_id"):
            if pending is not None:
                self._divergence(ev, "failed terminal belongs to another transaction")
            elif self._replaying:
                self._replay_manual_terminal(payload, None)
            return
        self.state.pending_compaction = None
        self._tick()
        if self._replaying:
            self._replay_manual_terminal(payload, pending)
            return
        await self._after_compaction_failure(
            ev, pending,
            code=str(payload.get("code") or ""),
            message=str(payload.get("stage") or ""),
        )

    def _replay_manual_terminal(
        self, payload: dict, pending: Optional[dict],
    ) -> None:
        """Mirror the live manual terminal's flush + IDLE on replay (§11.3)."""
        reason = str(payload.get("reason") or (pending or {}).get("reason") or "")
        if reason != "manual":
            return
        self._flush_inbox()
        if self.state.phase != phases.IDLE and phases.can_transition(
            self.state.phase, phases.IDLE
        ):
            self.state.set_phase(phases.IDLE)

    async def _after_compaction_success(self, ev: Event, pending: dict) -> None:
        """Reason-specific continuation after a committed checkpoint."""
        reason = str(pending.get("reason") or "pressure")
        if reason == "manual":
            had_inbox = bool(self.state.step_inbox)
            self._manual_cycle = False
            self._manual_decision = None
            self._manual_reduction_request_id = None
            self._reset_cycle_marks()
            self._flush_inbox()
            if had_inbox:
                # Input that arrived during the transaction must get a reply
                # (P2 §8.2); the request below carries the flushed message.
                self._tick()
                await self._intent("llm.request", ev)
                return
            if phases.can_transition(self.state.phase, phases.IDLE):
                self.state.set_phase(phases.IDLE)
            self._tick()
            return
        if reason == "overflow":
            await self._finish_overflow_success(ev)
            return
        await self._intent("llm.request", ev)

    async def _finish_overflow_success(self, ev: Event) -> None:
        """Retry once after an overflow compaction, or keep the original error."""
        policy = self.context_policy
        built = await self._build_plan(ev)
        if built is None:
            return
        plan, plan_tokens = built
        origin = self._overflow_origin or {}
        origin_tokens = origin.get("estimated_tokens")
        if (
            policy is not None
            and policy.enabled
            and plan_tokens <= policy.hard_limit_tokens
            and origin_tokens is not None
            and plan_tokens < origin_tokens
            and plan.digest != origin.get("context_digest")
        ):
            # Overflow recovery publishes without flushing inbox, matching the
            # request that triggered it (spec §7.6 / §11.2).
            await self._retry_after_overflow(ev, plan, inbox_flushed=False)
            return
        await self._finish_overflow_failure(ev)

    async def _after_compaction_failure(
        self, ev: Event, pending: dict, *, code: str = "", message: str = "",
    ) -> None:
        """Reason-specific continuation after a failed transaction (§11.3)."""
        policy = self.context_policy
        if policy is None or not policy.enabled:
            await self._end_round_with_error(
                ev,
                code=code or "E_CONTEXT_COMPACTION_INVALID",
                detail=None,
            )
            return
        # The transaction is over, so buffered input may rejoin history now.
        had_inbox = bool(self.state.step_inbox)
        self._flush_inbox()
        if had_inbox:
            self._tick()
        built = await self._build_plan(ev)
        if built is None:
            return
        plan, plan_tokens = built
        decision = decide(
            plan_tokens, policy,
            reason=str(pending.get("reason") or "pressure"), force=True,
        )
        self._compaction_failed_this_cycle = True
        await self._compaction_prepare_failed(
            ev, plan, decision,
            code=code,
            message=message,
            inbox_flushed=True,
            continue_inbox=had_inbox,
        )

    def _commit_check(
        self, payload: dict, pending: Optional[dict], request_id: str,
    ) -> CommitCheck:
        try:
            return validate_compaction_commit(
                self.state, payload,
                builder=self.ctx_builder,
                tools=self.tools_schema,
                pending=pending,
                checkpoint_version=payload.get("checkpoint_version"),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - malformed candidates are data
            return CommitCheck(
                False, "E_CONTEXT_COMPACTION_INVALID",
                f"commit check failed: {exc}",
            )

    @staticmethod
    def _safe_int(value, default: int = 0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @classmethod
    def _compaction_record(
        cls, payload: dict, *, request_id: str,
    ) -> dict:
        start = cls._safe_int(payload.get("from_index"), 0)
        end = cls._safe_int(payload.get("to_index"), 0)
        usage = payload.get("usage")
        canonical_usage = {}
        if isinstance(usage, dict):
            for key in ("input_tokens", "output_tokens", "cache_read_tokens"):
                value = usage.get(key)
                if isinstance(value, bool):
                    continue
                if isinstance(value, (int, float)):
                    canonical_usage[key] = value
        return {
            "request_id": request_id,
            "from_index": start,
            "to_index": end,
            "summary": payload.get("summary", ""),
            "tokens": cls._safe_int(payload.get("tokens"), 0),
            "range_tokens": cls._safe_int(payload.get("range_tokens"), 0),
            "checkpoint_tokens": cls._safe_int(
                payload.get("checkpoint_tokens"), 0,
            ),
            "freed_tokens": cls._safe_int(payload.get("freed_tokens"), 0),
            "source_digest": payload.get("source_digest", ""),
            "range_digest": payload.get("range_digest", ""),
            "reason": payload.get("reason", ""),
            "stability": payload.get("stability", ""),
            "summarizer": payload.get("summarizer", ""),
            "fallback": bool(payload.get("fallback", False)),
            "usage": canonical_usage,
            "chunks": cls._safe_int(payload.get("chunks"), 1) or 1,
            "prompt_version": payload.get("prompt_version", ""),
            "checkpoint_version": payload.get("checkpoint_version"),
            "schema": 2,
        }

    async def _publish_manual_no_range(
        self, request_id: str, *, code: str, message: str,
    ) -> None:
        """Close an accepted manual reduction with a visible no-range terminal.

        The command already returned ``requested:true, stage:"reduction"``, so a
        silent warning would leave every client's banner waiting forever.
        """
        info = error_info(
            code,
            source=ErrorSource.CONTEXT.value,
            location=(
                "linteum_agent.runtime.agent.Agent._compaction_prepare_failed"
            ),
            message=message or "no safe range remains after reduction",
            retryable=False,
            enters_history=False,
        ).to_dict()
        self.state.note_compaction_terminal(request_id, "failed")
        try:
            await self._publish(Event.create(
                "context.compaction.failed",
                {
                    "request_id": request_id,
                    "from_index": -1,
                    "to_index": -1,
                    "source_digest": "",
                    "range_digest": "",
                    "reason": "manual",
                    "stability": "range",
                    "stage": "select",
                    "code": code,
                    "error_info": info,
                    "retryable": False,
                    "view_changed": False,
                },
                session_id=self.session_id,
                trace_id=self.state.trace_id,
                cause_id=request_id,
            ))
        except BusError:
            pass  # the manual cycle is already over; warning remains in the log

    async def _publish_compaction_failed(
        self, pending: dict, *, stage: str, code: str, info: dict,
    ) -> None:
        request_id = pending.get("request_id", "")
        emit = getattr(self.bus, "emit_log", None)
        if emit is not None:
            emit({
                "kind": "context.compaction",
                "level": "warning",
                "msg": "context compaction rejected by the agent",
                "session_id": self.session_id,
                "request_id": request_id,
                "from_index": pending.get("from_index", -1),
                "to_index": pending.get("to_index", -1),
                "reason": pending.get("reason", ""),
                "stage": stage,
                "code": code,
            })
        await self._publish(Event.create(
            "context.compaction.failed",
            {
                "request_id": request_id,
                "from_index": pending.get("from_index", -1),
                "to_index": pending.get("to_index", -1),
                "source_digest": pending.get("source_digest", ""),
                "range_digest": pending.get("range_digest", ""),
                "reason": pending.get("reason", ""),
                "stability": pending.get("stability", ""),
                "stage": stage,
                "code": code,
                "error_info": info,
                "retryable": False,
                "view_changed": False,
            },
            session_id=self.session_id,
            trace_id=self.state.trace_id,
            cause_id=request_id,
        ))

    def _divergence(self, ev: Event, detail: str) -> None:
        """Report a live/replay terminal-order divergence without writing WAL."""
        emit = getattr(self.bus, "emit_log", None)
        if emit is None:
            return
        try:
            emit({
                "kind": "context.compaction",
                "level": "warning",
                "msg": "compaction divergence",
                "session_id": self.session_id,
                "detail": detail,
                "event_id": getattr(ev, "id", ""),
                "seq": getattr(ev, "seq", 0),
                "request_id": (
                    (ev.payload or {}).get("request_id")
                    if isinstance(ev.payload, dict) else None
                ),
            })
        except Exception:  # noqa: BLE001 - a log sink must never break the reducer
            pass

    async def on_approval(self, ev: Event) -> None:
        if not self._mine(ev):
            return
        self.state.observe(ev)
        if self.state.phase == phases.AWAITING_APPROVAL:
            self.state.set_phase(phases.THINKING)
            self._tick()
            await self._intent("llm.request", ev)

    async def on_resumed(self, ev: Event) -> None:
        if not self._mine(ev):
            return
        self.state.observe(ev)
        if self.state.phase == phases.PAUSED:
            self.state.set_phase(phases.THINKING)
            self._tick()
            await self._intent("llm.request", ev)

    async def on_tools_changed(self, ev: Event) -> None:
        """Plugins loaded/unloaded -> rebuild the schema so the LLM sees them (§27.1)."""
        del ev
        _ = self.tools_schema

    # ══════════════ background reducer steps (§7) ══════════════

    @staticmethod
    def _background_intent(call: dict) -> tuple:
        """Map one reserved background call to its intent event (§7.2).

        Malformed argument shapes are **not** raised here — the manager returns
        ``background.start.failed`` / ``background.stop.failed`` so a bad model
        JSON cannot crash the reducer (errors are data, P4).
        """
        name = call.get("name")
        raw = call.get("args")
        args = raw if isinstance(raw, dict) else {}
        call_id = call.get("call_id")
        if name == "start":
            payload = {
                "call_id": call_id,
                "tool": args.get("tool") if isinstance(raw, dict) else None,
                "args": args.get("args") if isinstance(raw, dict) else None,
            }
            if "reason" in args:
                payload["reason"] = args.get("reason")
            return "background.start.requested", payload
        if name == "stop":
            payload = {
                "call_id": call_id,
                "task_id": args.get("task_id") if isinstance(raw, dict) else None,
            }
            if "reason" in args:
                payload["reason"] = args.get("reason")
            return "background.stop.requested", payload
        return "background.list.requested", {"call_id": call_id}

    async def on_background_started(self, ev: Event) -> None:
        """Pair a ``start`` call, or update a queued task that just got a slot.

        The first ``background.started`` for a start call pairs the tool result
        and advances the barrier.  A later one for the same task_id (queued ->
        running) only updates metadata: the start call is already paired and no
        new message is allowed (§7.3).
        """
        if not self._mine(ev):
            return
        self.state.observe(ev)
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        call_id = payload.get("call_id")
        if not call_id or call_id in self.state.cancelled:
            return  # voided by an interrupt: never enters history
        task_id = payload.get("task_id")
        status = payload.get("status")
        if status not in ("queued", "running"):
            status = "running"

        if payload.get("adopted"):
            # Turn steering: pair the original tool_call with a synthetic
            # ``backgrounded`` result.  The gate is ``call_id in pending``, not
            # ``promote_pending``: the real terminal may have won the race and
            # already remapped it (§6.7).
            self.state.promote_pending.discard(call_id)
            if call_id in self.state.pending:
                content = json.dumps({
                    "status": "backgrounded",
                    "task_id": task_id,
                    "tool": payload.get("name"),
                    "kind": payload.get("kind", "tool"),
                    "note": (
                        "Moved to the background because new user input "
                        "arrived. Use stop(task_id=...) to cancel."
                    ),
                }, ensure_ascii=False)
                self.state.messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": self._clip_content(content),
                })
                self.state.pending.discard(call_id)
                self.state.pending_background.discard(call_id)
                if isinstance(task_id, str) and task_id:
                    self.state.background[task_id] = {
                        "task_id": task_id,
                        "name": payload.get("name"),
                        "kind": payload.get("kind", "tool"),
                        "status": status,
                        "start_call_id": call_id,
                        "started_seq": int(ev.seq or 0),
                        "finished_seq": None,
                        "output_ref": None,
                        "code": None,
                        "error": None,
                        "adopted": True,
                    }
                await self._barrier(ev)
                return
            # The real terminal already paired the call: observe only; do not
            # record meta or the later background.completed would notify twice.
            self._tick()
            return

        if (
            call_id in self.state.pending
            and call_id in self.state.pending_background
        ):
            content = json.dumps({
                "status": "queued" if status == "queued" else "started",
                "task_id": task_id,
                "tool": payload.get("name"),
                "kind": payload.get("kind", "tool"),
                "note": (
                    "Queued until a background slot is free. "
                    "Use stop(task_id=...) to cancel."
                    if status == "queued"
                    else "Use stop(task_id=...) to cancel."
                ),
            }, ensure_ascii=False)
            self.state.messages.append({
                "role": "tool",
                "tool_call_id": call_id,
                "content": content,
            })
            self.state.pending.discard(call_id)
            self.state.pending_background.discard(call_id)
            if isinstance(task_id, str) and task_id:
                self.state.background[task_id] = {
                    "task_id": task_id,
                    "name": payload.get("name"),
                    "kind": payload.get("kind", "tool"),
                    "status": status,
                    "start_call_id": call_id,
                    "started_seq": int(ev.seq or 0),
                    "finished_seq": None,
                    "output_ref": None,
                    "code": None,
                    "error": None,
                    "adopted": False,
                }
            await self._barrier(ev)
            return

        # Queued task promoted to running: no second pairing, no barrier.
        meta = (
            self.state.background.get(task_id)
            if isinstance(task_id, str) else None
        )
        if (
            meta is not None
            and meta.get("status") == "queued"
            and status == "running"
        ):
            meta["status"] = "running"
            self._tick()

    async def on_background_start_failed(self, ev: Event) -> None:
        """Pair a rejected ``start`` and advance the barrier (§7.3)."""
        if not self._mine(ev):
            return
        self.state.observe(ev)
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        call_id = payload.get("call_id")
        if not call_id or call_id in self.state.cancelled:
            return
        if (
            call_id not in self.state.pending
            or call_id not in self.state.pending_background
        ):
            return
        # Turn steering routed this ordinary call through the background path;
        # the request never executed.  Fall back to a foreground call (D15) so
        # capacity/allowlist/assembly failures do not fail a runnable tool.
        if (
            payload.get("steering")
            and not payload.get("recovered")
            and payload.get("code") not in (
                ErrorCode.E_DENIED.value,
                ErrorCode.E_BACKGROUND_CANCELLED.value,
            )
        ):
            name = payload.get("tool") or self._call_name(call_id)
            args = payload.get("args")
            if not isinstance(args, dict):
                args = self._call_args(call_id)
            if name:
                self.state.pending_background.discard(call_id)
                self._tick()
                await self._publish(ev.child("tool.call.requested", {
                    "name": name,
                    "args": args,
                    "call_id": call_id,
                }))
                return
        failure = {
            "status": "failed",
            "code": payload.get("code"),
            "error": payload.get("error"),
        }
        if payload.get("tool") is not None:
            failure["tool"] = payload.get("tool")
        content = json.dumps(failure, ensure_ascii=False)
        self.state.messages.append({
            "role": "tool",
            "tool_call_id": call_id,
            "content": self._clip_content(content),
        })
        self.state.pending.discard(call_id)
        self.state.pending_background.discard(call_id)
        await self._barrier(ev)

    async def on_background_adopt_failed(self, ev: Event) -> None:
        """Clear adoption bookkeeping; the call keeps running foreground.

        No tool message is written: the real terminal will pair the call, and
        the user message stays buffered until that turn boundary (§6.9).
        """
        if not self._mine(ev):
            return
        self.state.observe(ev)
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        call_id = payload.get("call_id")
        if call_id:
            self.state.promote_pending.discard(call_id)
        self._tick()

    async def on_background_stop_done(self, ev: Event) -> None:
        """Pair ``background.stop.completed`` / ``.failed`` (§7.4)."""
        if not self._mine(ev):
            return
        self.state.observe(ev)
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        call_id = payload.get("call_id")
        if not call_id or call_id in self.state.cancelled:
            return
        if (
            call_id not in self.state.pending
            or call_id not in self.state.pending_background
        ):
            return
        if ev.type == "background.stop.failed":
            content = json.dumps({
                "status": "failed",
                "code": payload.get("code"),
                "error": payload.get("error"),
            }, ensure_ascii=False)
        else:
            content = json.dumps({
                "status": payload.get("status", "stopping"),
                "task_id": payload.get("task_id"),
                "already_finished": bool(payload.get("already_finished")),
            }, ensure_ascii=False)
        self.state.messages.append({
            "role": "tool",
            "tool_call_id": call_id,
            "content": self._clip_content(content),
        })
        self.state.pending.discard(call_id)
        self.state.pending_background.discard(call_id)
        await self._barrier(ev)

    async def on_background_list_done(self, ev: Event) -> None:
        """Pair ``background.list.completed`` (§7.4)."""
        if not self._mine(ev):
            return
        self.state.observe(ev)
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        call_id = payload.get("call_id")
        if not call_id or call_id in self.state.cancelled:
            return
        if (
            call_id not in self.state.pending
            or call_id not in self.state.pending_background
        ):
            return
        content = json.dumps(
            {"tasks": payload.get("tasks") or []}, ensure_ascii=False,
        )
        self.state.messages.append({
            "role": "tool",
            "tool_call_id": call_id,
            "content": self._clip_content(content),
        })
        self.state.pending.discard(call_id)
        self.state.pending_background.discard(call_id)
        await self._barrier(ev)

    async def on_background_terminal(self, ev: Event) -> None:
        """Reduce one task terminal into a normal user-role notification (§7.5).

        Usage is accounted **before** the metadata guard so a child that already
        spent tokens still hits the parent budget when its ``Started`` result was
        voided by an interrupt.  ``background_usage_accounted`` keeps that
        at-most-once across duplicates and replay.
        """
        if not self._mine(ev):
            return
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        task_id = payload.get("task_id")
        self.state.observe(ev)

        usage = payload.get("usage") or {}
        if (
            isinstance(task_id, str)
            and task_id
            and usage
            and task_id not in self.state.background_usage_accounted
        ):
            self.state.add_usage(
                input_tokens=usage.get("input_tokens", 0),
                output_tokens=usage.get("output_tokens", 0),
                usd=usage.get("usd", 0.0),
            )
            self.state.background_usage_accounted.add(task_id)

        meta = self.state.background.get(task_id)
        if meta is None:
            return  # unknown / pruned / start was voided: account only, no notice
        status = payload.get("status") or ev.type.rsplit(".", 1)[-1]
        if meta.get("status") in (
            "completed", "failed", "stopped", "lost",
        ):
            return  # T2: first terminal wins

        meta.update({
            "status": status,
            "finished_seq": int(ev.seq or 0),
            "output_ref": (
                payload.get("output_ref") or payload.get("summary_ref")
            ),
            "code": payload.get("code"),
            "error": payload.get("error"),
            "duration_ms": payload.get("duration_ms"),
            "recovered": bool(payload.get("recovered", False)),
        })
        self.state.prune_background(keep_task_id=task_id)

        message = self._background_notification(ev, payload, status)
        if self.state.phase == phases.IDLE:
            self.state.messages.append(message)
        else:
            self.state.step_inbox.append(message)  # D7: flush at step end

        auto_continue = (
            not self._replaying
            and self.state.phase == phases.IDLE
            and not payload.get("recovered")
            and ev.type in ("background.completed", "background.failed")
            and self._auto_continue
        )
        if auto_continue:
            self.state.set_phase(phases.THINKING)
            self.state.round += 1
        self._tick()
        if auto_continue:
            await self._intent("llm.request", ev)

    def _background_notification(self, ev: Event, payload: dict, status: str) -> dict:
        task_id = payload.get("task_id")
        name = payload.get("name") or "task"
        kind = payload.get("kind") or "tool"
        lines = [f"[background task {task_id}] status: {status}"]
        lines.append(f"{'subagent' if kind == 'subagent' else 'tool'}: {name}")
        if payload.get("duration_ms") is not None:
            lines.append(f"duration_ms: {int(payload['duration_ms'])}")
        body = payload.get("output")
        if kind == "subagent" and payload.get("summary") is not None:
            body = payload.get("summary")
        if body is not None:
            if not isinstance(body, str):
                body = json.dumps(body, ensure_ascii=False)
            if body:
                lines.append("output:")
                lines.append(body)
        if status == "failed":
            if payload.get("code"):
                lines.append(f"code: {payload['code']}")
            if payload.get("error"):
                lines.append(f"error: {payload['error']}")
        elif status == "stopped":
            lines.append(
                f"requested_by: {payload.get('requested_by') or 'unknown'}"
            )
            if payload.get("reason"):
                lines.append(f"reason: {payload['reason']}")
        elif status == "lost":
            lines.append(f"reason: {payload.get('reason') or 'process restart'}")
        content = self._clip_content("\n".join(lines))
        message = {
            "role": "user",
            "content": content,
            "background_notification": True,
            "background_task_id": task_id,
            "background_status": status,
        }
        if payload.get("output_ref") is not None:
            message["output_ref"] = payload["output_ref"]
        if payload.get("summary_ref") is not None:
            message["output_ref"] = payload["summary_ref"]
        return message

    @staticmethod
    def _clip_content(content: str) -> str:
        """Keep one message under ``INLINE_LIMIT`` (I15 / §10.1)."""
        encoded = content.encode("utf-8")
        budget = INLINE_LIMIT - 512
        if len(encoded) <= budget:
            return content
        text = encoded[:budget].decode("utf-8", "ignore")
        return text + "\n…(truncated)"

    async def _barrier(self, ev: Event) -> None:
        """The convergence barrier for tools, subagents and background calls."""
        # S3: a call that has left ``pending`` can no longer be waiting for an
        # adoption outcome.  Individual handlers discard eagerly; this keeps a
        # checkpoint taken at the barrier from ever carrying a stale id.
        self.state.promote_pending &= self.state.pending
        if self.state.pending:
            self.state.set_phase(phases.AWAITING_TOOLS)
            self._tick()
            return
        self.state.set_phase(phases.THINKING)
        self.state.round += 1
        self._tick()
        await self._intent("llm.request", ev)

    # -- step inbox / completed payload helpers -----------------------------
    def _flush_inbox(self) -> None:
        """Move buffered inputs into history immediately before a request."""
        if self.state.step_inbox:
            self.state.messages.extend(self.state.step_inbox)
            self.state.step_inbox.clear()

    def _background_summary(self) -> dict:
        ids = self.state.background_running_ids()
        return {"background_running": len(ids), "background_task_ids": ids}

    def _completed_payload(self) -> dict:
        return {"round": self.state.round, **self._background_summary()}

    # ══════════════ intents & bookkeeping ══════════════

    async def _intent(self, etype: str, parent: Event) -> None:
        if self._replaying:
            return
        if (
            self.state.pending_compaction is not None
            or self.state.pending_reduction is not None
        ):
            # Yield before flushing/building: a context-prepare transaction owns
            # the view until its terminal fact arrives (T5 / T8).
            return
        if (reason := self.state.budget.check(self.state)):
            if phases.can_transition(self.state.phase, phases.PAUSED):
                self.state.set_phase(phases.PAUSED)
            self._tick()
            info = error_info("E_BUDGET", source=ErrorSource.AGENT.value,
                              location="linteum_agent.runtime.agent.Agent._intent",
                              message=reason, enters_history=False).to_dict()
            await self._publish(parent.child("system.budget.exceeded",
                                                {"reason": reason, "code": "E_BUDGET",
                                                 "round": self.state.round,
                                                 "error_info": info}))
            return
        had_inbox = bool(self.state.step_inbox)
        self._flush_inbox()
        if had_inbox:
            self._tick()  # the flush is a state change; keep version/seq aligned
        built = await self._build_plan(parent)
        if built is None:
            return
        plan, plan_tokens = built

        policy = self.context_policy
        if policy is None or not policy.enabled:
            await self._publish_request(parent, plan, etype)
            return
        # The decision must happen before ``llm.request`` is published: once it
        # is, the message list is a WAL fact and compaction can only affect the
        # next request (spec §7.1 / P2).
        decision = decide(plan_tokens, policy, reason="pressure")
        if decision.kind == "none":
            await self._publish_request(parent, plan, etype)
            return
        if (
            self.state.pending_compaction is not None
            or self.state.pending_reduction is not None
        ):
            return  # one context-prepare transaction per session
        await self._prepare_compaction(
            parent, plan, decision, inbox_flushed=True,
        )

    async def _build_plan(self, parent: Event):
        """Build and price the current view; a failure becomes a WAL fact.

        Both ``build`` and the pricing call can fail on malformed state.  The
        failure must end the round visibly (spec §7.5); during overflow
        recovery it must preserve the provider's original error (§7.6).
        """
        try:
            plan = await self.ctx_builder.build(
                self.state, ev=parent, tools=self.tools_schema,
            )
            return plan, plan.estimated_tokens()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - unpriceable state is data
            if self._overflow_origin is not None:
                await self._finish_overflow_failure(parent)
            else:
                await self._context_unpriceable(parent, exc)
            return None

    async def _publish_request(
        self, parent: Event, plan, etype: str, *, inbox_flushed: bool = True,
    ) -> None:
        """Publish the current envelope and start a fresh attempt cycle.

        ``inbox_flushed`` records whether the rendered plan already includes
        ``step_inbox``.  Recovery requests deliberately publish without
        flushing (spec §7.6), so replay must know which rule applied; older
        WAL entries default to the historical "flushed" behaviour.
        """
        request = parent.child(etype, {
            "context_digest": plan.digest,
            "messages": plan.to_provider_messages(),
            "tools": list(plan.tools),
            "round": self.state.round,
            "model": self.model,
            "inbox_flushed": bool(inbox_flushed),
        })
        # a new request supersedes any prior one: correlate completions by cause id
        self.state.inflight_request_id = request.id
        self.state.last_context_digest = plan.digest
        self.state.interrupt_pending = False
        await self._publish(request)
        self._reset_cycle_marks()

    async def _prepare_compaction(
        self, parent: Event, plan, decision, *, inbox_flushed: bool,
    ) -> None:
        """Stage two: reduce, rebuild, then select a range (spec §7.2).

        ``inbox_flushed`` is carried through to every request this method
        publishes so replay can reproduce the live flush decision exactly.
        """
        if self.state.pending_compaction is not None:
            return  # one frozen transaction per session
        if self._compaction_failed_this_cycle:
            await self._skip_new_compaction(
                parent, plan, decision, inbox_flushed=inbox_flushed,
            )
            return

        # A. deterministic reduction: one attempt per request cycle.  The
        # result arrives as ``context.reduction.applied|failed`` and re-enters
        # this method through ``_after_reduction``.
        policy = self.context_policy
        if (
            decision.kind in ("wanted", "forced")
            and policy is not None
            and policy.tool_output_max_tokens > 0
            and not self._reduction_attempted
        ):
            candidate = self._pick_reduction_candidate(plan)
            if candidate is not None:
                self._reduction_attempted = True
                if await self._request_reduction(
                    parent, plan, candidate, decision.reason,
                    inbox_flushed=inbox_flushed,
                ):
                    return

        # B. rebuild: recorded reductions are applied by the builder.
        built = await self._build_plan(parent)
        if built is None:
            return
        plan, plan_tokens = built

        # C. did reduction (or the rebuild) make the envelope cheap enough?
        if decision.reason == "pressure" and plan_tokens <= decision.trigger_tokens:
            await self._publish_request(
                parent, plan, "llm.request", inbox_flushed=inbox_flushed,
            )
            return
        if (
            decision.reason == "overflow"
            and plan_tokens <= decision.hard_limit_tokens
        ):
            origin = self._overflow_origin or {}
            origin_tokens = origin.get("estimated_tokens")
            # Retry only after a replacement actually landed and shrank the
            # view (design §2.2.3); resending an unchanged over-limit payload
            # would just consume the one recovery.
            if (
                origin_tokens is not None
                and plan_tokens < origin_tokens
                and plan.digest != origin.get("context_digest")
            ):
                await self._retry_after_overflow(
                    parent, plan, inbox_flushed=inbox_flushed,
                )
            else:
                await self._finish_overflow_failure(parent)
            return

        # D. select a safe, worthwhile range (pure; no WAL write).
        try:
            selection = select_range(
                self.state, plan_tokens, self.context_policy, decision,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - malformed state is a fact
            if self._overflow_origin is not None:
                await self._finish_overflow_failure(parent)
            else:
                await self._context_unpriceable(parent, exc)
            return
        if selection is None:
            await self._compaction_prepare_failed(
                parent, plan, decision, inbox_flushed=inbox_flushed,
            )
            return
        await self._start_compaction(
            parent, plan, selection, decision, inbox_flushed=inbox_flushed,
        )

    async def _start_compaction(
        self, parent, plan, selection, decision, *, inbox_flushed: bool,
    ) -> bool:
        """Freeze the range, set the lock, then publish the start fact (spec §9.2).

        Returns ``True`` only when the start fact was committed; every failure
        path has already applied the trigger's failure semantics and cleared the
        lock.  Other callers may ignore the result, while the manual entry point
        uses it to distinguish "accepted" from "publish failed".

        Snapshot, lock and publish happen in one reducer step.  The live
        reducer deliberately does not flush ``step_inbox`` here: buffered input
        stays out of ``messages`` until the terminal fact arrives, which is what
        keeps a ``view``-stable transaction stable (T8).  ``inbox_flushed`` is
        recorded only so replay can reproduce the flush the caller already did.
        """
        policy = self.context_policy
        if policy is None:  # defensive: a selection implies an enabled policy
            await self._compaction_prepare_failed(
                parent, plan, decision, inbox_flushed=inbox_flushed,
            )
            return False
        try:
            snapshot = build_compaction_snapshot(
                self.state, plan, selection, decision, policy,
                tools=self.tools_schema, builder=self.ctx_builder,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - malformed state is data
            if self._overflow_origin is not None:
                await self._finish_overflow_failure(parent)
            else:
                await self._compaction_prepare_failed(
                    parent, plan, decision,
                    message=f"compaction snapshot could not be built: {exc}",
                    inbox_flushed=inbox_flushed,
                )
            return False
        snapshot["inbox_flushed"] = bool(inbox_flushed)

        request = (
            parent.child("context.compaction.requested", snapshot)
            if parent is not None
            else Event.create(
                "context.compaction.requested", snapshot,
                session_id=self.session_id, trace_id=self.state.trace_id,
            )
        )
        # T3: the lock exists before the WAL fact becomes visible.
        self.state.pending_compaction = {
            "request_id": request.id,
            "from_index": snapshot["from_index"],
            "to_index": snapshot["to_index"],
            "source_digest": snapshot["source_digest"],
            "range_digest": snapshot["range_digest"],
            "reason": snapshot["reason"],
            "stability": snapshot["stability"],
            "target_tokens": snapshot["target_tokens"],
            "range_tokens": snapshot["range_tokens"],
        }
        self._tick()
        try:
            await self._publish(request)
        except asyncio.CancelledError:
            self.state.pending_compaction = None
            raise
        except BusError as exc:
            # No start fact was committed: the transaction never began.  Do not
            # fabricate a ``failed`` terminal (spec §9.2 / design §4.6).
            self.state.pending_compaction = None
            self._tick()
            await self._compaction_prepare_failed(
                parent, plan, decision, code=exc.code, message=str(exc),
                inbox_flushed=inbox_flushed,
            )
            return False
        # A compaction start fact now owns the terminal; the reduction id is no
        # longer the correlation anchor for a no-range failure.
        self._manual_reduction_request_id = None
        return True

    # -- tool-output reduction transaction (spec §8.3) ---------------------
    def _pick_reduction_candidate(self, plan) -> Optional[dict]:
        """The largest over-budget tool message with no record; ties -> lowest."""
        del plan  # the candidate scan is a pure function of state
        policy = self.context_policy
        if policy is None or policy.tool_output_max_tokens <= 0:
            return None
        recorded: set = set()
        for record in self.state.reductions:
            if not isinstance(record, dict):
                continue
            try:
                recorded.add(int(record["message_index"]))
            except (KeyError, TypeError, ValueError):
                continue
        # Only visible tool messages may be reduced; a checkpoint-covered
        # range is not rendered, so trimming it would waste the one attempt
        # (design §3.2).
        last_to = 0
        if self.state.compactions:
            try:
                last_to = int(self.state.compactions[-1]["to_index"])
            except (KeyError, TypeError, ValueError):
                last_to = 0
        best: Optional[dict] = None
        best_key = None
        for index, message in enumerate(self.state.messages):
            if index < last_to or index in recorded:
                continue
            if message.get("role") != "tool":
                continue
            content = message.get("content")
            if not has_reducible_text(content):
                continue
            tokens = estimate_content_tokens(content)
            if tokens <= policy.tool_output_max_tokens:
                continue
            key = (-tokens, index)
            if best_key is None or key < best_key:
                best_key = key
                best = {
                    "message_index": index,
                    "tool_call_id": message.get("tool_call_id"),
                    "content": content,
                    "original_tokens": tokens,
                }
        return best

    async def _request_reduction(
        self, parent: Event, plan, candidate: dict, reason: str, *,
        inbox_flushed: bool,
    ) -> bool:
        """Publish one reduction request and install its lock (spec §8.3)."""
        if self.state.pending_compaction is not None:
            return False  # reduction and compaction locks are mutually exclusive
        policy = self.context_policy
        content = candidate["content"]
        request = Event.create(
            "context.reduction.requested",
            {
                "message_index": candidate["message_index"],
                "tool_call_id": candidate["tool_call_id"],
                "content": content,
                "original_hash": content_hash(content),
                "original_tokens": candidate["original_tokens"],
                "target_tokens": (
                    policy.tool_output_max_tokens if policy is not None else 0
                ),
                "source_digest": plan.digest,
                "reason": reason,
                "inbox_flushed": bool(inbox_flushed),
            },
            session_id=self.session_id,
            trace_id=self.state.trace_id,
            cause_id=parent.id if parent is not None else None,
        )
        self.state.pending_reduction = {
            "request_id": request.id,
            "message_index": candidate["message_index"],
            "tool_call_id": candidate["tool_call_id"],
            "original_hash": content_hash(content),
            "original_tokens": candidate["original_tokens"],
            "source_digest": plan.digest,
            "reason": reason,
        }
        self.state.interrupt_pending = False
        self._tick()
        try:
            await self._publish(request)
        except asyncio.CancelledError:
            self.state.pending_reduction = None
            raise
        except BusError:
            self.state.pending_reduction = None
            self._tick()
            return False
        return True

    async def on_reduction_applied(self, ev: Event) -> None:
        """Validate and record a reduction terminal (live, late or replay)."""
        if not self._mine(ev):
            return
        self.state.observe(ev)
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        message_index = self._payload_index(payload)
        request_id = payload.get("request_id") or ev.cause_id or ev.id
        pending = self.state.pending_reduction

        if pending is None:
            # Late, duplicate or replay fact: apply only when it still matches
            # the current original and no record exists (spec §8.4).
            if self._reduction_recorded(request_id, message_index):
                return
            if not self._valid_reduction(payload, message_index, pending=None):
                return
            self._apply_reduction(payload, request_id)
            self._tick()
            return

        if request_id != pending.get("request_id"):
            return  # belongs to another transaction; leave the lock alone
        if not self._valid_reduction(payload, message_index, pending=pending):
            self.state.pending_reduction = None
            self._tick()
            await self._publish_reduction_failed(
                ev, pending, stage="validate",
                code="E_CONTEXT_REDUCTION_INVALID",
                message="reduction result failed validation",
            )
            await self._after_reduction(ev)
            return
        if self._reduction_recorded(request_id, message_index):
            # The persistent fact already exists; this transaction cannot add
            # another record for the index, so release the lock and continue.
            self.state.pending_reduction = None
            self._tick()
            await self._after_reduction(ev)
            return
        self._apply_reduction(payload, request_id)
        self.state.pending_reduction = None
        self._tick()
        await self._after_reduction(ev)

    async def on_reduction_failed(self, ev: Event) -> None:
        """Clear the lock for the matching transaction and continue the flow."""
        if not self._mine(ev):
            return
        self.state.observe(ev)
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        request_id = payload.get("request_id") or ev.cause_id
        pending = self.state.pending_reduction
        if pending is None or request_id != pending.get("request_id"):
            return  # terminal for an unknown/other transaction
        self.state.pending_reduction = None
        self._tick()
        if self._replaying:
            return
        emit = getattr(self.bus, "emit_log", None)
        if emit is not None:
            emit({
                "kind": "context.reduction",
                "level": "warning",
                "msg": "context reduction failed",
                "session_id": self.session_id,
                "request_id": pending.get("request_id", ""),
                "message_index": pending.get("message_index", -1),
                "stage": payload.get("stage", ""),
                "code": payload.get("code", ""),
                "reason": pending.get("reason", ""),
            })
        await self._after_reduction(ev)

    async def _after_reduction(self, ev: Event) -> None:
        """Continue the interrupted flow: manual, overflow, or a new intent."""
        if (
            self._replaying
            or self.state.phase != phases.THINKING
            or self.state.pending_compaction is not None
        ):
            # A late reduction may land while a compaction transaction is
            # frozen; the view change is handled by the commit stability check,
            # never by starting a second transaction over the live lock.
            return
        policy = self.context_policy
        if self._manual_cycle and self._manual_decision is not None:
            built = await self._build_plan(ev)
            if built is None:
                return
            plan, _ = built
            await self._prepare_compaction(
                ev, plan, self._manual_decision, inbox_flushed=False,
            )
            return
        if self._overflow_origin is not None and policy is not None and policy.enabled:
            built = await self._build_plan(ev)
            if built is None:
                return
            plan, plan_tokens = built
            decision = decide(
                plan_tokens, policy, reason="overflow", force=True,
            )
            await self._prepare_compaction(
                ev, plan, decision, inbox_flushed=False,
            )
            return
        await self._intent("llm.request", ev)

    def _valid_reduction(self, payload: dict, message_index: int, *, pending) -> bool:
        """Shared live/replay validation of one ``applied`` payload (§8.3)."""
        if message_index < 0 or message_index >= len(self.state.messages):
            return False
        message = self.state.messages[message_index]
        if message.get("role") != "tool":
            return False
        tool_call_id = payload.get("tool_call_id")
        if message.get("tool_call_id") != tool_call_id:
            return False
        if payload.get("original_hash") != content_hash(message.get("content")):
            return False
        content = payload.get("content")
        if not content:
            return False
        try:
            tokens = int(payload.get("tokens", -1))
            original_tokens = int(payload.get("original_tokens", -1))
        except (TypeError, ValueError):
            return False
        if tokens < 0 or tokens >= original_tokens:
            return False
        if estimate_content_tokens(content) != tokens:
            return False
        if pending is not None:
            if message_index != pending.get("message_index"):
                return False
            if tool_call_id != pending.get("tool_call_id"):
                return False
            if payload.get("original_hash") != pending.get("original_hash"):
                return False
            if original_tokens != pending.get("original_tokens"):
                return False
            if payload.get("source_digest") != pending.get("source_digest"):
                return False
        return True

    def _reduction_recorded(self, request_id: str, message_index: int) -> bool:
        for record in self.state.reductions:
            if not isinstance(record, dict):
                continue
            if record.get("request_id") == request_id:
                return True
            try:
                if int(record.get("message_index", -1)) == message_index:
                    return True
            except (TypeError, ValueError):
                continue
        return False

    def _apply_reduction(self, payload: dict, request_id: str) -> None:
        self.state.reductions.append({
            "request_id": request_id,
            "message_index": int(payload["message_index"]),
            "tool_call_id": payload.get("tool_call_id"),
            "original_hash": payload.get("original_hash", ""),
            "original_tokens": int(payload.get("original_tokens", 0)),
            "tokens": int(payload.get("tokens", 0)),
            "content": payload.get("content"),
            "source_digest": payload.get("source_digest", ""),
            "reducer": payload.get("reducer") or "deterministic",
        })

    async def _publish_reduction_failed(
        self, parent: Event, pending: dict, *, stage: str, code: str, message: str,
    ) -> None:
        info = error_info(
            code,
            source=ErrorSource.CONTEXT.value,
            location="linteum_agent.runtime.agent.Agent.on_reduction_applied",
            message=message,
            retryable=False,
            enters_history=False,
        ).to_dict()
        await self._publish(Event.create(
            "context.reduction.failed",
            {
                "request_id": pending.get("request_id", ""),
                "message_index": pending.get("message_index", -1),
                "tool_call_id": pending.get("tool_call_id"),
                "stage": stage,
                "code": code,
                "error_info": info,
                "retryable": False,
                "view_changed": False,
            },
            session_id=self.session_id,
            trace_id=self.state.trace_id,
            cause_id=pending.get("request_id"),
        ))

    @staticmethod
    def _payload_index(payload: dict) -> int:
        try:
            return int(payload.get("message_index", -1))
        except (TypeError, ValueError):
            return -1

    def _replay_reduction_lock(self, ev: Event) -> None:
        """Rebuild the live ``pending_reduction`` from a replayed request.

        Live validation against the lock is what makes a divergent reducer
        result visible; replay must follow the same branch, otherwise a result
        rejected live would be applied on replay (K10).
        """
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        if payload.get("inbox_flushed", True):
            self._flush_inbox()
        message_index = self._payload_index(payload)
        if message_index < 0:
            return
        try:
            original_tokens = int(payload.get("original_tokens", 0))
        except (TypeError, ValueError):
            return
        self.state.pending_reduction = {
            "request_id": ev.id,
            "message_index": message_index,
            "tool_call_id": payload.get("tool_call_id"),
            "original_hash": payload.get("original_hash"),
            "original_tokens": original_tokens,
            "source_digest": payload.get("source_digest", ""),
            "reason": payload.get("reason", ""),
        }

    async def _skip_new_compaction(
        self, parent: Event, plan, decision, *, inbox_flushed: bool,
    ) -> None:
        """A failure already happened this cycle: never start a second one."""
        plan_tokens = plan.estimated_tokens()
        if decision.reason == "manual":
            self._manual_cycle = False
            self._manual_decision = None
            self._reset_cycle_marks()
            self._flush_inbox()
            if phases.can_transition(self.state.phase, phases.IDLE):
                self.state.set_phase(phases.IDLE)
            self._tick()
            return
        if decision.reason == "overflow":
            await self._finish_overflow_failure(parent)
            return
        if plan_tokens <= decision.hard_limit_tokens:
            await self._publish_request(
                parent, plan, "llm.request", inbox_flushed=inbox_flushed,
            )
        else:
            await self._context_overflow(
                parent, plan,
                message="context exceeds the hard limit after a failed compaction",
            )

    async def _compaction_prepare_failed(
        self, parent: Event, plan, decision, *, code: str = "", message: str = "",
        inbox_flushed: bool = True, continue_inbox: bool = False,
    ) -> None:
        """No safe range (or no transaction): apply §7.5 failure semantics."""
        plan_tokens = plan.estimated_tokens()
        if decision.reason == "manual":
            request_id = self._manual_reduction_request_id
            had_inbox = bool(self.state.step_inbox) or continue_inbox
            self._manual_cycle = False
            self._manual_decision = None
            self._manual_reduction_request_id = None
            self._reset_cycle_marks()
            self._flush_inbox()
            if had_inbox:
                self._tick()
            if request_id is not None:
                # The command already answered ``requested:true`` with the
                # reduction id; its outcome must be a terminal, not silence.
                await self._publish_manual_no_range(
                    request_id, code=code or "E_CONTEXT_COMPACTION_NO_RANGE",
                    message=message,
                )
                self._compaction_failed_this_cycle = True
            if had_inbox and parent is not None:
                # A failed manual transaction must not immediately start a
                # second automatic compaction in the same cycle.
                self._compaction_failed_this_cycle = True
                await self._intent("llm.request", parent)
                return
            if phases.can_transition(self.state.phase, phases.IDLE):
                self.state.set_phase(phases.IDLE)
            self._tick()
            self._warn_context(
                decision, plan_tokens, code or "E_CONTEXT_COMPACTION_NO_RANGE",
            )
            return
        if decision.reason == "overflow":
            # Never overwrite the provider's original code / error_info.
            await self._finish_overflow_failure(parent)
            return
        self._warn_context(
            decision, plan_tokens, code or "E_CONTEXT_COMPACTION_NO_RANGE",
        )
        if plan_tokens <= decision.hard_limit_tokens:
            await self._publish_request(
                parent, plan, "llm.request", inbox_flushed=inbox_flushed,
            )
        else:
            await self._context_overflow(
                parent, plan, code="E_CONTEXT_OVERFLOW",
                message=message or "context exceeds hard limit with no safe range",
            )

    def _warn_context(self, decision, plan_tokens: int, code: str) -> None:
        """Observability only: a warning is never a WAL fact (spec §7.5)."""
        emit = getattr(self.bus, "emit_log", None)
        if emit is None:
            return
        emit({
            "kind": "context.compaction",
            "level": "warning",
            "msg": "context compaction skipped/failed",
            "session_id": self.session_id,
            "reason": decision.reason,
            "estimated_tokens": plan_tokens,
            "trigger_tokens": decision.trigger_tokens,
            "hard_limit_tokens": decision.hard_limit_tokens,
            "code": code,
        })

    async def _context_unpriceable(self, parent: Event, exc: Exception) -> None:
        """A state the builder cannot price ends the round visibly (§7.5)."""
        self._flush_inbox()
        if phases.can_transition(self.state.phase, phases.IDLE):
            self.state.set_phase(phases.IDLE)
        self._reset_turn_marks()
        self._tick()
        info = error_info(
            "E_INTERNAL",
            source=ErrorSource.AGENT.value,
            location="linteum_agent.runtime.agent.Agent._intent",
            message=f"context could not be priced: {exc}",
            exc=exc,
            enters_history=False,
        ).to_dict()
        await self._publish(parent.child("agent.completed", {
            "round": self.state.round,
            "finish": "error",
            "code": "E_INTERNAL",
            "error_info": info,
            **self._background_summary(),
        }))

    async def _retry_after_overflow(
        self, parent: Event, plan, *, inbox_flushed: bool,
    ) -> None:
        """Publish exactly one fresh request after a successful recovery."""
        await self._publish_request(
            parent, plan, "llm.request", inbox_flushed=inbox_flushed,
        )
        self._overflow_origin = None

    async def _finish_overflow_failure(self, parent: Event) -> None:
        """End the round with the provider's original overflow fact."""
        origin = self._overflow_origin or {}
        code = origin.get("code") or "E_CONTEXT_OVERFLOW"
        detail = origin.get("error_info")
        await self._end_round_with_error(parent, code=code, detail=detail)

    async def _end_round_with_error(
        self, parent: Event, *, code, detail=None,
    ) -> None:
        self._flush_inbox()  # T5: an error path still returns to idle cleanly
        if phases.can_transition(self.state.phase, phases.IDLE):
            self.state.set_phase(phases.IDLE)
        self._reset_turn_marks()
        self._tick()
        payload = {
            "round": self.state.round,
            "finish": "error",
            "code": code,
            **self._background_summary(),
        }
        if detail is not None:   # carry structured detail through
            payload["error_info"] = detail
        await self._publish(parent.child("agent.completed", payload))

    def _reset_cycle_marks(self) -> None:
        """Reset suppression that is scoped to one ``llm.request`` cycle."""
        self._reduction_attempted = False
        self._compaction_failed_this_cycle = False

    def _reset_turn_marks(self) -> None:
        """Reset every transient mark at a turn boundary (spec §7.4 / §9.4)."""
        self._reset_cycle_marks()
        self._manual_cycle = False
        self._manual_decision = None
        self._overflow_origin = None
        self._overflow_recovery_used = False
        # An idle session must never retain a context-prepare lock; a leaked
        # lock would let a late reducer terminal resume a finished turn.
        self.state.pending_compaction = None
        self.state.pending_reduction = None

    async def _context_overflow(self, parent: Event, plan, *,
                                code: str = "E_CONTEXT_OVERFLOW",
                                message: str = "context exceeds budget with no compactable turn") -> None:
        self._flush_inbox()  # T5: this path returns the session to idle
        if phases.can_transition(self.state.phase, phases.IDLE):
            self.state.set_phase(phases.IDLE)
        self._reset_turn_marks()
        self._tick()
        info = error_info(
            code,
            source=ErrorSource.AGENT.value,
            location="linteum_agent.runtime.agent.Agent._intent",
            message=message,
            enters_history=False,
            context={"context_tokens": plan.estimated_tokens()},
        ).to_dict()
        await self._publish(parent.child("agent.completed", {
            "round": self.state.round,
            "finish": "error",
            "code": code,
            "error_info": info,
            "context_tokens": plan.estimated_tokens(),
            **self._background_summary(),
        }))

    async def _publish(self, ev: Event) -> None:
        if self._replaying or self.bus is None:
            return
        await self.bus.publish(ev)

    def _tick(self) -> None:
        if self._replaying:
            return
        self.state.version += 1
        self.state.seq += 1
        if self.checkpointer is not None:
            self.checkpointer.maybe_snapshot(self.state)

    # -- recovery -----------------------------------------------------------
    @classmethod
    async def restore(cls, bus, checkpointer: Checkpointer, *, session_id: str,
                      pending_approvals: Sequence[str] = (), **kwargs) -> "Agent":
        """Rebuild an agent from the latest checkpoint + its WAL tail (P1).

        ``pending_approvals`` lists ``call_id`` values whose approval is still
        open in the (restored) :class:`ApprovalGate`.  The half-round closer must
        keep those calls pending instead of declaring the round interrupted,
        otherwise a server restart silently drops a human-in-the-loop tool call.
        """
        kwargs.pop("auto_subscribe", None)
        kwargs.pop("replay", None)
        agent = cls(bus, session_id=session_id, checkpointer=checkpointer,
                    auto_subscribe=False, **kwargs)
        checkpoint = checkpointer.latest(session_id)
        events = await bus.replay(
            session_id=session_id, after_seq=checkpoint.seq if checkpoint else 0
        )
        artifacts = getattr(bus, "artifacts", None)
        if artifacts is None:
            artifacts = NullArtifactStore()
        events = await hydrate_events(events, artifacts)
        assert_supported_compaction_history(events, session_id=session_id)
        if checkpoint is not None:
            state = AgentState.from_dict(checkpoint.state)
            state.last_event_seq = max(state.last_event_seq, checkpoint.seq)
        else:
            trace_id = events[0].trace_id if events else uuid7()
            state = AgentState(session_id=session_id, trace_id=trace_id)
        agent.state = await cls.replay_state(
            state, events,
            ctx_builder=agent.ctx_builder,
            schemas=agent._schemas_provider,
            tools_schema=tuple(agent._static_schemas),
            context_policy=agent.context_policy,
        )
        # Unclosed context-prepare transactions do not survive a restart; their
        # terminals (if any) were already reduced from the WAL.
        agent.state.pending_compaction = None
        agent.state.pending_reduction = None
        await agent._close_half_round(pending_approvals=pending_approvals)
        agent.subscribe()
        return agent

    @classmethod
    async def replay_state(
        cls,
        state: AgentState,
        events: Sequence[Event],
        *,
        ctx_builder: Optional[ContextBuilder] = None,
        schemas=None,
        tools_schema: Sequence = (),
        context_policy: Optional[ContextPolicy] = None,
    ) -> AgentState:
        """Apply committed events to ``state`` without publishing or snapshotting.

        Commit validation needs the *same* builder/tool surface the live session
        used (P9 / K10): pass ``ctx_builder`` / ``schemas`` / ``tools_schema``
        when replaying a compacting session.  Only current WAL facts are
        replayable; an unsupported compaction event is rejected by the session
        support check, not reduced here.
        """
        replay = cls(
            None,
            session_id=state.session_id,
            auto_subscribe=False,
            replay=True,
            ctx_builder=ctx_builder,
            schemas=schemas,
            tools_schema=tools_schema,
            context_policy=context_policy,
        )
        replay.state = state
        for ev in events:
            if ev.session_id != state.session_id:
                continue
            await replay._reduce_replay(ev)
        return replay.state

    async def _reduce_replay(self, ev: Event) -> None:
        etype = ev.type
        if etype == "user.message":
            await self.on_user(ev)
        elif etype == "context.instructions.injected":
            await self.on_instructions_injected(ev)
        elif etype == "user.interrupt":
            await self.on_interrupt(ev)
        elif etype == "llm.completed":
            await self.on_llm(ev)
        elif etype == "llm.failed":
            await self.on_llm_failed(ev)
        elif etype in ("tool.call.completed", "tool.call.failed"):
            await self.on_tool_done(ev)
        elif etype in ("subagent.completed", "subagent.failed"):
            await self.on_subagent_done(ev)
        elif etype in ("subagent.started", "subagent.progress"):
            self.state.observe(ev)
        elif etype == "subagent.spawn.requested":
            self.state.observe(ev)
            if ev.payload.get("background"):
                # Manager-owned child: ``call_id`` is a task_id, never a model
                # call.  The start call was already paired by
                # ``background.started``; task terminals are reduced from
                # ``background.*`` facts (T3 / force-background design §3.11).
                return
            call_id = ev.payload.get("call_id")
            if call_id:
                # Trust the WAL fact, not the *current* host configuration: a
                # session recorded with subagents enabled must replay the same
                # routing even when the feature is now disabled (design §6.6).
                self.state.pending.add(call_id)
                self.state.pending_subagents.add(call_id)
        # -- background: WAL-derived routing, never config-derived (§7.14) --
        elif etype in (
            "background.start.requested",
            "background.stop.requested",
            "background.list.requested",
        ):
            self.state.observe(ev)
            call_id = ev.payload.get("call_id")
            if call_id:
                self.state.pending.add(call_id)
                self.state.pending_background.add(call_id)
        elif etype == "background.adopt.requested":
            self.state.observe(ev)
            call_id = ev.payload.get("call_id")
            if call_id:
                self.state.pending.add(call_id)
                self.state.promote_pending.add(call_id)
        elif etype == "background.adopt.failed":
            await self.on_background_adopt_failed(ev)
        elif etype == "background.started":
            await self.on_background_started(ev)
        elif etype == "background.start.failed":
            await self.on_background_start_failed(ev)
        elif etype in (
            "background.stop.completed", "background.stop.failed",
        ):
            await self.on_background_stop_done(ev)
        elif etype == "background.list.completed":
            await self.on_background_list_done(ev)
        elif etype in (
            "background.completed", "background.failed",
            "background.stopped", "background.lost",
        ):
            await self.on_background_terminal(ev)
        elif etype == "background.cancel.requested":
            self.state.observe(ev)
        elif etype == "approval.granted":
            await self.on_approval(ev)
        elif etype == "agent.resumed":
            await self.on_resumed(ev)
        elif etype == "context.compaction.requested":
            # The snapshot itself never flushes; the caller records whether its
            # plan already included ``step_inbox`` (pressure flushes in
            # ``_intent``, overflow recovery deliberately does not).  A v2
            # snapshot always carries an explicit bool; missing means no flush.
            if ev.payload.get("inbox_flushed") is True:
                self._flush_inbox()
            self.state.observe(ev)
        elif etype == "context.compaction.applied":
            # Do not flush before validation: a view-stable transaction was
            # computed while buffered input was still in step_inbox.  The
            # subsequent llm.request replay performs the live flush.
            await self.on_compaction_applied(ev)
        elif etype == "context.compaction.failed":
            await self.on_compaction_failed(ev)
        elif etype == "context.compaction.removed":
            await self.on_compaction_removed(ev)
        elif etype == "context.reduction.requested":
            # Reconstruct the live lock so applied/failed are validated with
            # exactly the same values as in the live reducer (K10).
            self._replay_reduction_lock(ev)
        elif etype == "context.reduction.applied":
            await self.on_reduction_applied(ev)
        elif etype == "context.reduction.failed":
            await self.on_reduction_failed(ev)
        elif etype == "agent.completed":
            self._flush_inbox()
            self.state.observe(ev)
            self.state.round = max(
                self.state.round,
                int((ev.payload or {}).get("round") or 0),
            )
            if self.state.phase != phases.IDLE and phases.can_transition(
                self.state.phase, phases.IDLE
            ):
                self.state.set_phase(phases.IDLE)
        elif etype == "system.budget.exceeded":
            self.state.observe(ev)
            if self.state.phase == phases.IDLE:
                # Mirror live auto-continue: the request entered thinking before
                # the budget check paused it (IDLE→PAUSED is not legal).
                self.state.set_phase(phases.THINKING)
            if self.state.phase == phases.THINKING:
                self.state.set_phase(phases.PAUSED)
            self.state.round = max(
                self.state.round,
                int((ev.payload or {}).get("round") or self.state.round),
            )
        elif etype == "llm.request":
            # Recovery requests publish without flushing (§7.6); the payload
            # records which rule the live reducer used.
            if ev.payload.get("inbox_flushed", True):
                self._flush_inbox()
            self.state.observe(ev)
            self.state.inflight_request_id = ev.id
            self.state.last_context_digest = ev.payload.get("context_digest", "")
            self.state.round = max(
                self.state.round, int(ev.payload.get("round") or 0)
            )
            if self.state.phase == phases.IDLE:
                # A recorded request proves the live session was thinking, even
                # when today's ``auto_continue`` differs (WAL-derived replay).
                self.state.set_phase(phases.THINKING)

    async def _close_half_round(self, *, pending_approvals: Sequence[str] = ()) -> None:
        """Close a round interrupted by a process restart (no model call).

        Approval-gated calls are special: their ``tool.call.requested`` fact is
        still valid and the human decision will arrive after the restart, so the
        round must stay alive.  Non-approval siblings (which were genuinely
        interrupted) are paired and voided as usual.
        """
        if self.state.phase == phases.PAUSED:
            return
        if self.state.phase == phases.IDLE:
            # No provider stream survives a restart, so a flag left by an
            # interrupted LLM request can never be cleared by a late
            # completion.  Keeping it would reject every later /compact as
            # "busy" (the same leak as cancelling a compaction).
            if self.state.interrupt_pending:
                self.state.interrupt_pending = False
                self._tick()
            return
        if self.state.phase not in (
            phases.THINKING,
            phases.ACTING,
            phases.AWAITING_TOOLS,
            phases.AWAITING_APPROVAL,
        ):
            return
        # Buffered inputs are flushed only *after* the interrupted tool results
        # are paired: provider message order must stay
        # ``assistant(tool_calls) -> tool(...) -> user(...)`` (D7 / §10.3).
        # A recovered process has no live orchestrator; tell any still-running
        # one to close the child before pairing the round as interrupted.
        if self.state.pending_subagents:
            await self._publish(Event.create(
                "subagent.cancel.requested",
                {"call_ids": sorted(self.state.pending_subagents)},
                session_id=self.session_id,
                trace_id=self.state.trace_id,
            ))
        approvals = set(pending_approvals) & self.state.pending
        # A start handshake that is not waiting for approval cannot survive a
        # restart: tell the manager to close it (it ignores stop/list ids).
        cancel_starts = self.state.pending_background - approvals
        if cancel_starts:
            await self._publish(Event.create(
                "background.cancel.requested",
                {
                    "call_ids": sorted(cancel_starts),
                    "reason": "process restart",
                    "requested_by": "agent",
                },
                session_id=self.session_id,
                trace_id=self.state.trace_id,
            ))
        if approvals:
            for call_id in sorted(self.state.pending - approvals):
                self.state.messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": INTERRUPT_TAG,
                    "interrupted": True,
                })
                self.state.cancelled.add(call_id)
            self._flush_inbox()  # after pairing: assistant -> tool -> user
            self.state.pending = set(approvals)
            # Approvals are tool calls, never subagent calls.
            self.state.pending_subagents &= approvals
            self.state.pending_background &= approvals
            self.state.promote_pending.clear()
            self.state.pending_compaction = None
            self.state.pending_reduction = None
            self.state.interrupt_pending = False
            self._tick()
            return  # keep the approval round open for a post-restart decision
        round_number = self.state.round
        if self.state.pending:
            for call_id in sorted(self.state.pending):
                self.state.messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": INTERRUPT_TAG,
                    "interrupted": True,
                })
        self._flush_inbox()  # after pairing: assistant -> tool -> user
        self.state.cancelled |= self.state.pending
        self.state.pending.clear()
        self.state.pending_subagents.clear()
        self.state.pending_background.clear()
        self.state.promote_pending.clear()
        self.state.pending_compaction = None
        self.state.pending_reduction = None
        self.state.interrupt_pending = False
        if phases.can_transition(self.state.phase, phases.IDLE):
            self.state.set_phase(phases.IDLE)
        self._tick()
        await self._publish(
            Event.create(
                "agent.completed",
                {
                    "round": round_number,
                    "finish": "interrupted",
                    "recovered": True,
                    "reason": "process restart",
                    **self._background_summary(),
                },
                session_id=self.session_id,
                trace_id=self.state.trace_id,
            )
        )

