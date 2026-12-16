"""Session read model: list, history and the current context plan.

The service deliberately contains no reducer logic.  History is
``latest checkpoint + WAL tail`` replayed through :meth:`Agent.replay_state`,
which is the same projection used by recovery.
"""

from __future__ import annotations

import time
from typing import Optional, Sequence

from ..bus.artifact import NullArtifactStore, hydrate_events
from ..bus.event import uuid7
from ..runtime.agent import Agent
from ..runtime.compaction import SUMMARY_PREVIEW_BYTES, externalise_summary
from ..runtime.context import (
    CompactingContextBuilder,
    ContextBuilder,
    ContextPlan,
    ContextPolicy,
    PassthroughContextBuilder,
)
from ..runtime.recovery import assert_supported_compaction_history
from ..runtime.state.agent_state import AgentState
from .base import SessionInfo, StorageBundle


class SessionService:
    """Host-facing read API over a :class:`StorageBundle`."""

    def __init__(
        self,
        storage: StorageBundle,
        *,
        builder: Optional[ContextBuilder] = None,
        policy: Optional[ContextPolicy] = None,
    ) -> None:
        self.storage = storage
        if builder is not None:
            self.builder = builder
        elif policy is not None and policy.enabled:
            self.builder = CompactingContextBuilder()
        else:
            self.builder = PassthroughContextBuilder()
        self.policy = policy

    # -- catalogue ----------------------------------------------------------
    async def create_session(
        self,
        session_id: str,
        *,
        title: Optional[str] = None,
        workspace: Optional[str] = None,
        metadata: Optional[dict] = None,
        parent_session_id: Optional[str] = None,
        kind: str = "root",
    ) -> SessionInfo:
        current = await self.storage.catalog.get_session(session_id)
        if current is not None:
            return current
        now = time.time()
        info = SessionInfo(
            session_id=session_id,
            created_at=now,
            updated_at=now,
            title=title,
            workspace=workspace,
            metadata=dict(metadata or {}),
            parent_session_id=parent_session_id,
            kind=kind,
        )
        await self.storage.catalog.upsert_session(info)
        return info

    async def list_sessions(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        workspace: Optional[str] = None,
        include_subagents: bool = False,
        parent_session_id: Optional[str] = None,
    ) -> list[SessionInfo]:
        return await self.storage.catalog.list_sessions(
            limit=limit,
            offset=offset,
            workspace=workspace,
            include_subagents=include_subagents,
            parent_session_id=parent_session_id,
        )

    async def list_children(
        self,
        parent_session_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[SessionInfo]:
        return await self.storage.catalog.list_children(
            parent_session_id, limit=limit, offset=offset
        )

    async def get_session(self, session_id: str) -> Optional[SessionInfo]:
        return await self.storage.catalog.get_session(session_id)

    async def delete_session(self, session_id: str) -> None:
        await self.storage.catalog.delete_session(session_id)
        if self.storage.checkpointer is not self.storage.catalog:
            remove = getattr(self.storage.checkpointer, "delete_session", None)
            if remove is not None:
                result = remove(session_id)
                if hasattr(result, "__await__"):
                    await result

    # -- history / context --------------------------------------------------
    async def assert_supported_state(self, session_id: str) -> None:
        """Reject a session whose checkpoint or WAL carries legacy compaction.

        This is the single support gate for read-only attach and history reads;
        it validates facts only and never creates a reducer or calls a model.
        """
        checkpoint = self.storage.checkpointer.latest(session_id)
        if checkpoint is not None:
            AgentState.from_dict(checkpoint.state)
        events = await self.storage.wal.replay(
            session_id=session_id,
            after_seq=checkpoint.seq if checkpoint is not None else 0,
        )
        artifacts = self.storage.artifacts
        if artifacts is None:
            artifacts = NullArtifactStore()
        events = await hydrate_events(events, artifacts)
        assert_supported_compaction_history(events, session_id=session_id)

    async def _state_at(self, session_id: str, *, include_inflight: bool) -> AgentState:
        checkpoint = self.storage.checkpointer.latest(session_id)
        if checkpoint is not None:
            state = AgentState.from_dict(checkpoint.state)
            state.last_event_seq = max(state.last_event_seq, checkpoint.seq)
        events = await self.storage.wal.replay(
            session_id=session_id,
            after_seq=checkpoint.seq if checkpoint is not None else 0,
        )
        artifacts = self.storage.artifacts
        if artifacts is None:
            artifacts = NullArtifactStore()
        events = await hydrate_events(events, artifacts)
        assert_supported_compaction_history(events, session_id=session_id)
        if checkpoint is None:
            trace_id = events[0].trace_id if events else uuid7()
            state = AgentState(session_id=session_id, trace_id=trace_id)
        if include_inflight and events:
            state = await Agent.replay_state(state, events)
        return state

    async def state_at(
        self, session_id: str, *, include_inflight: bool = True,
    ) -> AgentState:
        """Public replay/persisted state read used by read-only endpoints."""
        return await self._state_at(
            session_id, include_inflight=include_inflight,
        )

    async def compactions(
        self,
        session_id: str,
        *,
        state: Optional[AgentState] = None,
        limit: int = 20,
        offset: int = 0,
        include_summary: bool = True,
        include_inflight: bool = True,
        request_id: Optional[str] = None,
    ) -> dict:
        """Read-only compaction history with preview/artifact summary transport."""
        if state is None:
            # Records live in the checkpoint/WAL tail; always replay the tail so
            # ``include_inflight=false`` only hides the pending summary.
            state = await self._state_at(
                session_id, include_inflight=True,
            )
        records = [
            record for record in state.compactions if isinstance(record, dict)
        ]
        if request_id:
            records = [
                record for record in records
                if record.get("request_id") == request_id
            ]
        total = len(records)
        page_size = min(max(1, int(limit)), 100)
        start = max(0, int(offset))
        selected = list(reversed(records))[start:start + page_size]
        items: list[dict] = []
        for record in selected:
            try:
                from_index = int(record.get("from_index", -1))
                to_index = int(record.get("to_index", -1))
            except (TypeError, ValueError):
                from_index = to_index = -1
            item = {
                "request_id": record.get("request_id"),
                "from_index": from_index,
                "to_index": to_index,
                "message_count": (
                    to_index - from_index
                    if 0 <= from_index < to_index else None
                ),
                "reason": record.get("reason"),
                "stability": record.get("stability"),
                "tokens": record.get("tokens"),
                "range_tokens": record.get("range_tokens"),
                "checkpoint_tokens": record.get("checkpoint_tokens"),
                "freed_tokens": record.get("freed_tokens"),
                "summarizer": record.get("summarizer"),
                "fallback": bool(record.get("fallback", False)),
                "chunks": record.get("chunks"),
                "usage": record.get("usage") or {},
                "prompt_version": record.get("prompt_version"),
                "checkpoint_version": record.get("checkpoint_version"),
            }
            if include_summary:
                summary, artifact, truncated = await externalise_summary(
                    str(record.get("summary") or ""),
                    self.storage.artifacts,
                    session_id,
                    inline_limit=SUMMARY_PREVIEW_BYTES,
                )
                item.update({
                    "summary": summary,
                    "summary_artifact": artifact,
                    "summary_truncated": truncated,
                })
            items.append(item)
        inflight: dict = {}
        if include_inflight:
            if isinstance(state.pending_compaction, dict):
                pending = state.pending_compaction
                inflight["compaction"] = {
                    "request_id": pending.get("request_id"),
                    "from_index": pending.get("from_index"),
                    "to_index": pending.get("to_index"),
                    "reason": pending.get("reason"),
                }
            if isinstance(state.pending_reduction, dict):
                pending = state.pending_reduction
                inflight["reduction"] = {
                    "request_id": pending.get("request_id"),
                    "message_index": pending.get("message_index"),
                    "tool_call_id": pending.get("tool_call_id"),
                }
        return {
            "session_id": session_id,
            "total": total,
            "compactions": items,
            "inflight": inflight,
        }

    async def history(
        self, session_id: str, *, include_inflight: bool = True
    ) -> list[dict]:
        state = await self._state_at(session_id, include_inflight=include_inflight)
        return list(state.messages)

    async def context(
        self, session_id: str, *, tools: Sequence = ()
    ) -> ContextPlan:
        state = await self._state_at(session_id, include_inflight=True)
        return await self.builder.build(state, tools=tools)

    # -- lifecycle ----------------------------------------------------------
    async def restore_agent(self, bus, *, session_id: str, **kwargs) -> Agent:
        kwargs.pop("checkpointer", None)
        return await Agent.restore(
            bus, self.storage.checkpointer, session_id=session_id, **kwargs
        )


__all__ = ["SessionService"]
