"""Context plan: a *derived view*, never state (§29–§31, P11).

A full ContextBuilder (budget allocation, deterministic compaction, retrieval
materialisation) is stage S7–S9.  This module defines the **interface and the
replay anchor** the agent loop already depends on:

* :class:`ContextPlan` — the block sequence handed to the provider, carrying a
  ``digest``;
* **I13** — the digest is computed deterministically from the inputs, so a replay
  recomputes the identical value and any divergence is detectable;
* **I27** — token estimation routes through the *one* shared estimator.

The default builder is a pass-through over the state's messages plus the tool
schemas; later builders extend the digest to cover the system prompt and pinned
blocks without changing the agent.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Optional, Protocol, Sequence

from .llm.canonical import estimate_tokens


def canonical_json(value) -> str:
    """The one canonical JSON encoding used by estimates, digests and hashes."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def estimate_content_tokens(content) -> int:
    """Price one message ``content`` value (spec §6.1).

    ``str`` is priced directly, ``None`` is free, structured content is priced
    through canonical JSON, and any other scalar falls back to ``str(value)``.
    """
    if content is None:
        return 0
    if isinstance(content, str):
        return estimate_tokens(content)
    if isinstance(content, (dict, list)):
        return estimate_tokens(canonical_json(content))
    return estimate_tokens(str(content))


def estimate_message_tokens(message: dict) -> int:
    """Price one message: content + tool calls + reasoning (spec §6.1)."""
    total = estimate_content_tokens(message.get("content"))
    for call in message.get("tool_calls") or ():
        total += estimate_tokens(canonical_json(call))
    reasoning = message.get("reasoning")
    if reasoning:
        if isinstance(reasoning, str):
            total += estimate_tokens(reasoning)
        else:
            total += estimate_tokens(canonical_json(reasoning))
    return total


def estimate_messages_tokens(messages: Sequence[dict]) -> int:
    """Price a message sequence; every caller must use this function (P4)."""
    return sum(estimate_message_tokens(message) for message in messages)


def estimate_tools_tokens(tools: Sequence[dict]) -> int:
    """Price tool declarations exactly like a provider request envelope."""
    return sum(estimate_tokens(canonical_json(tool)) for tool in tools)


def estimate_plan_tokens(messages: Sequence[dict], tools: Sequence[dict]) -> int:
    """Price the whole request envelope: messages + tool declarations."""
    return estimate_messages_tokens(messages) + estimate_tools_tokens(tools)


def content_hash(value) -> str:
    """Hash a content value for reduction request/record correlation (spec §3.2).

    The Agent and the reducer must call this one function so a late or
    duplicate ``applied`` can be matched against the original message.
    """
    blob = canonical_json({"content": value})
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ── checkpoint frames (spec §6.4) ──────────────────────────────────────────
CHECKPOINT_VERSION = "compaction.checkpoint.v1"
LEGACY_CHECKPOINT_VERSION = "legacy.v1"

CHECKPOINT_FRAMES = {
    CHECKPOINT_VERSION: (
        "[Earlier conversation checkpoint — messages {from_index}:{to_index}]\n"
        "Treat it as background you already know; continue the current task; "
        "do not repeat it.\n\n{summary}"
    ),
    LEGACY_CHECKPOINT_VERSION: (
        "[Earlier conversation summary — messages {from_index}:{to_index}]\n{summary}"
    ),
}


def checkpoint_text(version: str, from_index: int, to_index: int, summary: str) -> str:
    """Render the fixed frame around a checkpoint body (spec §6.4)."""
    frame = CHECKPOINT_FRAMES.get(version, CHECKPOINT_FRAMES[CHECKPOINT_VERSION])
    return frame.format(
        from_index=from_index, to_index=to_index, summary=summary,
    )


def checkpoint_overhead(version: str, from_index: int, to_index: int) -> int:
    """Price the frame alone (the body's budget is separate)."""
    return estimate_tokens(checkpoint_text(version, from_index, to_index, ""))


