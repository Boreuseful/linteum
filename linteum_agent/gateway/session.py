"""SessionGateway: one pump + one projector per session (§4.2 / §6).

The gateway never publishes an event on behalf of a client without going
through a whitelisted command, and it never fans out a bus event directly from
the bus handler.  Instead:

``bus.on_any`` (synchronous)
    ``SessionPump.on_event`` only does ``queue.put_nowait`` — the bus handler
    never awaits network I/O (the 5 s watchdog must not misfire, §6.3/§7.7).

``SessionPump`` (one task per session)
    orders events by ``seq``, fills holes from the WAL, projects them and fans
    the resulting frames out to every subscriber.  A gap that the WAL cannot
    fill becomes an explicit ``gap`` frame instead of silent reordering.

Commands are serialised per session (``_command_lock``), user messages are
serialised with the queue release path (``_input_lock``), and repeated
``client_message_id`` values return the original receipt (§6.5).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Optional

from ..bus.event import Event
from ..config.schema import ConfigError
from ..runtime.state import phases
from .errors import (
    E_APPROVAL_GONE,
    E_BACKGROUND_DISABLED,
    E_BAD_FRAME,
    E_BUSY,
    E_INTERNAL,
    E_MODE_BUSY,
    E_PROFILE_BUSY,
    E_PROTOCOL,
    E_SESSION_LOCKED,
    E_SESSION_NOT_FOUND,
    E_UNKNOWN_REF,
    GatewayError,
    LOCATION_SESSION,
)
from .log import get_logger
from .projector import ProjectorState, project, snapshot_payload
from .protocol import (
    CONTROL_FRAMES,
    MAX_CONTEXT_PAGE,
    Command,
    Frame,
    command_session_id,
    encode,
    frame_matches,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..runtime.host import AgentHost
    from ..config.schema import GatewayLimits, HistorySettings
    from .server import ClientConnection

#: Default hole-fill delay before the pump asks the WAL (§6.2).
DEFAULT_GAP_TIMEOUT = 0.020
#: Recent events kept for diagnostics; WAL remains the source of truth.
DEFAULT_RING_SIZE = 2_000
#: Bounded command-idempotency table (§6.5).
DEFAULT_IDEMPOTENCY_SIZE = 1_024
#: One subscription stores at most this many catch-up frames before the replay
#: cutoff is applied; beyond it, the subscriber is told to resubscribe.
CATCHUP_LIMIT = 10_000
#: Room reserved inside ``max_frame_bytes`` for the command envelope.
CONTEXT_ENVELOPE_RESERVE = 8_192
#: Marker appended to message content that had to be shortened to fit a frame.
CONTEXT_TRUNCATION_MARKER = "\n…[truncated]"

logger = get_logger("session")


@dataclass(frozen=True, slots=True)
class QueuedInput:
    """A user message waiting for the session to become idle (§6.6)."""

    text: str
    client_message_id: str
    client_id: Optional[str]
    trace_id: Optional[str]
    metadata: dict = field(default_factory=dict)
    content: Optional[list] = None


@dataclass
class Subscription:
    """One connection's view of one session."""

    key: int
    connection: "ClientConnection"
    mode: str = "view"
    patterns: tuple = ()
    catchup: bool = True
    pending: deque = field(default_factory=deque)
    overflowed: bool = False

    def accepts(self, frame: Frame) -> bool:
        if frame.frame in CONTROL_FRAMES:
            return True
        if self.mode == "events":
            return frame.frame == "event" and frame_matches("event", self.patterns)
        return frame_matches(frame.frame, self.patterns)

    def deliver(self, frame: Frame) -> None:
        if not self.accepts(frame):
            return
        if self.catchup:
            if len(self.pending) < CATCHUP_LIMIT:
                self.pending.append((frame.seq, frame))
            else:
                # Never silently drop durable frames: the subscribe path turns
                # this into an explicit ``gap`` once the replay finishes.
                if not self.overflowed:
                    logger.debug(
                        "connection %d catch-up buffer exceeded %d frames; "
                        "replay will end with a gap",
                        self.connection.id, CATCHUP_LIMIT,
                    )
                self.overflowed = True
            return
        self.connection.send_frame(frame)


