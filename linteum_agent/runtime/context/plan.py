"""ContextPlan, builders and the deterministic provider view."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Optional, Protocol, Sequence

from .frame import (
    CHECKPOINT_VERSION,
    UnsupportedCheckpointVersion,
    checkpoint_text,
)
from .messages import (
    _reduction_index,
    _view_message,
    canonical_json,
    estimate_plan_tokens,
    normalise_message,
    view_message,
)


@dataclass(frozen=True)
class ContextPlan:
    """A provider-ready message sequence plus its replay digest."""

    messages: tuple
    digest: str
    tools: tuple = ()

    def to_provider_messages(self) -> list:
        return [dict(m) for m in self.messages]

    def to_dict(self) -> dict:
        return {"messages": self.to_provider_messages(), "digest": self.digest, "tools": list(self.tools)}

    def estimated_tokens(self) -> int:
        return estimate_plan_tokens(self.messages, self.tools)


class ContextBuilder(Protocol):
    async def build(self, state, *, ev=None, tools: Sequence = ()) -> ContextPlan: ...


def render_system_messages(
    system_prompt: Optional[str],
    system_blocks: Sequence[str] = (),
) -> list[dict]:
    """Render the fixed host-owned system header in provider order.

    Both the builder and the phase-3 compaction snapshot use this function so
    the snapshot's ``system`` group is byte-for-byte the header the live plan
    used (spec §9.1).
    """
    messages: list = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.extend(
        {"role": "system", "content": block}
        for block in system_blocks
        if block
    )
    return messages


class PassthroughContextBuilder:
    """Minimal builder: state messages in, provider messages + digest out.

    ``system_prompt`` is the mode body (when one is bound); ``system_blocks``
    are host-owned, already-rendered system messages (the environment block
    and the skills L0 index).  They are prepended in that order on every build
    and are therefore part of the deterministic ``context.digest``; they never
    enter ``AgentState.messages``.
    """

    def __init__(
        self,
        *,
        system_prompt: Optional[str] = None,
        system_blocks: Sequence[str] = (),
    ) -> None:
        self.system_prompt = system_prompt
        self.system_blocks = (
            (system_blocks,) if isinstance(system_blocks, str)
            else tuple(system_blocks)
        )

    async def build(self, state, *, ev=None, tools: Sequence = ()) -> ContextPlan:
        messages: list = render_system_messages(
            self.system_prompt, self.system_blocks,
        )
        messages.extend(self._normalise(m) for m in state.messages)
        tools_tuple = tuple(tools)
        digest = self.digest(tuple(messages), tools_tuple)
        return ContextPlan(tuple(messages), digest, tools_tuple)

    @staticmethod
    def _normalise(message: dict) -> dict:
        return normalise_message(message)

    @staticmethod
    def digest(messages: tuple, tools: tuple = ()) -> str:
        """Deterministic anchor (I13): same inputs -> same digest, always."""
        blob = canonical_json({"messages": list(messages), "tools": list(tools)})
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class CompactingContextBuilder(PassthroughContextBuilder):
    """Derive the provider view from messages, checkpoints and reductions.

    Compaction records are stored on the state (full source messages remain in
    the append-only history); this builder only decides what the *provider* sees.
    Rendering precedence is **compaction range > reduction record > original**
    (spec §12.1); every checkpoint is a ``user`` message so a summary never
    gains system authority.
    """

    async def build(self, state, *, ev=None, tools: Sequence = ()) -> ContextPlan:
        messages: list = render_system_messages(
            self.system_prompt, self.system_blocks,
        )
        messages.extend(self.render_prefix(state, len(state.messages)))
        tools_tuple = tuple(tools)
        digest = self.digest(tuple(messages), tools_tuple)
        return ContextPlan(tuple(messages), digest, tools_tuple)

    def view_message(self, state, index: int) -> dict:
        """Provider-safe message: compaction > reduction record > original."""
        return view_message(state, index)

    def render_prefix(self, state, upto: int) -> list[dict]:
        """Render ``state.messages[0:upto)`` through records in precedence order.

        Compaction records replace their whole range (their checkpoint message
        is emitted once and covered messages are skipped); otherwise a recorded
        reduction replaces the message content; otherwise the original message
        is normalised.  ``upto`` is typically the last compaction boundary, so
        the result is all checkpoints.
        """
        records: dict = {}
        for record in state.compactions:
            if not isinstance(record, dict):
                continue
            try:
                start = int(record["from_index"])
            except (KeyError, TypeError, ValueError):
                continue
            records[start] = record
        limit = max(0, min(int(upto), len(state.messages)))
        reductions = _reduction_index(state)
        messages: list = []
        index = 0
        while index < limit:
            record = records.get(index)
            if record is not None:
                try:
                    end = int(record["to_index"])
                except (KeyError, TypeError, ValueError):
                    end = index
                if end > index:
                    messages.append(self._checkpoint_message(record))
                    index = end
                    continue
            messages.append(_view_message(state, index, reductions))
            index += 1
        return messages

    @staticmethod
    def _checkpoint_message(record: dict) -> dict:
        """Render one compaction record as a ``user`` checkpoint (spec §12.1).

        The frame must be exactly the one ``checkpoint_estimate`` prices; the
        builder never reads the artifact store, and only the current checkpoint
        version is renderable.
        """
        version = record.get("checkpoint_version")
        if version != CHECKPOINT_VERSION:
            raise UnsupportedCheckpointVersion(version)
        return {
            "role": "user",
            "content": checkpoint_text(
                version,
                int(record.get("from_index", 0)),
                int(record.get("to_index", 0)),
                record["summary"],
            ),
        }


__all__ = [
    "CompactingContextBuilder",
    "ContextBuilder",
    "ContextPlan",
    "PassthroughContextBuilder",
    "render_system_messages",
]