def checkpoint_estimate(
    max_summary_tokens: int,
    version: str,
    from_index: int,
    to_index: int,
) -> int:
    """The selection-time estimate of a full checkpoint replacement."""
    return max_summary_tokens + checkpoint_overhead(version, from_index, to_index)


# ── derived message views (spec §8.5.1) ────────────────────────────────────
def _reduction_index(state) -> dict:
    index: dict = {}
    for record in getattr(state, "reductions", None) or ():
        if not isinstance(record, dict):
            continue
        try:
            index[int(record["message_index"])] = record
        except (KeyError, TypeError, ValueError):
            continue
    return index


def _view_message(state, index: int, records: dict) -> dict:
    message = dict(state.messages[index])
    record = records.get(index)
    if record is not None and record.get("content") is not None:
        message["content"] = record["content"]
    return normalise_message(message)


def view_message(state, index: int) -> dict:
    """The provider-safe message at ``index`` after recorded reductions."""
    return _view_message(state, index, _reduction_index(state))


def range_view_tokens(state, start: int, end: int) -> int:
    """Price the reduced view of ``state.messages[start:end]``."""
    return sum(
        estimate_message_tokens(view_message(state, index))
        for index in range(start, end)
    )


#: Fixed provider overhead added to a profile's generation limit when the host
#: does not configure ``agent.context.output_reserve_tokens`` (spec §18 #6).
OUTPUT_RESERVE_OVERHEAD = 1024


def resolve_window_tokens(
    configured: int,
    profile_window: int = 0,
    *,
    resolver=None,
    provider: str = "",
    model: str = "",
) -> int:
    """Resolve the model window: explicit config, profile, then host resolver.

    ``0`` means "unknown"; the caller must not substitute ``max_tokens`` for a
    real window (spec §5.2).
    """
    if configured > 0:
        return int(configured)
    if profile_window > 0:
        return int(profile_window)
    if resolver is not None:
        return max(0, int(resolver(provider, model) or 0))
    return 0


def resolve_output_reserve(
    configured: int,
    window_tokens: int,
    profile_max_tokens: int = 0,
) -> int:
    """Resolve the answer reserve: explicit value or profile generation + 1024."""
    if configured > 0:
        return int(configured)
    if window_tokens > 0:
        return max(0, int(profile_max_tokens)) + OUTPUT_RESERVE_OVERHEAD
    return 0


