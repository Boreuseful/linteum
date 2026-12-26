"""ToolRuntime: the single subscriber to ``tool.call.requested`` (§22).

The runtime is the *only* component allowed to publish ``tool.call.*`` events
(§6 namespace table).  It sits between the pure agent (which only asks for a
tool by name) and the sandbox (which knows how to run it) and owns everything
that is stateful and impure about executing a tool:

* **accept / reject** — allowlist lookup, distinguishing ``UnknownTool`` from
  ``ToolUnavailable`` (§21);
* **acknowledgement** — ``tool.call.started`` so the UI stops waiting;
* **approval** — delegate ``requires_approval`` calls to
  :class:`~linteum_agent.runtime.tools.approval.ApprovalGate` without executing them;
* **concurrency + timeout** — per-tool semaphore (§21) and
  ``asyncio.timeout(spec.timeout)`` (Checklist #6);
* **idempotency** — consult / record the :class:`~linteum_agent.runtime.tools.results.ResultStore`
  by the triggering ``tool.call.requested`` event identity before running a
  side effect (Checklist #8);
* **externalisation** — tool output over ``inline_limit`` becomes an ``art:``
  reference so ``messages`` never blows the ``INLINE_LIMIT`` (§22 / I15);
* **error-as-data** — every failure (P4) becomes ``tool.call.completed`` /
  ``tool.call.failed``; only ``asyncio.CancelledError`` is re-raised (I19).

Nothing here touches :class:`~linteum_agent.runtime.state.AgentState`: the runtime reacts to
events and publishes events, and the agent reduces them independently (P1/P3).
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
from collections import OrderedDict
from collections.abc import Collection, Iterable
from typing import Any, Callable, Optional

from ...bus.artifact import NullArtifactStore
from ...bus.event import INLINE_LIMIT
from ...bus.errors import ErrorCode
from ..errors import ErrorSource, error_info
from ...bus.scheduler.cancel import Cancelled, CancelToken
from ...bus.scheduler.pool import WorkerPool
from .results import ToolContent
from .errors import (
    E_BACKGROUND_SPEC_CHANGED,
    E_CANCELLED,
    E_DENIED,
    E_PLUGIN_UNLOADING,
    E_TIMEOUT,
    E_TOOL_ERROR,
    E_UNKNOWN_TOOL,
    ToolError,
    ToolUnavailable,
    UnknownTool,
    ValidationError,
)
from .results import tool_result_key

#: Tool output larger than this is externalised to an artifact (§22, default 8 KB).
DEFAULT_INLINE_LIMIT = 8 * 1024
#: Default cap on image blocks in one structured tool result.
DEFAULT_MAX_IMAGES_PER_TOOL_RESULT = 8
#: Dedicated pool size used only when the bus exposes no pool of its own.
DEFAULT_POOL_SIZE = 16

#: Stable ``location`` strings embedded in ``error_info`` (tool failures).
LOCATION_ON_CALL = "linteum_agent.runtime.tools.runtime.ToolRuntime.on_call"
LOCATION_EXECUTE = "linteum_agent.runtime.tools.runtime.ToolRuntime._execute"
LOCATION_DENY = "linteum_agent.runtime.tools.runtime.ToolRuntime.deny"
LOCATION_ADOPT = "linteum_agent.runtime.tools.runtime.ToolRuntime.on_adopt"

#: Turn steering error codes (kept local so ``runtime.tools`` never imports
#: ``runtime.background``; AGENTS.md dependency direction).
E_BACKGROUND_APPROVAL = ErrorCode.E_BACKGROUND_APPROVAL.value
E_BACKGROUND_NOT_RUNNING = ErrorCode.E_BACKGROUND_NOT_RUNNING.value

#: How many finished call ids are remembered for late adoption requests.
FINISHED_CALL_RETAIN = 256


class ToolRuntime:
    """Executes tool calls and turns their outcomes into events (§22)."""

    def __init__(
        self,
        bus,
        registry,
        sandbox,
        results,
        approvals,
        *,
        pool=None,
        artifacts=None,
        inline_limit: int = DEFAULT_INLINE_LIMIT,
        auto_subscribe: bool = True,
        registry_for: Optional[Callable[[str], object]] = None,
        approval_policy: str = "ask",
        approval_policy_for: Optional[Callable[[str], Optional[str]]] = None,
        auto_approve: Collection[str] = (),
        max_background_timeout: float = 86400.0,
        after_tool_success: Optional[Callable[..., Any]] = None,
        max_images_per_tool_result: int = DEFAULT_MAX_IMAGES_PER_TOOL_RESULT,
    ) -> None:
        if approval_policy not in ("ask", "allow", "deny"):
            raise ValueError(
                f"approval_policy must be 'ask', 'allow' or 'deny', got {approval_policy!r}"
            )
        self.bus = bus
        self.reg = registry
        self.sandbox = sandbox
        self.results = results
        self.approvals = approvals
        #: Host policy for ``spec.requires_approval`` tools (§24):
        #: ``ask`` defers to the gate, ``allow`` executes immediately and
        #: ``deny`` pairs the call as ``tool.call.failed{E_DENIED}``.
        self.approval_policy = approval_policy
        #: Optional per-session policy selector.  A child subagent session can
        #: use ``allow``/``deny``/``inherit`` without mutating the global policy
        #: that other sessions depend on (subagent design §7.3 / S11).
        self.approval_policy_for = approval_policy_for
        #: Tools that bypass the gate when the policy is ``ask``.  ``deny``
        #: still pairs them as ``E_DENIED``.
        self.auto_approve: frozenset[str] = frozenset(auto_approve)
        #: Optional per-session registry selector (§ multi-tenant workspaces).
        #: ``None`` keeps the single-registry behaviour; a callable maps
        #: ``session_id`` -> :class:`ToolRegistry` (sync, or an awaitable of one
        #: so a host can lazily ``await register_many``).
        self.registry_for = registry_for
        # NB: don't use ``or`` here — stores may define ``__len__`` (falsy when empty).
        chosen = artifacts if artifacts is not None else getattr(bus, "artifacts", None)
        self.artifacts = chosen if chosen is not None else NullArtifactStore()
        self.inline_limit = inline_limit
        #: Upper bound for ``background: true`` timeouts (``0`` = no clamp).
        self.max_background_timeout = float(max_background_timeout or 0.0)
        #: Optional host hook invoked after a successful real execution and
        #: before the success terminal is published (context injection).
        self.after_tool_success = after_tool_success
        self.max_images_per_tool_result = int(max_images_per_tool_result)
        # Sharing the bus pool keeps ``bus.wait_until_idle()`` covering tool
        # work.  Tool jobs are submitted on the pool's execution lane so a
        # blocked tool cannot consume the session's dispatch slots (AR-16).
        self.pool = pool if pool is not None else getattr(bus, "pool", None) or WorkerPool(DEFAULT_POOL_SIZE)
        self.approvals.runtime = self

        self.tokens: dict[str, CancelToken] = {}
        self.inflight: dict[str, asyncio.Task] = {}
        self._sessions: dict[str, str] = {}
        #: ``call_id -> tool name`` for the drain bookkeeping (§8.10).
        self._names: dict[str, str] = {}
        #: ``call_id`` values issued by the background manager (``background``
        #: payload flag).  Used by cancel scopes and terminal echo (§9.1/§9.2).
        #: Turn steering adds adopted foreground ids here at runtime.
        self._background: set[str] = set()
        #: Calls adopted by turn steering (for ``adopted:true`` in deltas and
        #: terminals).  Subset of ``_background`` once marked.
        self._adopted: set[str] = set()
        #: ``call_id -> adoption_id`` for requests that arrived before the
        #: original ``tool.call.requested`` reached this runtime.
        self._pending_adopts: dict[str, str] = {}
        #: Recently finished call ids, so a late adoption can be rejected
        #: deterministically instead of hanging the manager.
        self._finished_calls: OrderedDict[str, None] = OrderedDict()

        if auto_subscribe:
            self.subscribe()

    # -- subscription -------------------------------------------------------
    def subscribe(self) -> None:
        self.bus.on("tool.call.requested", self.on_call)
        self.bus.on("tool.call.adopt.requested", self.on_adopt)
        self.bus.on("tool.cancel.requested", self.on_cancel)
        self.bus.on("approval.granted", self.on_approval)
        self.bus.on("approval.denied", self.on_denial)

    # -- entry point (§22 ①–④) ---------------------------------------------
    async def on_call(self, ev) -> None:
        name = ev.payload.get("name")
        call_id = ev.payload.get("call_id")
        if not name or not call_id:
            return  # malformed intent — nothing to pair (I3 only binds well-formed calls)

        #: Background calls were approved by ``BackgroundTaskManager`` during the
        #: ``start`` handshake.  ``approved`` alone is never trusted: only
        #: ``background and approved`` skips the gate (§9.1).
        background = bool(ev.payload.get("background"))
        approved = bool(ev.payload.get("approved"))

        try:
            registry = await self._registry_for_session(ev.session_id)
        except Exception as exc:  # noqa: BLE001 - a bad factory must not hang the call
            await self._fail(ev, call_id, f"registry unavailable: {exc}", E_TOOL_ERROR, exc=exc)
            return

        try:
            spec = registry.spec(name)
        except UnknownTool as exc:
            await self._fail(ev, call_id, f"UnknownTool: {name}", E_UNKNOWN_TOOL, exc=exc)
            return
        except ToolUnavailable as exc:
            await self._fail(ev, call_id, f"tool unavailable: {name}", E_PLUGIN_UNLOADING, exc=exc)
            return

        # ② immediate acknowledgement so the UI knows the call was accepted
        await self.bus.publish(ev.child("tool.call.started", {
            "call_id": call_id, "name": name, "side_effect": spec.side_effect,
            "background": background,
        }))

        # ②b spec pinning: a background task must run the implementation that was
        # approved at ``start`` time.  A mode/plugin change fails the task cleanly
        # instead of silently executing new code (§9.1 / R6).
        expected_digest = ev.payload.get("spec_digest")
        if background and expected_digest:
            if spec.stable_digest() != expected_digest:
                await self._fail(
                    ev, call_id,
                    f"tool spec changed since start: {name}",
                    E_BACKGROUND_SPEC_CHANGED,
                    retryable=False,
                )
                return

        # ③ approval-gated: suspend, do not execute.  A background call has
        # already passed the manager's approval handshake.
        policy = await self._effective_approval_policy(ev.session_id)
        gate = spec.requires_approval and policy != "allow"
        if gate and not (background and approved):
            adoption_id = await self._resolve_pending_adopt(ev, call_id)
            if adoption_id:
                await self._reject_adopt(
                    ev, call_id, adoption_id, E_BACKGROUND_APPROVAL,
                    "approval required",
                )
            if policy == "deny":
                await self._fail(ev, call_id,
                                 f"approval required but policy is 'deny': {name}",
                                 E_DENIED)
                return
            if name not in self.auto_approve:
                await self.approvals.request(ev, spec)
                return

        # ④ fire-and-forget on the worker pool (non-blocking)
        await self._spawn(ev, spec, registry)

    # -- turn steering: adoption handshake (design v0.1 §8) -----------------
    async def on_adopt(self, ev) -> None:
        """Answer the manager's ``tool.call.adopt.requested`` (S7).

        This runtime is the authority on whether an in-flight foreground call
        can be re-owned as a background task.  It answers exactly once per
        request: ``tool.call.adopted`` or ``tool.call.adopt.rejected``.
        """
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        call_id = payload.get("call_id")
        adoption_id = payload.get("adoption_id")
        if (not isinstance(call_id, str) or not call_id
                or not isinstance(adoption_id, str) or not adoption_id):
            return

        # Approval-pending calls are not adoptable in v0.1 (§12.2): the gate
        # was already opened for a foreground decision, and cancelling it later
        # would leave the adopted task without a terminal.
        if call_id in self.approvals.pending:
            await self._reject_adopt(
                ev, call_id, adoption_id, E_BACKGROUND_APPROVAL,
                "call is waiting for approval",
            )
            return

        # Already executing (or already registered on the execution lane).
        if call_id in self.inflight or call_id in self.tokens:
            self._background.add(call_id)
            self._adopted.add(call_id)
            await self._ack_adopt(ev, call_id, adoption_id)
            return

        # The original ``tool.call.requested`` has not reached this runtime yet.
        # Buffer the adoption; ``on_call``/``_spawn`` will decide once it does.
        if call_id in self._pending_adopts:
            return
        if call_id in self._finished_calls:
            await self._reject_adopt(
                ev, call_id, adoption_id, E_BACKGROUND_NOT_RUNNING,
                "call already finished",
            )
            return
        self._pending_adopts[call_id] = adoption_id

    async def _ack_adopt(self, ev, call_id: str, adoption_id: str) -> None:
        await self.bus.publish(ev.child("tool.call.adopted", {
            "call_id": call_id,
            "adoption_id": adoption_id,
        }))

    async def _reject_adopt(
        self, ev, call_id: str, adoption_id: str, code: str, message: str,
    ) -> None:
        info = error_info(
            code,
            source=ErrorSource.TOOL.value,
            location=LOCATION_ADOPT,
            message=message,
            enters_history=False,
        )
        await self.bus.publish(ev.child("tool.call.adopt.rejected", {
            "call_id": call_id,
            "adoption_id": adoption_id,
            "code": code,
            "error": message,
            "error_info": info.to_dict(),
        }))

    async def _resolve_pending_adopt(self, ev, call_id: str) -> Optional[str]:
        """Pop a buffered adoption for ``call_id``, if any."""
        return self._pending_adopts.pop(call_id, None)

    def _remember_finished(self, call_id: str) -> None:
        self._finished_calls[call_id] = None
        while len(self._finished_calls) > FINISHED_CALL_RETAIN:
            self._finished_calls.popitem(last=False)

    async def resume_approved(self, ev) -> None:
        """Re-enter execution after a human granted the request (§24)."""
        name = ev.payload.get("name")
        try:
            registry = await self._registry_for_session(ev.session_id)
        except Exception as exc:  # noqa: BLE001 - pair the call even on a bad factory
            await self._fail(ev, ev.payload.get("call_id"), f"registry unavailable: {exc}",
                             E_TOOL_ERROR, exc=exc)
            return
        try:
            spec = registry.spec(name)
        except (UnknownTool, ToolUnavailable) as exc:
            await self._fail(ev, ev.payload.get("call_id"), f"tool unavailable: {name}",
                             E_PLUGIN_UNLOADING, exc=exc)
            return
        await self._spawn(ev, spec, registry)

    async def deny(self, ev, reason: str = "approval denied") -> None:
        """Resolve a rejected request as ``tool.call.failed{E_DENIED}`` (§24)."""
        info = error_info(E_DENIED, source=ErrorSource.TOOL.value, location=LOCATION_DENY,
                          message=reason, enters_history=True)
        await self._finish(ev, ev.payload.get("call_id"),
                           {"ok": False, "code": E_DENIED, "error": reason, "error_info": info.to_dict()})

    async def _spawn(self, ev, spec, registry=None) -> None:
        call_id = ev.payload["call_id"]
        token = CancelToken()
        self.tokens[call_id] = token
        self._sessions[call_id] = ev.session_id
        self._names[call_id] = spec.name
        if ev.payload.get("background"):
            self._background.add(call_id)
        # Turn steering: an adoption that raced ahead of the original request
        # is resolved here, once the call is genuinely being spawned.
        adoption_id = await self._resolve_pending_adopt(ev, call_id)
        if adoption_id:
            self._background.add(call_id)
            self._adopted.add(call_id)
        # Tool work runs on the execution lane: a long/blocked tool must never
        # consume the session's dispatch slots (async ReAct AR-16).
        task = self.pool.spawn(
            self._execute(ev, spec, token, registry),
            session_id=ev.session_id,
            lane="execution",
        )
        self.inflight[call_id] = task
        if adoption_id:
            await self._ack_adopt(ev, call_id, adoption_id)

        def _done(_task, cid=call_id):
            self.inflight.pop(cid, None)
            self._names.pop(cid, None)

        task.add_done_callback(_done)

    async def _effective_approval_policy(self, session_id: str) -> str:
        """Resolve ``ask``/``allow``/``deny`` for one session.

        The host provider may return ``None`` (no override), an unknown string,
        or an awaitable; all of those fall back to the constructor-wide policy,
        so single-session wiring behaves exactly as before.
        """
        provider = self.approval_policy_for
        if provider is None:
            return self.approval_policy
        try:
            chosen = provider(session_id)
            if inspect.isawaitable(chosen):
                chosen = await chosen
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a broken policy hook must pair the call
            return self.approval_policy
        if chosen in ("ask", "allow", "deny"):
            return chosen
        return self.approval_policy

    async def _registry_for_session(self, session_id: str):
        """Select the registry for ``session_id`` (``self.reg`` when unhooked).

        ``registry_for`` may return a registry directly or an awaitable of one
        (a host that lazily ``await register_many``); anything else falls back to
        the default registry so single-registry wiring is unchanged.
        """
        provider = self.registry_for
        if provider is None:
            return self.reg
        chosen = provider(session_id)
        if inspect.isawaitable(chosen):
            chosen = await chosen
        return chosen if chosen is not None else self.reg

    # -- execution (§22) ----------------------------------------------------
    async def _execute(self, ev, spec, token: CancelToken, registry=None) -> None:
        call_id = ev.payload["call_id"]
        reg = self.reg if registry is None else registry
        # ``initial_background`` selects the timeout/semaphore at spawn time.
        # Turn steering may adopt the call later; deltas and the terminal read
        # the mutable ``_background`` set instead (§8.2).
        initial_background = bool(ev.payload.get("background"))
        timeout = spec.timeout
        if initial_background:
            # Only the manager may widen a background call; foreground args can
            # never raise their own timeout (§9.3).
            override = ev.payload.get("timeout_s")
            if override is not None:
                try:
                    timeout = float(override)
                except (TypeError, ValueError):
                    timeout = spec.timeout
            if self.max_background_timeout > 0:
                timeout = min(timeout, self.max_background_timeout)
        try:
            result_key = tool_result_key(ev.session_id, ev.id)
            cached = await self.results.get(result_key)       # idempotency: check first
            if cached is not None:
                await self._finish(ev, call_id, dict(cached), dedup=True)
                return

            args = spec.validate(ev.payload.get("args") or {})  # schema check

            async def progress(payload: dict) -> None:
                delta = {
                    "call_id": call_id,
                    "background": call_id in self._background,
                    **payload,
                }
                if call_id in self._adopted:
                    delta["adopted"] = True
                await self.bus.publish(ev.child("tool.output.delta", delta))

            async with reg.semaphore(spec.name, background=initial_background):
                async with asyncio.timeout(timeout):          # hard timeout
                    out = await self.sandbox.run(spec, args, token, progress, call_id=call_id)
            if isinstance(out, ToolContent):
                result = await self._tool_content_result(out)
            else:
                result = {"ok": True, "output": self._normalise(out)}
            if self.after_tool_success is not None and spec.name != "read_image":
                # The hook only refreshes workspace-instruction files; a
                # read_image call is not a workspace text touch.
                await self._notify_tool_success(ev, call_id, spec, args)
        except asyncio.CancelledError:                        # I19 — never swallow
            try:
                await self._finish(ev, call_id, self._error(
                    E_CANCELLED, "cancelled", location=LOCATION_EXECUTE, enters_history=False))
            except Exception:  # noqa: BLE001 - best effort while being cancelled
                pass
            raise
        except Cancelled as exc:                              # cooperative token cancel
            result = self._error(E_CANCELLED, "cancelled", exc=exc,
                                 location=LOCATION_EXECUTE, enters_history=False)
        except TimeoutError as exc:
            result = self._error(E_TIMEOUT, f"timeout after {timeout}s", exc=exc,
                                 location=LOCATION_EXECUTE, retryable=True)
        except ValidationError as exc:
            result = {"ok": False, **exc.as_payload(location=LOCATION_EXECUTE)}
        except ToolError as exc:
            result = {"ok": False, **exc.as_payload(location=LOCATION_EXECUTE)}
        except Exception as exc:  # noqa: BLE001 - errors are data (P4)
            result = self._error(E_TOOL_ERROR, f"{type(exc).__name__}: {exc}", exc=exc,
                                 location=LOCATION_EXECUTE, retryable=True)
        await self._finish(ev, call_id, result)

    async def _tool_content_result(self, content: ToolContent) -> dict:
        """Validate a structured tool result and construct its event fragment."""
        # Lazy imports keep ``runtime.tools`` importable while ``runtime.images``
        # itself imports the tool error classes.
        from ..images.errors import (
            ImageTooLargeError,
            ToolResultInvalidError,
            ToolResultTooLargeError,
        )
        from ..images.model import (
            ImageAttachmentRef,
            validate_image_block,
            validate_text_part,
        )
        parts = content.parts
        if not isinstance(parts, (list, tuple)) or not parts:
            raise ToolResultInvalidError("ToolContent.parts must be a non-empty list")
        contents: list = []
        image_count = 0
        for part in parts:
            if not isinstance(part, dict):
                raise ToolResultInvalidError("tool content part must be an object")
            kind = part.get("type")
            if kind == "text":
                problem = validate_text_part(part)
            elif kind == "image":
                problem = validate_image_block(
                    part, require_metadata=True, strict_ref=True,
                )
            else:
                problem = "content part type must be 'text' or 'image'"
            if problem is not None:
                raise ToolResultInvalidError(problem)
            if kind == "image":
                image_count += 1
                if image_count > self.max_images_per_tool_result:
                    raise ImageTooLargeError(
                        "tool result exceeds max_images_per_tool_result "
                        f"({self.max_images_per_tool_result})"
                    )
                try:
                    ref = ImageAttachmentRef.parse(part["ref"], strict=True)
                except ValueError as exc:
                    raise ToolResultInvalidError(str(exc)) from exc
                try:
                    exists = await self.artifacts.exists(ref.hash)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - unreadable store = invalid ref
                    exists = False
                if not exists:
                    raise ToolResultInvalidError(
                        f"image reference does not exist: {part['ref']}"
                    )
            contents.append(copy.deepcopy(part))
        try:
            serialized = json.dumps(contents, ensure_ascii=False)
            encoded = serialized.encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ToolResultInvalidError(
                f"tool content is not JSON-serialisable: {exc}"
            ) from exc
        if len(encoded) > INLINE_LIMIT:
            raise ToolResultTooLargeError(
                f"structured tool content is {len(encoded)} bytes; "
                f"limit is {INLINE_LIMIT}"
            )
        # Round-trip through JSON so tuples / non-plain values become pure JSON.
        normalised = json.loads(serialized)
        texts = [
            part["text"] for part in normalised
            if part.get("type") == "text" and part.get("text")
        ]
        if texts:
            output = "".join(texts)
        else:
            refs = [
                part.get("ref", "") for part in normalised
                if part.get("type") == "image"
            ]
            output = " ".join(f"[image: {ref}]" for ref in refs)
        return {"ok": True, "output": output, "content": normalised}

    async def _notify_tool_success(self, ev, call_id, spec, args) -> None:
        """Run the optional host success hook without breaking tool pairing."""
        hook = self.after_tool_success
        if hook is None:
            return
        try:
            await hook(
                session_id=ev.session_id,
                call_id=call_id,
                tool_name=spec.name,
                args=copy.deepcopy(args),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - hook must not break tools
            emit = getattr(self.bus, "emit_log", None)
            if emit is not None:
                try:
                    emit({
                        "kind": "tool_hook",
                        "level": "warning",
                        "msg": f"after_tool_success hook failed: {exc}",
                        "session_id": ev.session_id,
                        "call_id": call_id,
                        "tool_name": spec.name,
                    })
                except Exception:  # noqa: BLE001 - observability only
                    pass

    async def _finish(self, ev, call_id, result: dict, dedup: bool = False) -> None:
        """Externalise oversized output, record the result, publish the outcome."""
        # Read the mutable markers before clearing them: turn steering may have
        # adopted this call after spawn (§8.2 / S4).
        adopted = call_id in self._adopted
        background = (
            bool(ev.payload.get("background"))
            or call_id in self._background
        )
        start_call_id = ev.payload.get("start_call_id")
        if adopted and not start_call_id:
            start_call_id = call_id
        self.tokens.pop(call_id, None)
        self._sessions.pop(call_id, None)
        self._names.pop(call_id, None)
        self._background.discard(call_id)
        self._adopted.discard(call_id)
        self._remember_finished(call_id)

        ok = bool(result.get("ok"))
        if ok:
            output = result.get("output")
            text = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False, default=str)
            if len(text.encode("utf-8")) > self.inline_limit and getattr(self.artifacts, "available", False):
                art = await self.artifacts.put(text.encode("utf-8"), mime="text/plain", session_id=ev.session_id)
                result = {
                    **result,
                    "output": f"[tool output externalized: {art.ref}]",
                    "output_ref": art.ref,
                    "output_tokens": self._estimate_tokens(text),
                }
            await self.results.put(
                tool_result_key(ev.session_id, ev.id), result
            )                                                 # idempotency: record after

        etype = "tool.call.completed" if ok else "tool.call.failed"
        payload = {
            "call_id": call_id, "name": ev.payload.get("name"),
            "dedup": dedup, **result,
        }
        if background:
            payload["background"] = True
        if adopted:
            payload["adopted"] = True
        if start_call_id:
            payload["start_call_id"] = start_call_id
        await self.bus.publish(ev.child(etype, payload))

    async def _fail(self, ev, call_id, message: str, code: str, *,
                    exc=None, retryable: Optional[bool] = None) -> None:
        # A buffered adoption must not outlive a call that failed before spawn.
        adoption_id = self._pending_adopts.pop(call_id, None)
        if adoption_id:
            await self._reject_adopt(
                ev, call_id, adoption_id, E_BACKGROUND_NOT_RUNNING, message,
            )
        if retryable is None:
            retryable = code == E_PLUGIN_UNLOADING
        info = error_info(code, source=ErrorSource.TOOL.value, location=LOCATION_ON_CALL,
                          message=message, exc=exc, retryable=retryable)
        await self._finish(ev, call_id,
                           {"ok": False, "code": code, "error": message, "error_info": info.to_dict()})

    # -- cancellation (§16.3) ----------------------------------------------
    async def on_cancel(self, ev) -> None:
        # Invalidate approval first (synchronously): a decision racing with the
        # interrupt must never reach ``resume_approved`` and execute the tool.
        call_id = ev.payload.get("call_id")
        if call_id:
            self.approvals.cancel(call_id=call_id)
            await self._cancel_call(call_id)
            return
        session_id = ev.payload.get("session_id") or ev.session_id
        # ``scope`` is a pure additive field (§9.2): omitting it keeps the
        # historical "cancel every foreground call" behaviour.
        scope = ev.payload.get("scope") or "foreground"
        if scope == "background":
            matches = [
                cid for cid, sid in self._sessions.items()
                if sid == session_id and cid in self._background
            ]
        elif scope == "all":
            self.approvals.cancel(session_id=session_id)
            matches = [cid for cid, sid in self._sessions.items() if sid == session_id]
        else:  # foreground (default, backward compatible)
            # A background start's approval also belongs to the foreground
            # scope, so session-level invalidation stays unchanged (§9.2).
            self.approvals.cancel(session_id=session_id)
            matches = [
                cid for cid, sid in self._sessions.items()
                if sid == session_id and cid not in self._background
            ]
        for cid in matches:
            await self._cancel_call(cid)

    async def _cancel_call(self, call_id: str) -> None:
        token = self.tokens.get(call_id)
        if token is not None:
            token.cancel()                                  # stop cooperative workers
        task = self.inflight.get(call_id)
        if task is not None and not task.done():
            task.cancel()                                   # interrupt awaits (I19 re-raises)
        await self.sandbox.kill(call_id)                    # real teardown (p.kill())

    # -- plugin unload (§8.10) ---------------------------------------------
    async def drain(self, names: Iterable[str], *, timeout: float) -> int:
        """Wait for in-flight calls of ``names``; return how many are still running.

        Observation only: nothing is cancelled and no event is published.  The
        plugin host uses this between ``mark_draining`` and ``unregister_many``
        so a call that already holds its spec may finish normally.
        """
        wanted = set(names)
        tasks = [
            task for call_id, task in self.inflight.items()
            if self._names.get(call_id) in wanted and not task.done()
        ]
        if not tasks:
            return 0
        _, pending = await asyncio.wait(tasks, timeout=max(0.0, timeout))
        return len(pending)

    # -- approval (§24) -----------------------------------------------------
    async def on_approval(self, ev) -> None:
        await self.approvals.on_granted(ev)

    async def on_denial(self, ev) -> None:
        await self.approvals.on_denied(ev)

    # -- helpers ------------------------------------------------------------
    def _error(self, code: str, message: str, *, exc=None, location: Optional[str] = None,
               retryable: bool = False, enters_history: bool = True) -> dict:
        """Build a ``tool.call.failed`` result with a structured ``error_info``.

        This is what makes a failure *unambiguous*: the payload keeps the shared
        ``code`` (e.g. ``E_TIMEOUT``) but ``error_info.source == "tool"`` says the
        tool layer produced it, and ``detail``/``exc_type``/``location`` say what
        and where.
        """
        info = error_info(code, source=ErrorSource.TOOL.value,
                          location=location or LOCATION_EXECUTE, message=message,
                          exc=exc, retryable=retryable, enters_history=enters_history)
        return {"ok": False, "code": code, "error": message, "error_info": info.to_dict()}

    @staticmethod
    def _normalise(output):
        """Coerce a tool result to something the bus can serialise (P2)."""
        if output is None or isinstance(output, (str, int, float, bool)):
            return output
        try:
            json.dumps(output)
            return output
        except (TypeError, ValueError):
            return str(output)

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        from ..llm.canonical import estimate_tokens  # lazy: avoid an import cycle
        return estimate_tokens(text)