class SessionGateway:
    """Ordering, projection, subscriptions and command routing for one session."""

    def __init__(
        self,
        host: "AgentHost",
        session_id: str,
        *,
        limits: Optional["GatewayLimits"] = None,
        history: Optional["HistorySettings"] = None,
        input_policy: str = "steer",
        gap_timeout: float = DEFAULT_GAP_TIMEOUT,
        ring_size: int = DEFAULT_RING_SIZE,
        read_only: bool = False,
        follow: bool = False,
        allow_approval: bool = False,
    ) -> None:
        if input_policy not in ("queue", "steer", "interrupt", "reject"):
            raise ValueError(f"unknown input policy: {input_policy!r}")
        self.host = host
        self.session_id = session_id
        self.bus = host.bus
        self.limits = limits
        self.history_settings = history
        self.input_policy = input_policy
        self.gap_timeout = max(0.0, float(gap_timeout))
        self.ring_size = max(1, int(ring_size))
        #: A read-only gateway replays the WAL but never owns a reducer or a
        #: lease; it serves history/snapshot/artifacts while another process
        #: owns the session (§6.1).
        self.read_only = bool(read_only)
        #: A read-only gateway normally just replays the WAL.  ``follow`` adds
        #: the live ``on_any`` pump without creating an Agent or a lease — used
        #: for a subagent child session the orchestrator owns (design §8.4).
        self.follow = bool(follow)
        #: ``approval.decide`` is the only write a read-only child gateway may
        #: perform (human-in-the-loop with ``approval_policy=inherit``).
        self.allow_approval = bool(allow_approval)
        self._started = False

        self._state = ProjectorState()
        self._queue: asyncio.Queue = asyncio.Queue()
        self._buffer: dict[int, Event] = {}
        self._expected = 1
        #: Serialises the pump task with the WAL hole-filling task.  Both may
        #: observe the same ``expected`` seq; without this lock an event could be
        #: projected twice while the other task sits on an ``await``.
        self._order_lock = asyncio.Lock()
        self._ring: deque = deque(maxlen=self.ring_size)
        self._subscribers: dict[int, Subscription] = {}
        self._unsub = None
        self._pump_task: Optional[asyncio.Task] = None
        self._gap_task: Optional[asyncio.Task] = None
        self._resolving_gap = False
        self._closed = False

        self._command_lock = asyncio.Lock()
        self._input_lock = asyncio.Lock()
        self._input_queue: deque[QueuedInput] = deque()
        #: A user.message was committed but the pump has not projected it yet.
        #: Treat this window as busy so two clients cannot interleave two turns.
        self._published_input_pending = False
        self._pending_input_seq: Optional[int] = None
        self._idempotency: OrderedDict[str, dict] = OrderedDict()
        self._decided: OrderedDict[str, str] = OrderedDict()
        self._artifact_refs: set[str] = set()
        #: In-memory chunked image uploads keyed by (connection id, upload id).
        self._uploads: dict[tuple[int, str], dict] = {}
        self._finished_uploads: OrderedDict[tuple[int, str], float] = OrderedDict()
        self._dropped_frames = 0

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    async def start(self) -> "SessionGateway":
        """Replay the session, then start the live pump (idempotent).

        The ``on_any`` handler is registered *before* the first ``await`` so no
        event committed during the replay can fall between the two paths.
        """
        if self._started or self._closed:
            return self
        # Legacy compaction facts must be rejected before any frame is shown,
        # including the read-only attach path that never restores an Agent.
        assert_supported = getattr(self.host, "assert_session_supported", None)
        if callable(assert_supported):
            await assert_supported(self.session_id)
        if not self.read_only or self.follow:
            self._unsub = self.bus.on_any(self._on_event)

        try:
            events = await self.host.replay(self.session_id)
            state = ProjectorState()
            self._ring.clear()
            self._artifact_refs.clear()
            for event in events:
                frames, state = project(event, state)
                self._collect_refs(event)
                self._ring.append((event.seq, tuple(frames)))
                self._remember_committed_message(event)
        except BaseException:
            if self._unsub is not None:
                self._unsub()
                self._unsub = None
            raise

        state = await self._seed_state_mode(state)
        state = await self._seed_state_profile(state)
        self._state = state
        self._expected = (events[-1].seq + 1) if events else 1
        self._started = True
        logger.debug(
            "session %s gateway started (read_only=%s, replayed=%d, next_seq=%d)",
            self.session_id, self.read_only, len(events), self._expected,
        )
        if not self.read_only or self.follow:
            self._pump_task = asyncio.create_task(self._pump())
        return self

    async def _seed_initial_mode(self) -> Optional[dict]:
        """Seed the initial mode before any ``system.mode.changed`` event."""
        lookup = getattr(self.host, "session", None)
        handle = lookup(self.session_id) if callable(lookup) else None
        if handle is not None and getattr(handle, "mode", None) is not None:
            return {
                # Same shape as the `mode` frame and `snapshot_payload`: the
                # web/TUI clients key their binding on the canonical id.
                "id": f"{handle.mode.source_id}/{handle.mode.name}",
                "name": handle.mode.name,
                "source": handle.mode.source_id,
                "digest": handle.mode.digest,
                "from": None,
                "refresh": False,
            }
        get_info = getattr(self.host, "get_session_info", None)
        if not callable(get_info):
            return None
        info = await get_info(self.session_id)
        if info is None:
            return None
        metadata = dict(info.metadata or {})
        name = metadata.get("mode")
        if not name:
            return None
        source = metadata.get("mode_source")
        return {
            "id": f"{source}/{name}" if source else name,
            "name": name,
            "source": source,
            "digest": metadata.get("mode_digest"),
            "from": None,
            "refresh": False,
        }

    async def _seed_state_mode(self, state: ProjectorState) -> ProjectorState:
        """Fill the initial mode when the WAL has no ``system.mode.changed``.

        Replay rebuilds history from scratch, so a session that never switched
        modes would otherwise report ``mode: null`` in its snapshot even though
        the host bound one at activation. Live state and every replay-derived
        snapshot (subscribe, history) share this seed.
        """
        if state.mode is not None:
            return state
        seeded = await self._seed_initial_mode()
        return replace(state, mode=seeded) if seeded is not None else state

    async def _seed_initial_profile(self) -> Optional[str]:
        """The session's persisted profile before any ``system.profile.changed``."""
        lookup = getattr(self.host, "session", None)
        handle = lookup(self.session_id) if callable(lookup) else None
        if handle is not None and getattr(handle, "profile", None):
            return handle.profile
        get_info = getattr(self.host, "get_session_info", None)
        if not callable(get_info):
            return None
        info = await get_info(self.session_id)
        if info is None:
            return None
        profile = (info.metadata or {}).get("profile")
        return str(profile) if profile else None

    async def _seed_state_profile(self, state: ProjectorState) -> ProjectorState:
        """Seed ``snapshot.profile`` from the host-owned binding.

        The handle/metadata profile is the persisted source of truth: the WAL
        only records ``system.profile.changed`` events, so an explicit
        ``open_session(..., profile=...)`` override on an existing id (which
        rewrites the metadata without a new event) would otherwise be
        shadowed by the older replayed value.
        """
        persisted = await self._seed_initial_profile()
        if persisted is None:
            return state
        if state.profile is None or state.profile != persisted:
            return replace(state, profile=persisted)
        return state

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        logger.debug(
            "session %s gateway closing (%d subscriber(s), %d queued input(s))",
            self.session_id, len(self._subscribers), len(self._input_queue),
        )
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        gap_task, self._gap_task = self._gap_task, None
        if gap_task is not None:
            gap_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await gap_task
        task, self._pump_task = self._pump_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._subscribers.clear()
        self._input_queue.clear()
        self._uploads.clear()
        self._finished_uploads.clear()

    @property
    def state(self) -> ProjectorState:
        return self._state

    def snapshot(self) -> dict:
        return snapshot_payload(self._state)

    def drop_subscriber(self, connection_id: int) -> None:
        """Forget a disconnected client (called by the server on EOF)."""
        self._subscribers.pop(connection_id, None)
        for key in [key for key in self._uploads if key[0] == connection_id]:
            self._uploads.pop(key, None)
        for key in [key for key in self._finished_uploads if key[0] == connection_id]:
            self._finished_uploads.pop(key, None)

    def broadcast(self, frame: str, payload: Optional[dict] = None, *,
                  ephemeral: bool = False, seq: Optional[int] = None) -> None:
        """Send a control frame to every subscriber (e.g. ``bye``)."""
        self._fanout_control(Frame.create(
            frame, payload or {}, session_id=self.session_id,
            ephemeral=ephemeral, seq=seq,
        ))

    # ------------------------------------------------------------------
    # pump
    # ------------------------------------------------------------------
    def _on_event(self, event: Event) -> None:
        """Bus handler: never await, never do I/O (§6.3 / §7.7)."""
        if event.session_id == self.session_id:
            self._queue.put_nowait(event)

    async def _pump(self) -> None:
        while True:
            event = await self._queue.get()
            try:
                await self._accept(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a bad event must not kill the pump
                logger.exception(
                    "session %s failed to project %s seq=%s",
                    self.session_id, getattr(event, "type", None),
                    getattr(event, "seq", None),
                )
                self._log({
                    "kind": "gateway_pump_error",
                    "level": "error",
                    "msg": f"session {self.session_id}: {type(exc).__name__}: {exc}",
                    "ts": time.time(),
                    "session_id": self.session_id,
                    "type": getattr(event, "type", None),
                    "seq": getattr(event, "seq", None),
                })

    async def _accept(self, event: Event) -> None:
        async with self._order_lock:
            await self._accept_locked(event)

    async def _accept_locked(self, event: Event) -> None:
        seq = int(event.seq or 0)
        if seq <= 0 or seq < self._expected:
            return  # duplicate / already projected
        if seq > self._expected:
            self._buffer.setdefault(seq, event)
            self._schedule_gap()
            return
        await self._deliver(event)
        self._expected = seq + 1
        await self._drain_buffer_locked()

    async def _drain_buffer(self) -> None:
        async with self._order_lock:
            await self._drain_buffer_locked()

    async def _drain_buffer_locked(self) -> None:
        while self._expected in self._buffer:
            event = self._buffer.pop(self._expected)
            await self._deliver(event)
            self._expected += 1

    def _schedule_gap(self) -> None:
        if self._closed or self._resolving_gap:
            return
        if self._gap_task is None or self._gap_task.done():
            self._gap_task = asyncio.create_task(self._resolve_gap())

    async def _resolve_gap(self) -> None:
        """Wait briefly, then ask the WAL; still missing → explicit ``gap``."""
        self._resolving_gap = True
        try:
            await asyncio.sleep(self.gap_timeout)
            missing = self._expected
            if missing in self._buffer:
                await self._drain_buffer()
                return
            events = await self.host.replay(self.session_id, after_seq=missing - 1)
            for event in events:
                if self._closed:
                    return
                if event.seq >= missing:
                    await self._accept(event)
            if self._expected != missing:
                return
            last = int(await self.host.last_seq(self.session_id))
            target = min(self._buffer) if self._buffer else max(missing, last + 1)
            self._emit_gap(missing, max(missing, target - 1))
            self._expected = target
            await self._drain_buffer()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - surface as a gap, never hang
            missing = self._expected
            logger.warning(
                "session %s gap resolution failed at seq %d: %s: %s",
                self.session_id, missing, type(exc).__name__, exc,
            )
            self._emit_gap(missing, missing - 1)
            self._log({
                "kind": "gateway_gap_error",
                "level": "error",
                "msg": f"gap resolution failed: {type(exc).__name__}: {exc}",
                "ts": time.time(),
                "session_id": self.session_id,
            })
        finally:
            self._resolving_gap = False
            self._gap_task = None

    def _emit_gap(self, from_seq: int, to_seq: int) -> None:
        if (
            self._pending_input_seq is not None
            and from_seq <= self._pending_input_seq <= max(from_seq, to_seq)
        ):
            # The host input event fell into a loss window; do not keep the
            # session marked busy waiting for a projection that will not come.
            self._published_input_pending = False
            self._pending_input_seq = None
        logger.warning(
            "session %s emitting gap %d..%d (%d event(s) buffered)",
            self.session_id, from_seq, to_seq, len(self._buffer),
        )
        frame = Frame.create(
            "gap",
            {"from_seq": from_seq, "to_seq": to_seq},
            session_id=self.session_id,
            seq=max(from_seq, to_seq),
        )
        self._fanout_control(frame)

    async def _deliver(self, event: Event) -> None:
        frames, state = project(event, self._state)
        self._state = state
        self._collect_refs(event)
        self._ring.append((event.seq, tuple(frames)))
        self._remember_committed_message(event)
        if event.type == "user.message":
            self._published_input_pending = False
            self._pending_input_seq = None
        if event.type == "tool.call.requested":
            call_id = event.payload.get("call_id")
            if call_id:
                self._decided.pop(call_id, None)

        raw = Frame.create(
            "event",
            event.to_dict(),
            session_id=self.session_id,
            seq=event.seq,
            ephemeral=event.type.endswith(".delta"),
        )
        self._fanout(raw, semantic=False)
        for ordinal, projected in enumerate(frames):
            frame = Frame.create(
                projected.name,
                projected.payload,
                session_id=self.session_id,
                seq=event.seq,
                ephemeral=projected.ephemeral,
                ordinal=ordinal,
            )
            self._fanout(frame, semantic=True)

        # Release a queued message only on an event that *definitively* ends the
        # round.  In particular, ``llm.completed`` without tools is not enough:
        # the reducer may still be finishing (and is about to publish
        # ``agent.completed``); publishing the next user message first could
        # make the reducer drop the old final assistant message.
        release = event.type in ("agent.completed", "tool.cancel.requested")
        if event.type == "llm.completed" and event.payload.get("interrupted"):
            release = True
        if release and self._state.phase == phases.IDLE:
            await self._maybe_release_next_input()

    # ------------------------------------------------------------------
    # fan-out
    # ------------------------------------------------------------------
    def _fanout(self, frame: Frame, *, semantic: bool) -> None:
        for subscription in list(self._subscribers.values()):
            if semantic != (subscription.mode == "view"):
                continue
            subscription.deliver(frame)

    def _fanout_control(self, frame: Frame) -> None:
        for subscription in list(self._subscribers.values()):
            subscription.deliver(frame)

    # ------------------------------------------------------------------
    # command dispatch
    # ------------------------------------------------------------------
    async def dispatch(self, cmd: Command, connection: "ClientConnection") -> dict:
        """Route one validated command; returns the ``result`` payload."""
        if self.read_only and cmd.name in (
            "user.message", "attachment.admit", "attachment.upload",
            "user.interrupt", "agent.resume",
            "session.mode.set", "session.profile.set", "session.compact",
            "session.compaction.delete_last", "session.task.stop",
        ):
            raise GatewayError(
                E_SESSION_LOCKED,
                "session is owned by another process; attach to the owner to write",
                location=LOCATION_SESSION,
                retryable=True,
            )
        if self.read_only and cmd.name == "approval.decide" and not self.allow_approval:
            raise GatewayError(
                E_SESSION_LOCKED,
                "session is owned by another process; attach to the owner to write",
                location=LOCATION_SESSION,
                retryable=True,
            )
        target = command_session_id(cmd)
        if target is not None and target != self.session_id:
            raise GatewayError(
                E_PROTOCOL,
                "command session_id does not match the addressed session",
                location=LOCATION_SESSION,
            )
        async with self._command_lock:
            if cmd.name == "user.message":
                return await self._user_message(cmd, connection)
            if cmd.name == "attachment.admit":
                return await self._attachment_admit(cmd, connection)
            if cmd.name == "attachment.upload":
                return await self._attachment_upload(cmd, connection)
            if cmd.name == "user.interrupt":
                self._invalidate_approvals()
                committed = await self._publish(
                    Event.create(
                        "user.interrupt",
                        {"reason": cmd.args.get("reason"), "client_id": connection.id},
                        session_id=self.session_id,
                        trace_id=cmd.trace_id,
                    )
                )
                return _receipt(committed)
            if cmd.name == "approval.decide":
                return await self._approval_decide(cmd, connection)
            if cmd.name == "agent.resume":
                committed = await self._publish(
                    Event.create(
                        "agent.resumed",
                        {"client_id": connection.id},
                        session_id=self.session_id,
                        trace_id=cmd.trace_id,
                    )
                )
                return _receipt(committed)
            if cmd.name == "session.mode.set":
                return await self._mode_set(cmd, connection)
            if cmd.name == "session.profile.set":
                return await self._profile_set(cmd, connection)
            if cmd.name == "session.subscribe":
                return await self._subscribe(cmd, connection)
            if cmd.name == "session.unsubscribe":
                removed = self._subscribers.pop(connection.id, None)
                return {"unsubscribed": removed is not None}
            if cmd.name == "history.read":
                return await self._history(cmd, connection)
            if cmd.name == "artifact.read":
                return await self._artifact(cmd, connection)
            if cmd.name == "session.context":
                return await self._context(cmd)
            if cmd.name == "session.compact":
                return await self._compact(cmd)
            if cmd.name == "session.compactions":
                return await self._compactions(cmd)
            if cmd.name == "session.compaction.delete_last":
                return await self._delete_last_compaction(cmd)
            if cmd.name == "session.tasks":
                return self._tasks_result()
            if cmd.name == "session.task.stop":
                return await self._task_stop(cmd, connection)
            if cmd.name == "session.get":
                return {"session_id": self.session_id, "snapshot": self.snapshot()}
        raise GatewayError(
            E_INTERNAL, f"command {cmd.name!r} is not routable to a session",
            location=LOCATION_SESSION,
        )

    # -- user input ------------------------------------------------------
    async def _user_message(self, cmd: Command, connection: "ClientConnection") -> dict:
        args = cmd.args
        client_message_id = args["client_message_id"]

        async with self._input_lock:
            cached = self._idempotency.get(client_message_id)
            if cached is not None:
                self._idempotency.move_to_end(client_message_id)
                logger.debug(
                    "session %s duplicate user.message %s from client=%d",
                    self.session_id, client_message_id, connection.id,
                )
                return {**cached, "duplicate": True}

            text, content = await self._prepare_user_content(args)

            # ``steer`` deliberately accepts input while a turn is in flight:
            # the Agent buffers it in ``step_inbox`` and adopts foreground calls
            # so it can land at the turn boundary.  The other policies keep the
            # historical busy queue.
            if self.input_policy != "steer" and (
                self._state.phase != phases.IDLE
                or self._input_queue
                or self._published_input_pending
            ):
                if self.input_policy == "reject":
                    raise GatewayError(
                        E_BUSY, "session is busy", retryable=True,
                        location=LOCATION_SESSION,
                        context={"phase": self._state.phase},
                    )
                if self.input_policy == "interrupt":
                    self._invalidate_approvals()
                    await self._publish(
                        Event.create(
                            "user.interrupt",
                            {"reason": "user.message", "client_id": connection.id},
                            session_id=self.session_id,
                            trace_id=cmd.trace_id,
                        )
                    )
                self._input_queue.append(QueuedInput(
                    text=text,
                    client_message_id=client_message_id,
                    client_id=connection.id,
                    trace_id=cmd.trace_id,
                    metadata=dict(args.get("metadata") or {}),
                    content=content,
                ))
                logger.debug(
                    "session %s queued user.message %s from client=%d "
                    "(phase=%s, pending=%d)",
                    self.session_id, client_message_id, connection.id,
                    self._state.phase, len(self._input_queue),
                )
                record = {
                    "client_message_id": client_message_id,
                    "event_id": None,
                    "seq": None,
                    "queued": True,
                }
                self._remember(client_message_id, record)
                return dict(record)

            self._published_input_pending = True
            try:
                committed = await self._publish_user_message(
                    text=text,
                    client_message_id=client_message_id,
                    client_id=connection.id,
                    trace_id=cmd.trace_id,
                    metadata=dict(args.get("metadata") or {}),
                    content=content,
                )
            except BaseException:
                self._published_input_pending = False
                raise
            if committed is None:
                self._published_input_pending = False
            else:
                self._pending_input_seq = int(committed.seq or 0)
            record = {
                "client_message_id": client_message_id,
                **_receipt(committed),
                "queued": False,
            }
            self._remember(client_message_id, record)
            return dict(record)

    async def _prepare_user_content(self, args: dict) -> tuple[str, Optional[list]]:
        """Validate/normalise user content blocks and derive legacy ``text``."""
        raw = args.get("content")
        if not isinstance(raw, list) or not raw:
            return args.get("text", ""), None
        has_image = any(
            isinstance(part, dict) and part.get("type") == "image"
            for part in raw
        )
        if not has_image:
            text = "".join(
                part.get("text", "")
                for part in raw
                if isinstance(part, dict) and part.get("type") == "text"
            )
            return text, None
        image_blocks = [
            part for part in raw
            if isinstance(part, dict) and part.get("type") == "image"
        ]
        from ..runtime.images.errors import ImageError

        try:
            normalised_images = await self.host.validate_user_image_blocks(
                self.session_id, image_blocks,
            )
        except asyncio.CancelledError:
            raise
        except ImageError as exc:
            raise GatewayError(
                exc.code, str(exc), location=LOCATION_SESSION, exc=exc,
            ) from exc
        iterator = iter(normalised_images)
        content: list = []
        for part in raw:
            if not isinstance(part, dict):
                raise GatewayError(
                    E_BAD_FRAME, "user content part must be an object",
                    location=LOCATION_SESSION,
                )
            if part.get("type") == "image":
                content.append(next(iterator))
            elif part.get("type") == "text":
                content.append({"type": "text", "text": str(part.get("text", ""))})
        text = "".join(
            part["text"] for part in content if part.get("type") == "text"
        )
        return text, content

    async def _publish_user_message(
        self,
        *,
        text: str,
        client_message_id: str,
        client_id: Optional[str],
        trace_id: Optional[str],
        metadata: dict,
        content: Optional[list] = None,
    ) -> Optional[Event]:
        payload = {
            "text": text,
            "client_message_id": client_message_id,
            "client_id": client_id,
        }
        if content is not None:
            payload["content"] = content
        if metadata:
            payload["metadata"] = metadata
        return await self._publish(
            Event.create(
                "user.message", payload,
                session_id=self.session_id, trace_id=trace_id,
            )
        )

    async def _maybe_release_next_input(self) -> None:
        """Publish one queued message once the session returns to idle (§6.6)."""
        async with self._input_lock:
            if not self._input_queue or self._state.phase != phases.IDLE:
                return
            item = self._input_queue.popleft()
            self._published_input_pending = True
            try:
                committed = await self._publish_user_message(
                    text=item.text,
                    client_message_id=item.client_message_id,
                    client_id=item.client_id,
                    trace_id=item.trace_id,
                    metadata=item.metadata,
                )
            except GatewayError as exc:
                self._published_input_pending = False
                logger.warning(
                    "session %s could not release queued user.message %s: "
                    "%s: %s",
                    self.session_id, item.client_message_id, exc.code, exc,
                )
                self._remember(item.client_message_id, {
                    "client_message_id": item.client_message_id,
                    "event_id": None,
                    "seq": None,
                    "queued": False,
                    "error": exc.to_dict(),
                })
                self._fanout_control(Frame.create(
                    "notice",
                    {"kind": "input_failed", "error_info": exc.to_dict()},
                    session_id=self.session_id,
                ))
                return
            if committed is None:
                self._published_input_pending = False
            else:
                self._pending_input_seq = int(committed.seq or 0)
            self._remember(item.client_message_id, {
                "client_message_id": item.client_message_id,
                **_receipt(committed),
                "queued": False,
            })

    # -- attachment admission (Phase 2) ---------------------------------
    def _decode_upload_chunk(self, data) -> bytes:
        if not isinstance(data, str) or not data:
            raise GatewayError(
                E_BAD_FRAME, "attachment data must be non-empty base64",
                location=LOCATION_SESSION,
            )
        try:
            raw = base64.b64decode(data, validate=True)
        except Exception as exc:  # noqa: BLE001 - malformed input is data
            raise GatewayError(
                E_BAD_FRAME, "attachment data is not valid base64",
                location=LOCATION_SESSION, exc=exc,
            ) from exc
        if not raw:
            raise GatewayError(
                E_BAD_FRAME, "attachment data must not decode to empty bytes",
                location=LOCATION_SESSION,
            )
        return raw

    async def _attachment_admit(self, cmd: Command, connection: "ClientConnection") -> dict:
        raw = self._decode_upload_chunk(cmd.args.get("data"))
        from ..runtime.images.errors import ImageError

        try:
            block = await self.host.admit_user_image(
                self.session_id, raw, name=cmd.args.get("name"),
            )
        except asyncio.CancelledError:
            raise
        except ImageError as exc:
            raise GatewayError(
                exc.code, str(exc), location=LOCATION_SESSION, exc=exc,
            ) from exc
        return {"attachment": block}

    def _drop_stale_uploads(self, now: float) -> None:
        ttl = 300.0
        stale = [
            key for key, state in self._uploads.items()
            if now - float(state.get("ts", now)) > ttl
        ]
        for key in stale:
            self._uploads.pop(key, None)

    async def _attachment_upload(self, cmd: Command, connection: "ClientConnection") -> dict:
        upload_id = cmd.args["upload_id"]
        eof = bool(cmd.args.get("eof"))
        key = (connection.id, upload_id)
        now = time.monotonic()
        self._drop_stale_uploads(now)
        if key in self._finished_uploads:
            raise GatewayError(
                E_BAD_FRAME, "upload_id was already committed",
                location=LOCATION_SESSION,
            )
        raw = self._decode_upload_chunk(cmd.args.get("data"))
        state = self._uploads.get(key)
        if state is None:
            active = sum(1 for k in self._uploads if k[0] == connection.id)
            if active >= 8:
                raise GatewayError(
                    E_BAD_FRAME, "too many concurrent uploads on this connection",
                    location=LOCATION_SESSION,
                )
            state = {"parts": [], "size": 0, "name": cmd.args.get("name")}
            self._uploads[key] = state
        if cmd.args.get("name"):
            state["name"] = cmd.args.get("name")
        try:
            max_bytes = int(self.host.current_config().agent.images.max_bytes)
        except Exception:  # noqa: BLE001 - fall back to service default
            max_bytes = int(getattr(self.host.image_service, "max_bytes", 4 * 1024 * 1024))
        if state["size"] + len(raw) > max_bytes:
            self._uploads.pop(key, None)
            raise GatewayError(
                "E_IMAGE_TOO_LARGE",
                f"image exceeds {max_bytes} bytes",
                location=LOCATION_SESSION,
            )
        state["parts"].append(raw)
        state["size"] += len(raw)
        state["ts"] = now
        if not eof:
            return {
                "upload_id": upload_id,
                "received": state["size"],
                "eof": False,
            }
        data = b"".join(state["parts"])
        name = state.get("name")
        self._uploads.pop(key, None)
        from ..runtime.images.errors import ImageError

        try:
            block = await self.host.admit_user_image(
                self.session_id, data, name=name,
            )
        except asyncio.CancelledError:
            raise
        except ImageError as exc:
            raise GatewayError(
                exc.code, str(exc), location=LOCATION_SESSION, exc=exc,
            ) from exc
        self._finished_uploads[key] = now
        while len(self._finished_uploads) > 1024:
            self._finished_uploads.popitem(last=False)
        return {
            "upload_id": upload_id,
            "received": len(data),
            "eof": True,
            "attachment": block,
        }

    # -- approval --------------------------------------------------------
    async def _mode_set(self, cmd: Command, connection: "ClientConnection") -> dict:
        """Switch the session mode while its gateway queue is idle."""
        mode = cmd.args.get("mode")
        current = self.host.session(self.session_id)
        before_digest = (
            current.mode_binding.digest
            if current is not None and current.mode_binding is not None
            else ""
        )
        async with self._input_lock:
            busy = (
                self._state.phase != phases.IDLE
                or bool(self._input_queue)
                or self._published_input_pending
            )
        if busy:
            raise GatewayError(
                E_MODE_BUSY,
                "session is busy; wait for the current round to finish",
                location=LOCATION_SESSION,
                retryable=True,
            )
        try:
            handle = await self.host.set_mode(
                self.session_id, mode, trace_id=cmd.trace_id,
            )
        except ConfigError as exc:
            raise GatewayError(
                exc.code, str(exc),
                location=LOCATION_SESSION,
                retryable=exc.code == "E_MODE_BUSY",
                context={"key": exc.key},
            ) from exc
        binding = handle.mode_binding
        if binding is None:
            raise GatewayError(
                E_INTERNAL, "session has no mode binding",
                location=LOCATION_SESSION,
            )
        return {
            "session_id": self.session_id,
            "changed": binding.digest != before_digest,
            "mode": {
                "id": f"{binding.resolution.source_id}/{binding.resolution.name}",
                "name": binding.resolution.name,
                "source": binding.resolution.source_id,
                "digest": binding.digest,
                "tools": len(binding.resolution.tool_specs),
                "skills": len(binding.resolution.filtered_skills),
            },
            "warnings": list(handle.warnings),
        }

    async def _profile_set(self, cmd: Command, connection: "ClientConnection") -> dict:
        """Explicitly switch this session's provider/model (§3.7 / I25)."""
        profile = cmd.args["profile"]
        current = self.host.session(self.session_id)
        before = current.profile if current is not None else None
        async with self._input_lock:
            busy = (
                self._state.phase != phases.IDLE
                or bool(self._input_queue)
                or self._published_input_pending
            )
        if busy:
            raise GatewayError(
                E_PROFILE_BUSY,
                "session is busy; wait for the current round to finish",
                location=LOCATION_SESSION,
                retryable=True,
            )
        try:
            handle = await self.host.switch_session_profile(
                self.session_id, profile, trace_id=cmd.trace_id,
            )
        except ConfigError as exc:
            raise GatewayError(
                exc.code, str(exc),
                location=LOCATION_SESSION,
                retryable=exc.code == E_PROFILE_BUSY,
                context={"key": exc.key},
            ) from exc
        cfg = self.host.current_config()
        try:
            llm = cfg.agent.profile(handle.profile)
        except ConfigError:  # pragma: no cover - config changed mid-command
            provider = model = None
        else:
            provider, model = llm.provider, llm.model
        return {
            "session_id": self.session_id,
            "changed": handle.profile != before,
            "profile": handle.profile,
            "provider": provider,
            "model": model,
            "config_digest": handle.config_digest,
        }

    async def _compactions(self, cmd: Command) -> dict:
        """Read-only compaction history/summary transport (P2 §3.3)."""
        args = cmd.args
        handle = self.host.session(self.session_id)
        state = handle.agent.state if handle is not None else None
        result = await self.host.service.compactions(
            self.session_id,
            state=state,
            limit=int(args.get("limit") or 20),
            offset=int(args.get("offset") or 0),
            include_summary=bool(args.get("include_summary", True)),
            include_inflight=bool(args.get("include_inflight", True)),
            request_id=args.get("request_id"),
        )
        # Summary artifacts created by this read must be readable through the
        # same session gateway (``artifact.read`` checks the produced-ref set).
        for item in result.get("compactions") or ():
            ref = item.get("summary_artifact")
            if isinstance(ref, str) and ref:
                self._artifact_refs.add(ref)
        return result

    async def _compact(self, cmd: Command) -> dict:
        """Accept one manual compaction (spec §14.2).

        The command acknowledges acceptance only; ``compaction.applied`` /
        ``compaction.failed`` frames carry the eventual outcome.  Busy is
        checked against the projected phase and this gateway's own input queue
        so a command cannot slip in while a round is starting.
        """
        async with self._input_lock:
            busy = (
                self._state.phase != phases.IDLE
                or bool(self._input_queue)
                or self._published_input_pending
            )
        if busy:
            raise GatewayError(
                E_BUSY,
                "session is busy",
                retryable=True,
                location=LOCATION_SESSION,
                context={"phase": self._state.phase},
            )
        reason = cmd.args.get("reason", "manual")
        try:
            result = await self.host.compact_session(
                self.session_id, reason=reason,
            )
        except LookupError as exc:
            raise GatewayError(
                E_SESSION_NOT_FOUND,
                f"session not found: {self.session_id!r}",
                location=LOCATION_SESSION,
            ) from exc
        except ConfigError as exc:
            raise GatewayError(
                exc.code,
                str(exc),
                location=LOCATION_SESSION,
                retryable=exc.code == "E_CONTEXT_COMPACTION_BUSY",
                context={"key": exc.key},
            ) from exc
        return {"session_id": self.session_id, **dict(result or {})}

    async def _delete_last_compaction(self, cmd: Command) -> dict:
        """Undo the latest compaction record (phase-3 design §4.3).

        Busy is checked against the projected phase and this gateway's input
        queue first; the Agent repeats the check under its reducer lock and its
        ``busy`` result is mapped to ``E_BUSY`` rather than ``removed:false``.
        """
        async with self._input_lock:
            busy = (
                self._state.phase != phases.IDLE
                or bool(self._input_queue)
                or self._published_input_pending
            )
        if busy:
            raise GatewayError(
                E_BUSY,
                "session is busy",
                retryable=True,
                location=LOCATION_SESSION,
                context={"phase": self._state.phase},
            )
        try:
            result = await self.host.remove_last_compaction(
                self.session_id, request_id=cmd.args.get("request_id"),
            )
        except LookupError as exc:
            raise GatewayError(
                E_SESSION_NOT_FOUND,
                f"session not found: {self.session_id!r}",
                location=LOCATION_SESSION,
            ) from exc
        except ConfigError as exc:
            raise GatewayError(
                exc.code if str(exc.code).startswith("E_") else E_INTERNAL,
                str(exc),
                location=LOCATION_SESSION,
                retryable=exc.code == "E_CONTEXT_COMPACTION_BUSY",
                context={"key": exc.key},
            ) from exc

        result = dict(result or {})
        if result.get("reason") == "busy":
            raise GatewayError(
                E_BUSY,
                "session is busy",
                retryable=True,
                location=LOCATION_SESSION,
                context={"phase": self._state.phase},
            )
        if result.get("reason") == "replay":
            raise GatewayError(
                E_INTERNAL,
                "session is replaying",
                location=LOCATION_SESSION,
            )
        return {"session_id": self.session_id, **result}

    async def _approval_decide(self, cmd: Command, connection: "ClientConnection") -> dict:
        call_id = cmd.args["call_id"]
        raw_decision = cmd.args["decision"]
        decision = "granted" if raw_decision in ("grant", "granted") else "denied"

        if (
            call_id in self._decided
            or call_id not in self._state.pending_approval_ids
            or call_id not in self.host.approvals.pending_ids(self.session_id)
        ):
            raise GatewayError(
                E_APPROVAL_GONE,
                f"approval {call_id!r} is no longer pending",
                location=LOCATION_SESSION,
                context={"call_id": call_id},
            )
        self._decided[call_id] = decision
        while len(self._decided) > 256:
            self._decided.popitem(last=False)
        logger.debug(
            "session %s approval %s %s (client=%d)",
            self.session_id, call_id, decision, connection.id,
        )

        etype = "approval.granted" if decision == "granted" else "approval.denied"
        committed = await self._publish(
            Event.create(
                etype,
                {
                    "call_id": call_id,
                    "reason": cmd.args.get("reason"),
                    "client_id": connection.id,
                },
                session_id=self.session_id,
                trace_id=cmd.trace_id,
            )
        )
        return {
            "call_id": call_id,
            "decision": decision,
            **_receipt(committed),
        }

    # -- derived context -------------------------------------------------
    async def _context(self, cmd: Command) -> dict:
        """Return a bounded page of the derived context plan.

        A live session uses the reducer's own builder, so host system blocks
        (subagent role/environment/output contract, skill index) are included.
        A closed session falls back to the persisted state, where those
        host-only blocks are no longer available.

        ``digest`` / ``estimated_tokens`` / ``messages_total`` always describe
        the *full* plan; only ``messages`` is paginated.  Packing the whole
        plan into one command result used to exceed ``max_frame_bytes`` and the
        server replaced it with ``E_PAYLOAD_TOO_LARGE``.
        """
        handle = self.host.session(self.session_id)
        if handle is not None:
            agent = handle.agent
            state = agent.state
            policy = getattr(agent, "context_policy", None)
            # ``tools_schema`` is the provider-facing list: for a root it also
            # contains the reserved spawn schema that never enters the registry.
            tools = agent.tools_schema
            plan = await agent.ctx_builder.build(agent.state, tools=tools)
            blocks = getattr(agent.ctx_builder, "system_blocks", ()) or ()
            prompt = getattr(agent.ctx_builder, "system_prompt", None)
            base = {
                "session_id": self.session_id,
                "kind": handle.kind,
                "phase": agent.state.phase,
                "round": agent.state.round,
                "source": "live",
                "system_blocks_included": bool(blocks or prompt),
                "digest": plan.digest,
                "estimated_tokens": plan.estimated_tokens(),
                "tools": [
                    name for name in (
                        self._schema_name(schema) for schema in tools
                    ) if name
                ],
            }
        else:
            info = await self.host.get_session_info(self.session_id)
            if info is None:
                raise GatewayError(
                    E_SESSION_NOT_FOUND,
                    f"session not found: {self.session_id!r}",
                    location=LOCATION_SESSION,
                )
            plan = await self.host.service.context(self.session_id, tools=())
            state_at = getattr(self.host.service, "state_at", None)
            state = (
                await state_at(self.session_id) if callable(state_at) else None
            )
            policy_getter = getattr(self.host, "context_policy", None)
            policy = policy_getter() if callable(policy_getter) else None
            base = {
                "session_id": self.session_id,
                "kind": info.kind,
                "phase": info.phase,
                "round": info.round,
                "source": "replay",
                "system_blocks_included": False,
                "digest": plan.digest,
                "estimated_tokens": plan.estimated_tokens(),
                "tools": [],
            }

        summary_profile = ""
        config_getter = getattr(self.host, "current_config", None)
        if callable(config_getter):
            try:
                summary_profile = (
                    config_getter().agent.context.summary_profile or ""
                )
            except Exception:  # noqa: BLE001 - read-only block must not fail
                summary_profile = ""
        base["compaction"] = _compaction_context(policy, state, summary_profile)

        # Copy only the requested page; a long session's plan can be large.
        messages = plan.messages
        total = len(messages)
        offset = min(max(0, int(cmd.args.get("offset") or 0)), total)
        # An explicit ``limit`` opts into count-based paging; otherwise return as
        # many messages as the byte budget allows (older clients do not page and
        # must not silently lose messages 101+).
        requested_limit = cmd.args.get("limit")
        if requested_limit is None:
            limit = max(1, total)
        else:
            limit = min(max(1, int(requested_limit)), MAX_CONTEXT_PAGE)
        include_messages = bool(cmd.args.get("include_messages", True))
        if include_messages:
            page, next_offset, has_more, truncated = self._context_page(
                base, messages, offset, limit
            )
        else:
            page, next_offset, has_more, truncated = [], offset, False, False

        return {"context": {
            **base,
            "messages_total": total,
            "offset": offset,
            "next_offset": next_offset,
            "has_more": has_more,
            "truncated": truncated,
            "messages": page,
        }}

    def _context_page(
        self, base: dict, messages: tuple, offset: int, limit: int
    ) -> tuple[list, int, bool, bool]:
        """Fit as many provider messages as the frame budget allows.

        The page is filled from ``offset`` until the encoded result would cross
        the budget.  When even the first message is too large, its content is
        truncated so the page always makes progress (``next_offset`` advances).
        """
        budget = self._context_budget()
        empty = {"context": {
            **base,
            "messages_total": len(messages),
            "offset": offset,
            "next_offset": offset,
            "has_more": False,
            "truncated": False,
            "messages": [],
        }}
        size = len(encode(empty).encode("utf-8"))
        page: list = []
        truncated = False
        for index in range(offset, min(offset + limit, len(messages))):
            message = dict(messages[index])
            message_size = len(encode(message).encode("utf-8")) + 1
            if size + message_size <= budget:
                page.append(message)
                size += message_size
                continue
            if page:
                break
            fitted, was_truncated = self._fit_context_message(
                message, max(1, budget - size - 2)
            )
            page.append(fitted)
            truncated = truncated or was_truncated
            size += len(encode(fitted).encode("utf-8")) + 1
            break
        next_offset = offset + len(page)
        return page, next_offset, next_offset < len(messages), truncated

    def _context_budget(self) -> int:
        max_frame_bytes = 1_048_576
        if self.limits is not None:
            max_frame_bytes = int(self.limits.max_frame_bytes)
        return max(1024, max_frame_bytes - CONTEXT_ENVELOPE_RESERVE)

    @staticmethod
    def _fit_context_message(message: dict, budget: int) -> tuple[dict, bool]:
        """Shorten one provider message until its encoded form fits ``budget``."""
        if len(encode(message).encode("utf-8")) <= budget:
            return message, False
        fitted = dict(message)
        # Optional decorations are dropped before content: a giant tool-call
        # argument can dominate the message even when ``content`` is short.
        for key in ("reasoning", "tool_calls"):
            if key in fitted:
                del fitted[key]
                if len(encode(fitted).encode("utf-8")) <= budget:
                    fitted["truncated"] = True
                    return fitted, True
        content = fitted.get("content", "")
        if isinstance(content, list):
            fitted, fitted_ok = SessionGateway._fit_content_list(
                fitted, content, budget,
            )
            if not fitted_ok:
                fitted = {
                    "role": str(message.get("role") or "user"),
                    "content": "",
                    "truncated": True,
                }
            fitted["truncated"] = True
            return fitted, True
        if isinstance(content, str):
            lo, hi = 0, len(content)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                fitted["content"] = content[:mid] + CONTEXT_TRUNCATION_MARKER
                if len(encode(fitted).encode("utf-8")) <= budget:
                    lo = mid
                else:
                    hi = mid - 1
            fitted["content"] = content[:lo] + CONTEXT_TRUNCATION_MARKER
        if len(encode(fitted).encode("utf-8")) > budget:
            fitted = {
                "role": str(message.get("role") or "user"),
                "content": "",
                "truncated": True,
            }
        fitted["truncated"] = True
        return fitted, True

    @staticmethod
    def _fit_content_list(fitted: dict, content: list, budget: int) -> tuple[dict, bool]:
        """Keep image refs as short placeholders and truncate text blocks."""
        compact: list = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image":
                ref = part.get("ref")
                compact.append({
                    "type": "image",
                    "ref": ref if isinstance(ref, str) else "",
                })
            elif isinstance(part, dict) and part.get("type") == "text" \
                    and isinstance(part.get("text"), str):
                compact.append({"type": "text", "text": part["text"]})
            else:
                compact.append(part)
        candidate = dict(fitted)
        candidate["content"] = compact
        if len(encode(candidate).encode("utf-8")) <= budget:
            return candidate, True
        text_total = sum(
            len(part["text"]) for part in compact
            if isinstance(part, dict) and part.get("type") == "text"
        )

        def build(limit: int) -> list:
            remaining = limit
            built: list = []
            for part in compact:
                if isinstance(part, dict) and part.get("type") == "text":
                    text = part["text"]
                    kept = text[:min(len(text), remaining)]
                    remaining -= len(kept)
                    built.append({"type": "text", "text": kept})
                else:
                    built.append(part)
            return built

        low, high = 0, text_total
        best = None
        while low <= high:
            mid = (low + high) // 2
            trial = dict(fitted)
            trial["content"] = build(mid)
            if len(encode(trial).encode("utf-8")) <= budget:
                best = trial
                low = mid + 1
            else:
                high = mid - 1
        if best is not None:
            return best, True
        # Even zero text does not fit: shrink the image placeholders too.
        minimal = [
            part for part in compact
            if isinstance(part, dict) and part.get("type") == "image"
        ]
        while minimal:
            trial = dict(fitted)
            trial["content"] = minimal
            if len(encode(trial).encode("utf-8")) <= budget:
                return trial, True
            minimal = minimal[:-1]
        return fitted, False

    @staticmethod
    def _schema_name(schema) -> Optional[str]:
        if not isinstance(schema, dict):
            return None
        function = schema.get("function")
        target = function if isinstance(function, dict) else schema
        name = target.get("name")
        return name if isinstance(name, str) else None

    # -- background tasks (§15.2) -----------------------------------------
    def _require_background(self) -> None:
        cfg = self.host.current_config()
        if not (
            cfg.agent.background.enabled
            or cfg.agent.subagents.force_background
        ):
            raise GatewayError(
                E_BACKGROUND_DISABLED,
                "background tasks are disabled by the host",
                location=LOCATION_SESSION,
            )

    def _tasks_result(self) -> dict:
        self._require_background()
        return {
            "session_id": self.session_id,
            "tasks": [dict(info) for _, info in self._state.background],
        }

    async def _task_stop(
        self, cmd: Command, connection: "ClientConnection",
    ) -> dict:
        self._require_background()
        task_id = cmd.args["task_id"]
        committed = await self._publish(Event.create(
            "background.cancel.requested",
            {
                "task_id": task_id,
                "reason": cmd.args.get("reason") or "client stop",
                "requested_by": "client",
                "client_id": connection.id,
            },
            session_id=self.session_id,
            trace_id=cmd.trace_id,
        ))
        return {**_receipt(committed), "task_id": task_id}

    # -- subscribe / replay ----------------------------------------------
    async def _subscribe(self, cmd: Command, connection: "ClientConnection") -> dict:
        after_seq = int(cmd.args.get("after_seq") or 0)
        mode = cmd.args.get("mode", "view")
        patterns = tuple(cmd.args.get("frames") or ())
        if len(patterns) > 64 or any(len(p) > 128 for p in patterns):
            raise GatewayError(
                E_BAD_FRAME, "too many or oversized frame filters",
                location=LOCATION_SESSION,
            )
        logger.debug(
            "session %s subscribe client=%d after_seq=%d mode=%s frames=%d",
            self.session_id, connection.id, after_seq, mode, len(patterns),
        )

        subscription = Subscription(
            key=connection.id,
            connection=connection,
            mode=mode,
            patterns=patterns,
            catchup=True,
        )
        self._subscribers[connection.id] = subscription
        connection.resume_session(self.session_id)  # an explicit subscribe lifts a gap pause
        try:
            entries, state = await self._replay_entries(after_seq)
            state = await self._seed_state_mode(state)
            state = await self._seed_state_profile(state)
            await connection.send_replay_frame(Frame.create(
                "snapshot",
                snapshot_payload(state),
                session_id=self.session_id,
                seq=state.last_seq,
                replay=True,
            ))
            for event, frames in entries:
                if mode == "events":
                    if event.type.endswith(".delta"):
                        continue  # §6.4: ephemeral deltas are never replayed
                    replay = Frame.create(
                        "event", event.to_dict(), session_id=self.session_id,
                        seq=event.seq, replay=True,
                    )
                    if subscription.accepts(replay):
                        await connection.send_replay_frame(replay)
                    continue
                for ordinal, projected in enumerate(frames):
                    if projected.ephemeral:
                        continue  # §6.4: no delta replay
                    replay = Frame.create(
                        projected.name, projected.payload,
                        session_id=self.session_id, seq=event.seq,
                        ephemeral=False, replay=True, ordinal=ordinal,
                    )
                    if subscription.accepts(replay):
                        await connection.send_replay_frame(replay)

            cutoff = state.last_seq
            delivered_upto = cutoff
            # Keep buffering live frames while the catch-up backlog is flushed:
            # a paced send yields to the pump, and a direct send would let a
            # newer frame overtake the older pending ones.
            while subscription.pending:
                seq, frame = subscription.pending.popleft()
                if seq is None or seq > cutoff:
                    await connection.send_replay_frame(frame)
                    if seq is not None:
                        delivered_upto = max(delivered_upto, seq)
            subscription.catchup = False
            if subscription.overflowed:
                # Live frames arrived faster than the replay could flush; tell
                # the client where to resume instead of silently losing finals.
                to_seq = max(delivered_upto, self._state.last_seq)
                connection.send_frame(Frame.create(
                    "gap",
                    {"from_seq": delivered_upto + 1, "to_seq": to_seq},
                    session_id=self.session_id, seq=to_seq,
                ))
                connection.pause_session(self.session_id)
        except Exception:
            self._subscribers.pop(connection.id, None)
            raise
        return {
            "subscribed": True,
            "mode": mode,
            "after_seq": after_seq,
            "snapshot_seq": state.last_seq,
        }

    async def _replay_entries(self, after_seq: int):
        """Project the WAL from the beginning and return entries after a cursor.

        Replaying the prefix is what makes the snapshot (usage, pending
        approvals, phase) exact; the ring is only a live diagnostic cache.
        """
        state = ProjectorState()
        entries: list = []
        for event in await self.host.replay(self.session_id):
            frames, state = project(event, state)
            if event.seq > after_seq:
                entries.append((event, tuple(frames)))
        return entries, state

    # -- history / artifacts ---------------------------------------------
    async def _history(self, cmd: Command, connection: "ClientConnection") -> dict:
        after_seq = int(cmd.args.get("after_seq") or 0)
        page_size = 100
        max_bytes = 1_048_576
        if self.history_settings is not None:
            page_size = max(1, int(self.history_settings.page_size))
            max_bytes = max(1, int(self.history_settings.max_page_bytes))
        if self.limits is not None:
            # Leave room for the envelope and the embedded snapshot.
            max_bytes = min(
                max_bytes, max(1024, int(self.limits.max_frame_bytes) - 8192)
            )
        limit = min(max(1, int(cmd.args.get("limit") or page_size)), page_size)
        mode = cmd.args.get("mode", "view")

        state = ProjectorState()
        page: list[Frame] = []
        size = 0
        next_seq = after_seq
        has_more = False
        included = 0

        for event in await self.host.replay(self.session_id):
            frames, state = project(event, state)
            if event.seq <= after_seq:
                continue
            if included >= limit:
                has_more = True
                break
            batch: list[Frame] = []
            if mode == "events":
                if event.type.endswith(".delta"):
                    next_seq = event.seq  # never replay ephemeral deltas (§6.4)
                    continue
                batch.append(Frame.create(
                    "event", event.to_dict(), session_id=self.session_id,
                    seq=event.seq, replay=True,
                ))
            else:
                durable = [
                    (ordinal, projected)
                    for ordinal, projected in enumerate(frames)
                    if not projected.ephemeral
                ]
                if not durable:
                    next_seq = event.seq  # no durable view for this event
                    continue
                for ordinal, projected in durable:
                    batch.append(Frame.create(
                        projected.name, projected.payload,
                        session_id=self.session_id, seq=event.seq,
                        ephemeral=False, replay=True, ordinal=ordinal,
                    ))
            batch_size = sum(len(frame.frame) + len(str(frame.payload)) for frame in batch)
            if page and size + batch_size > max_bytes:
                has_more = True
                break
            page.extend(batch)
            size += batch_size
            next_seq = event.seq
            included += 1

        state = await self._seed_state_mode(state)
        state = await self._seed_state_profile(state)
        payload = {
            "after_seq": after_seq,
            "next_seq": next_seq,
            "has_more": has_more,
            "mode": mode,
            "snapshot": snapshot_payload(state),
            "frames": [frame.to_dict() for frame in page],
        }
        connection.send_frame(Frame.create(
            "history.page", payload, session_id=self.session_id,
            seq=next_seq if next_seq else None, replay=True,
        ))
        return {
            "after_seq": after_seq,
            "next_seq": next_seq,
            "has_more": has_more,
            "count": included,
            "mode": mode,
        }

    async def _artifact(self, cmd: Command, connection: "ClientConnection") -> dict:
        ref = cmd.args["ref"]
        if ref not in self._artifact_refs:
            raise GatewayError(
                E_UNKNOWN_REF,
                "artifact ref was not produced by this session",
                location=LOCATION_SESSION,
                context={"ref": ref},
            )
        offset = int(cmd.args.get("offset") or 0)
        limit = min(max(1, int(cmd.args.get("limit") or 65_536)), 1_048_576)
        if self.limits is not None:
            # base64 expands by 4/3; keep the resulting frame under the limit.
            limit = min(
                limit,
                max(1024, int(self.limits.max_frame_bytes) * 3 // 4 - 4096),
            )
        artifacts = getattr(self.host.storage, "artifacts", None)
        if artifacts is None:  # pragma: no cover - host always supplies one
            raise GatewayError(E_INTERNAL, "no artifact store configured",
                               location=LOCATION_SESSION)
        data = await artifacts.get(ref[len("art:"):])
        chunk = data[offset: offset + limit]
        eof = offset + len(chunk) >= len(data)
        connection.send_frame(Frame.create(
            "artifact.chunk",
            {
                "ref": ref,
                "offset": offset,
                "limit": limit,
                "size": len(data),
                "encoding": "base64",
                "data": base64.b64encode(chunk).decode("ascii"),
                "eof": eof,
            },
            session_id=self.session_id,
        ))
        return {
            "ref": ref,
            "offset": offset,
            "size": len(data),
            "chunk_bytes": len(chunk),
            "eof": eof,
        }

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _log(self, record: dict) -> None:
        emit = getattr(self.bus, "emit_log", None)
        if emit is not None:
            emit(record)

    async def _publish(self, event: Event) -> Optional[Event]:
        try:
            return await self.bus.publish(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - report as a command error
            raise GatewayError(
                E_INTERNAL, f"publish failed: {type(exc).__name__}: {exc}",
                location=LOCATION_SESSION, exc=exc,
            ) from exc

    def _invalidate_approvals(self) -> None:
        """Close the interrupt/decision race before the event is dispatched.

        ``user.interrupt`` is a fact published asynchronously; the reducer's
        ``tool.cancel.requested`` reaches the gate only later.  Marking the
        current approvals as decided synchronously means a ``approval.decide``
        arriving in that window gets ``E_APPROVAL_GONE`` (§A.4), and the gate is
        cleared immediately so a decision can never resume a cancelled call.
        """
        for call_id in self._state.pending_approval_ids:
            self._decided[call_id] = "cancelled"
            while len(self._decided) > 256:
                self._decided.popitem(last=False)
        self.host.approvals.cancel(session_id=self.session_id)

    def _remember(self, client_message_id: str, record: dict) -> None:
        self._idempotency[client_message_id] = dict(record)
        self._idempotency.move_to_end(client_message_id)
        while len(self._idempotency) > DEFAULT_IDEMPOTENCY_SIZE:
            self._idempotency.popitem(last=False)

    def _remember_committed_message(self, event: Event) -> None:
        if event.type != "user.message":
            return
        client_message_id = event.payload.get("client_message_id")
        if not client_message_id:
            return
        existing = self._idempotency.get(client_message_id)
        if existing is not None and existing.get("event_id"):
            return
        self._remember(client_message_id, {
            "client_message_id": client_message_id,
            "event_id": event.id,
            "seq": event.seq,
            "queued": False,
        })

    def _collect_refs(self, event: Event) -> None:
        stack = [event.payload]
        while stack:
            value = stack.pop()
            if isinstance(value, str):
                if value.startswith("art:"):
                    self._artifact_refs.add(value)
            elif isinstance(value, dict):
                stack.extend(value.values())
            elif isinstance(value, (list, tuple)):
                stack.extend(value)


def _compaction_context(policy, state, summary_profile: str) -> dict:
    """Read-only policy/terminal block embedded in ``session.context``."""
    enabled = bool(policy is not None and getattr(policy, "enabled", False))
    records = [
        record for record in getattr(state, "compactions", ())
        if isinstance(record, dict)
    ]
    latest = records[-1] if records else None
    latest_block = None
    if latest is not None:
        try:
            from_index = int(latest.get("from_index", -1))
            to_index = int(latest.get("to_index", -1))
        except (TypeError, ValueError):
            from_index = to_index = -1
        latest_block = {
            "request_id": latest.get("request_id"),
            "from_index": from_index,
            "to_index": to_index,
            "reason": latest.get("reason"),
            "message_count": (
                to_index - from_index if 0 <= from_index < to_index else None
            ),
            "freed_tokens": latest.get("freed_tokens"),
        }
    pending = "idle"
    if getattr(state, "pending_compaction", None) is not None:
        pending = "compaction"
    elif getattr(state, "pending_reduction", None) is not None:
        pending = "reduction"
    if policy is None:
        values = {
            "window_tokens": 0,
            "trigger_tokens": 0,
            "hard_limit_tokens": 0,
            "compact_to_tokens": 0,
            "keep_last_messages": 0,
            "tool_output_max_tokens": 0,
        }
    else:
        values = {
            "window_tokens": int(getattr(policy, "window_tokens", 0) or 0),
            "trigger_tokens": int(policy.trigger_tokens) if enabled else 0,
            "hard_limit_tokens": (
                int(policy.hard_limit_tokens) if enabled else 0
            ),
            "compact_to_tokens": (
                int(policy.effective_compact_to_tokens) if enabled else 0
            ),
            "keep_last_messages": (
                int(policy.effective_keep_last_messages) if enabled else 0
            ),
            "tool_output_max_tokens": int(
                getattr(policy, "tool_output_max_tokens", 0) or 0
            ),
        }
    return {
        "enabled": enabled,
        "policy": "compacting" if enabled else "passthrough",
        **values,
        "summary_profile": summary_profile or "",
        "latest": latest_block,
        "count": len(records),
        "reductions": len(getattr(state, "reductions", ()) or ()),
        "pending": pending,
    }


def _receipt(committed: Optional[Event]) -> dict:
    if committed is None:
        return {"event_id": None, "seq": None, "accepted": False}
    return {"event_id": committed.id, "seq": committed.seq, "accepted": True}


__all__ = [
    "CATCHUP_LIMIT",
    "DEFAULT_GAP_TIMEOUT",
    "DEFAULT_IDEMPOTENCY_SIZE",
    "DEFAULT_RING_SIZE",
    "QueuedInput",
    "SessionGateway",
    "Subscription",
]