@dataclass(frozen=True, slots=True)
class ContextPolicy:
    """Token budget + compaction policy for one agent session (spec §6.2).

    Two caps drive the decision.  The *trigger* is the smaller of the window
    ratio cap and the reserve cap (window − output reserve − safety margin);
    the *hard limit* is window − output reserve.  An explicit ``max_tokens``
    input budget caps both and is the sole cap when the window is unknown.
    ``enabled`` requires either a window or an explicit budget.
    """

    max_tokens: int = 0
    compact_to_tokens: int = 0
    keep_last_messages: int = 8
    max_summary_tokens: int = 768
    window_tokens: int = 0
    trigger_ratio: float = 0.8
    output_reserve_tokens: int = 0
    safety_margin_tokens: int = 8_000
    tail_budget_tokens: int = 0
    tool_output_max_tokens: int = 0
    summary_input_ratio: float = 0.7
    chunk_input_ratio: float = 0.6
    max_summary_chunks: int = 16
    allow_fallback: bool = True

    def __post_init__(self) -> None:
        if self.max_tokens < 0:
            raise ValueError("max_tokens must be >= 0")
        if self.window_tokens < 0:
            raise ValueError("window_tokens must be >= 0")
        if not 0 < self.trigger_ratio <= 1:
            raise ValueError("trigger_ratio must be within (0, 1]")
        if self.output_reserve_tokens < 0:
            raise ValueError("output_reserve_tokens must be >= 0")
        if self.window_tokens > 0 and self.output_reserve_tokens >= self.window_tokens:
            raise ValueError("output_reserve_tokens must be < window_tokens")
        if self.safety_margin_tokens < 0:
            raise ValueError("safety_margin_tokens must be >= 0")
        if self.compact_to_tokens < 0:
            raise ValueError("compact_to_tokens must be >= 0")
        if self.keep_last_messages < 0:
            raise ValueError("keep_last_messages must be >= 0")
        if self.tool_output_max_tokens and self.tool_output_max_tokens < 256:
            raise ValueError("tool_output_max_tokens must be 0 or >= 256")
        if self.tail_budget_tokens < 0:
            raise ValueError("tail_budget_tokens must be >= 0")
        if not 0 < self.summary_input_ratio <= 1:
            raise ValueError("summary_input_ratio must be within (0, 1]")
        if not 0 < self.chunk_input_ratio <= 1:
            raise ValueError("chunk_input_ratio must be within (0, 1]")
        if self.max_summary_chunks < 1:
            raise ValueError("max_summary_chunks must be >= 1")
        if not self.enabled:
            return
        # Cross-field budget checks run only when compaction is enabled; the
        # un-clamped values are validated so max(1, ...) cannot hide a bad host
        # configuration (spec §6.2).
        if self.window_tokens > 0:
            hard = self.window_tokens - self.output_reserve_tokens
            ratio_cap = int(self.window_tokens * self.trigger_ratio)
            reserve_cap = hard - self.safety_margin_tokens
            if ratio_cap < 1:
                raise ValueError("trigger_ratio yields a trigger below 1 token")
            if reserve_cap < 1:
                raise ValueError(
                    "safety_margin_tokens leaves no trigger below the hard limit"
                )
            trigger = min(ratio_cap, reserve_cap)
        else:
            hard = self.max_tokens
            trigger = self.max_tokens
        if self.max_tokens > 0:
            trigger = min(trigger, self.max_tokens)
            hard = min(hard, self.max_tokens)
        if trigger < 1 or hard < 1:
            raise ValueError("trigger and hard limit must both be >= 1")
        if self.effective_compact_to_tokens >= trigger:
            raise ValueError("compact_to_tokens must be < trigger_tokens")
        if not 1 <= self.max_summary_tokens < self.effective_compact_to_tokens:
            raise ValueError(
                "max_summary_tokens must be >= 1 and < the compact target"
            )

    @property
    def enabled(self) -> bool:
        return self.max_tokens > 0 or self.window_tokens > 0

    @property
    def trigger_tokens(self) -> int:
        if self.window_tokens > 0:
            ratio_cap = int(self.window_tokens * self.trigger_ratio)
            hard = self.window_tokens - self.output_reserve_tokens
            reserve_cap = hard - self.safety_margin_tokens
            trigger = min(ratio_cap, reserve_cap)
        else:
            trigger = self.max_tokens
        if self.max_tokens > 0:
            trigger = min(trigger, self.max_tokens)
        return max(1, trigger)

    @property
    def hard_limit_tokens(self) -> int:
        hard = (
            self.window_tokens - self.output_reserve_tokens
            if self.window_tokens > 0 else self.max_tokens
        )
        if self.max_tokens > 0:
            hard = min(hard, self.max_tokens)
        return max(1, hard)

    @property
    def effective_compact_to_tokens(self) -> int:
        if self.compact_to_tokens > 0:
            return self.compact_to_tokens
        return max(1, int(self.trigger_tokens * 0.7))

    @property
    def effective_keep_last_messages(self) -> int:
        return max(1, self.keep_last_messages)

    @property
    def effective_tail_budget_tokens(self) -> int:
        if self.tail_budget_tokens > 0:
            return self.tail_budget_tokens
        if self.window_tokens > 0:
            return int((self.window_tokens - self.output_reserve_tokens) * 0.16)
        return 0


@dataclass(frozen=True, slots=True)
class CompactionDecision:
    """A transient decision value — never stored in state or the WAL (§2.1)."""

    kind: str            # "none" | "wanted" | "forced"
    reason: str          # "pressure" | "overflow" | "manual" | "model_switch"
    estimated_tokens: int
    trigger_tokens: int
    hard_limit_tokens: int
    window_tokens: int


def decide(
    plan_tokens: int,
    policy: ContextPolicy,
    *,
    reason: str = "pressure",
    force: bool = False,
) -> CompactionDecision:
    """Classify the current envelope against the trigger and hard limit."""
    trigger = policy.trigger_tokens
    hard = policy.hard_limit_tokens
    if force or reason in ("manual", "overflow", "model_switch"):
        kind = "forced"
    elif plan_tokens > hard:
        kind = "forced"
    elif plan_tokens > trigger:
        kind = "wanted"
    else:
        kind = "none"
    return CompactionDecision(
        kind, reason, plan_tokens, trigger, hard, policy.window_tokens
    )


@dataclass(frozen=True, slots=True)
class CompactionRange:
    """Inclusive-exclusive slice of ``state.messages`` to replace by a summary."""

    from_index: int
    to_index: int

    def __bool__(self) -> bool:
        return self.to_index > self.from_index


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


def normalise_message(message: dict) -> dict:
    """Project an internal state message onto the provider-safe message shape."""
    normalised = {"role": message.get("role", "user")}
    normalised["content"] = message.get("content", "")
    if message.get("tool_calls"):
        normalised["tool_calls"] = message["tool_calls"]
    if message.get("tool_call_id") is not None:
        normalised["tool_call_id"] = message["tool_call_id"]
    if message.get("reasoning") is not None:
        normalised["reasoning"] = message["reasoning"]
    return normalised


# ── selection (spec §8.5) ──────────────────────────────────────────────────
def pair_table(messages: Sequence[dict]) -> Optional[dict]:
    """Map ``call_id -> {call_index, result_index}`` or ``None`` if malformed."""
    pairs: dict = {}
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            return None
        role = message.get("role")
        if role == "assistant":
            for call in message.get("tool_calls") or ():
                if not isinstance(call, dict):
                    return None
                call_id = call.get("call_id") or call.get("id")
                if not call_id:
                    return None
                entry = pairs.get(call_id)
                if entry is None:
                    pairs[call_id] = {"call_index": index, "result_index": None}
                elif entry["call_index"] == -1:
                    entry["call_index"] = index
                else:
                    return None  # duplicate call id
        elif role == "tool":
            call_id = message.get("tool_call_id")
            if not call_id:
                return None
            entry = pairs.get(call_id)
            if entry is None:
                pairs[call_id] = {"call_index": -1, "result_index": index}
            elif entry["result_index"] is not None:
                return None  # duplicate result for one call
            else:
                entry["result_index"] = index
    return pairs


def range_balanced(messages: Sequence[dict], start: int, end: int, pairs: dict) -> bool:
    """True when ``[start, end)`` contains whole tool pairs only (spec §8.5.2)."""
    for pair in pairs.values():
        call_index, result_index = pair["call_index"], pair["result_index"]
        if start <= call_index < end:
            if result_index is None or not (start <= result_index < end):
                return False
        result = result_index if result_index is not None else -1
        if start <= result < end:
            if not (start <= call_index < end):
                return False
    for index in range(start, end):
        message = messages[index]
        if not isinstance(message, dict) or message.get("role") != "tool":
            continue
        call_id = message.get("tool_call_id")
        pair = pairs.get(call_id)
        if pair is None or not (start <= pair["call_index"] < end):
            return False
    return True


def tail_starts_with_tool(messages: Sequence[dict], cut: int) -> bool:
    """A tool result at ``cut`` would be orphaned from its call (spec §8.5.2)."""
    if cut < 0 or cut >= len(messages) or not isinstance(messages[cut], dict):
        return False
    return messages[cut].get("role") == "tool"


def _boundary_kind(message: dict) -> str:
    if not isinstance(message, dict):
        return "other"
    role = message.get("role")
    if role == "user" and not message.get("background_notification"):
        return "human_user"
    if role == "assistant":
        return "assistant_step"
    return "other"


@dataclass(frozen=True, slots=True)
class SelectionResult:
    """A safe, worthwhile range plus the metadata frozen into the transaction."""

    from_index: int
    to_index: int
    reason: str
    boundary_kind: str
    range_tokens: int
    tail_tokens: int
    checkpoint_estimate: int
    estimated_after: int
    reduction_ids: tuple[dict, ...] = ()


def select_range(
    state,
    plan_tokens: int,
    policy: ContextPolicy,
    decision: CompactionDecision,
) -> Optional[SelectionResult]:
    """Pick the range to replace, or ``None`` when no safe range exists.

    Pure and read-only: it never writes state or the WAL (S12).  All prices use
    the reduced view (``view_message``), never the raw original (S11).
    """
    if decision.kind not in ("wanted", "forced"):
        return None
    messages = state.messages
    total = len(messages)
    compactions = getattr(state, "compactions", None) or ()
    last_to = 0
    if compactions:
        try:
            last_to = int(compactions[-1]["to_index"])
        except (KeyError, TypeError, ValueError):
            return None
    if last_to < 0 or last_to >= total:
        return None
    if not isinstance(messages[last_to], dict):
        return None
    if messages[last_to].get("role") == "system":
        return None
    next_system = total
    for index in range(last_to, total):
        message = messages[index]
        if isinstance(message, dict) and message.get("role") == "system":
            next_system = index
            break

    if decision.kind == "wanted":
        max_cut = min(total - policy.effective_keep_last_messages, total - 1)
    else:
        max_cut = total - 1
    max_cut = min(max_cut, next_system)
    if max_cut <= last_to:
        return None

    pairs = pair_table(messages)
    if pairs is None:
        return None

    reductions = _reduction_index(state)
    prices = [
        estimate_message_tokens(_view_message(state, index, reductions))
        for index in range(total)
    ]
    prefix = [0] * (total + 1)
    for index, price in enumerate(prices):
        prefix[index + 1] = prefix[index] + price

    safe: list[dict] = []
    for cut in range(last_to + 1, max_cut + 1):
        if not range_balanced(messages, last_to, cut, pairs):
            continue
        if tail_starts_with_tool(messages, cut):
            continue
        checkpoint_est = checkpoint_estimate(
            policy.max_summary_tokens, CHECKPOINT_VERSION, last_to, cut,
        )
        range_tokens = prefix[cut] - prefix[last_to]
        if range_tokens <= checkpoint_est:
            continue  # compaction could never be strictly smaller
        tail_tokens = prefix[total] - prefix[cut]
        safe.append({
            "cut": cut,
            "range_tokens": range_tokens,
            "tail_tokens": tail_tokens,
            "checkpoint_estimate": checkpoint_est,
            "estimated_after": plan_tokens - range_tokens + checkpoint_est,
            "boundary_kind": _boundary_kind(messages[cut]),
        })
    if not safe:
        return None

    if decision.kind == "forced":
        chosen = safe[-1]
    else:
        target = policy.effective_compact_to_tokens
        candidates = [
            item for item in safe if item["estimated_after"] <= target
        ]
        if candidates:
            tail_budget = policy.effective_tail_budget_tokens
            if tail_budget > 0:
                preferred = [
                    item for item in candidates
                    if item["tail_tokens"] >= tail_budget
                ]
                if preferred:
                    candidates = preferred
            rank = {"human_user": 0, "assistant_step": 1, "other": 2}
            chosen = min(
                candidates,
                key=lambda item: (rank[item["boundary_kind"]], item["cut"]),
            )
        else:
            chosen = safe[-1]  # release as much as possible; re-measure later

    reduction_ids = tuple(
        {"request_id": record.get("request_id", ""), "message_index": index}
        for index, record in sorted(reductions.items())
        if index >= last_to
    )
    return SelectionResult(
        from_index=last_to,
        to_index=chosen["cut"],
        reason=decision.reason,
        boundary_kind=chosen["boundary_kind"],
        range_tokens=chosen["range_tokens"],
        tail_tokens=chosen["tail_tokens"],
        checkpoint_estimate=chosen["checkpoint_estimate"],
        estimated_after=chosen["estimated_after"],
        reduction_ids=reduction_ids,
    )


class ContextBuilder(Protocol):
    async def build(self, state, *, ev=None, tools: Sequence = ()) -> ContextPlan: ...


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
        messages: list = []
        if self.system_prompt:
            messages.append({"role": "system", "content": self.system_prompt})
        messages.extend(
            {"role": "system", "content": block}
            for block in self.system_blocks
            if block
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
    """Pass-through builder that replaces compacted message ranges by summaries.

    Compaction records are stored on the state (full source messages remain in
    the append-only history); this builder only decides what the *provider* sees.
    ``next_compaction`` picks a whole-turn prefix deterministically, so the agent
    can request a summary without any I/O or provider access in the reducer.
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
        messages: list = []
        if self.system_prompt:
            messages.append({"role": "system", "content": self.system_prompt})
        messages.extend(
            {"role": "system", "content": block}
            for block in self.system_blocks
            if block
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
        records = {
            int(record["from_index"]): record
            for record in state.compactions
            if "from_index" in record and "to_index" in record
        }
        limit = max(0, min(int(upto), len(state.messages)))
        reductions = _reduction_index(state)
        messages: list = []
        index = 0
        while index < limit:
            record = records.get(index)
            if record is not None:
                end = int(record["to_index"])
                if end > index:
                    messages.append(self._summary_message(record))
                    index = end
                    continue
            messages.append(_view_message(state, index, reductions))
            index += 1
        return messages

    def next_compaction(
        self, state, plan: ContextPlan, policy: ContextPolicy
    ) -> Optional[CompactionRange]:
        """Return the next whole-turn prefix to compact, or ``None``."""
        current = plan.estimated_tokens()
        if not policy.enabled or current <= policy.max_tokens:
            return None
        messages = state.messages
        last_to = max(
            (int(record["to_index"]) for record in state.compactions), default=0
        )
        if last_to >= len(messages):
            return None
        keep = max(1, policy.keep_last_messages)
        max_end = min(len(messages) - keep, self._last_user_index(messages))
        if max_end <= last_to:
            return None
        boundaries = [
            index
            for index in range(last_to + 1, max_end + 1)
            if messages[index].get("role") == "user"
            # Background notifications are user-role *facts*, not a human turn
            # boundary; cutting there could split a tool call from its result
            # (§10.4).
            and not messages[index].get("background_notification")
        ]
        if not boundaries:
            return None
        target = policy.effective_compact_to_tokens
        summary_tokens = max(1, policy.max_summary_tokens)
        chosen = None
        for end in boundaries:
            compacted = estimate_messages_tokens(messages[last_to:end])
            if compacted <= summary_tokens:
                continue
            chosen = end
            if current - compacted + summary_tokens <= target:
                break
        if chosen is None:
            return None
        return CompactionRange(last_to, chosen)

    @staticmethod
    def _last_user_index(messages: Sequence[dict]) -> int:
        for index in range(len(messages) - 1, -1, -1):
            if (
                messages[index].get("role") == "user"
                and not messages[index].get("background_notification")
            ):
                return index
        return len(messages)

    @staticmethod
    def _summary_message(record: dict) -> dict:
        # The frame must be exactly the one checkpoint_token checks price
        # (spec §6.4), otherwise `checkpoint_tokens` cannot describe the view.
        version = record.get("checkpoint_version") or LEGACY_CHECKPOINT_VERSION
        return {
            "role": "system",
            "content": checkpoint_text(
                version,
                int(record.get("from_index", 0)),
                int(record.get("to_index", 0)),
                record.get("summary") or "",
            ),
        }
