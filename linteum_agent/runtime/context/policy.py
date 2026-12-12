"""Context policy, compaction decision/selection and commit validation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence

from ..llm.canonical import estimate_tokens

from .frame import (
    CHECKPOINT_VERSION,
    PROMPT_VERSION,
    checkpoint_estimate,
    checkpoint_text,
)
from .messages import (
    _reduction_index,
    _view_message,
    digest_messages,
    estimate_message_tokens,
    normalise_message,
    range_view_tokens,
)
from .plan import ContextPlan, render_system_messages
from .range import (
    _boundary_kind,
    pair_table,
    range_balanced,
    tail_starts_with_tool,
)


# ── v2 shape gates (shared by compactor / projector / recovery) ────────────
COMPACTION_REASONS = frozenset({"pressure", "overflow", "manual", "model_switch"})
COMPACTION_STABILITIES = frozenset({"view", "range"})


def compaction_request_is_v2(payload: dict) -> bool:
    """The snapshot has the v2 anchors; no legacy record can satisfy this."""
    if not isinstance(payload, dict):
        return False
    if payload.get("stability") not in COMPACTION_STABILITIES:
        return False
    if payload.get("reason") not in COMPACTION_REASONS:
        return False
    if not isinstance(payload.get("inbox_flushed"), bool):
        return False
    if not isinstance(payload.get("range_digest"), str) or not payload["range_digest"]:
        return False
    try:
        start = int(payload.get("from_index", -1))
        end = int(payload.get("to_index", -1))
    except (TypeError, ValueError):
        return False
    return 0 <= start < end and isinstance(payload.get("messages"), list)


def compaction_applied_is_v2(payload: dict) -> bool:
    """A v2 applied terminal: request id + range anchors + stability."""
    if not isinstance(payload, dict):
        return False
    request_id = payload.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        return False
    if payload.get("stability") not in COMPACTION_STABILITIES:
        return False
    if not isinstance(payload.get("range_digest"), str) or not payload["range_digest"]:
        return False
    return True


def compaction_failed_is_v2(payload: dict) -> bool:
    """A v2 failed terminal may have an unknown range (hydrate failure), so it
    only needs request correlation + stage/code.  Old versions had no failed
    event at all."""
    if not isinstance(payload, dict):
        return False
    request_id = payload.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        return False
    return (
        isinstance(payload.get("stage"), str) and bool(payload["stage"])
        and isinstance(payload.get("code"), str) and bool(payload["code"])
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


def build_compaction_snapshot(
    state,
    plan: ContextPlan,
    selection: SelectionResult,
    decision: CompactionDecision,
    policy: ContextPolicy,
    *,
    tools: Sequence[dict],
    builder,
) -> dict:
    """Freeze one selected range into the ``context.compaction.requested`` body.

    The snapshot is pure JSON and self-contained: the summariser needs only
    these groups, never ``AgentState`` (spec §9.1 / T6).  ``messages`` keeps the
    **original** content (S15); ``range_digest`` and every price use the reduced
    view, mirroring the two later commit checks.
    """
    from_index = int(selection.from_index)
    to_index = int(selection.to_index)
    if not 0 <= from_index < to_index <= len(state.messages):
        raise ValueError("compaction range is invalid")
    messages = [
        normalise_message(message)
        for message in state.messages[from_index:to_index]
    ]
    reductions = _reduction_index(state)
    reduction_ids = [
        {"request_id": record.get("request_id", ""), "message_index": index}
        for index, record in sorted(reductions.items())
        # ``[from, n)`` is exactly the live view: earlier records are hidden by
        # a checkpoint and later indices cannot exist.
        if from_index <= index < len(state.messages)
    ]
    system_prompt = getattr(builder, "system_prompt", None)
    system_blocks = getattr(builder, "system_blocks", ())
    return {
        # -- transaction and audit --
        "from_index": from_index,
        "to_index": to_index,
        "source_digest": plan.digest,
        "range_digest": digest_messages(messages),
        "reason": decision.reason,
        "stability": "range" if decision.reason == "manual" else "view",
        "target_tokens": policy.max_summary_tokens,
        "range_tokens": selection.range_tokens,
        "tail_tokens": selection.tail_tokens,
        "checkpoint_estimate": checkpoint_estimate(
            policy.max_summary_tokens, CHECKPOINT_VERSION, from_index, to_index,
        ),
        "estimated_after": selection.estimated_after,
        "boundary_kind": selection.boundary_kind,
        "reduction_ids": reduction_ids,
        "estimated_tokens": decision.estimated_tokens,
        "trigger_tokens": decision.trigger_tokens,
        "hard_limit_tokens": decision.hard_limit_tokens,
        "window_tokens": decision.window_tokens,
        "prompt_version": PROMPT_VERSION,
        "checkpoint_version": CHECKPOINT_VERSION,
        # -- immutable summary input --
        "system": render_system_messages(system_prompt, system_blocks),
        "prefix": builder.render_prefix(state, from_index),
        "messages": messages,
        "tools": [dict(tool) for tool in tools],
    }

# ── commit validation (spec §6.5 / §11.1) ──────────────────────────────────
@dataclass(frozen=True, slots=True)
class CommitCheck:
    """The pure live/replay result of validating one ``applied`` candidate."""

    ok: bool
    code: str = ""
    message: str = ""
    duplicate: bool = False


def validate_compaction_commit(
    state,
    payload: dict,
    *,
    builder,
    tools: Sequence[dict],
    pending: Optional[dict],
    checkpoint_version: Optional[str],
) -> CommitCheck:
    """Validate an ``applied`` candidate without touching state or the WAL.

    Live and replay call this same function: ``pending`` supplies the frozen
    lock values live, while replay passes ``None`` and uses the payload's own
    digests.  The builder is only used synchronously (``render_prefix`` /
    ``digest``), so the validator remains pure and replay-safe.
    """
    try:
        return _validate_compaction_commit(
            state, payload, builder=builder, tools=tools,
            pending=pending, checkpoint_version=checkpoint_version,
        )
    except Exception as exc:  # noqa: BLE001 - malformed candidates are data
        return CommitCheck(
            False,
            "E_CONTEXT_COMPACTION_INVALID",
            f"commit check failed: {exc}",
        )


def _validate_compaction_commit(
    state,
    payload: dict,
    *,
    builder,
    tools: Sequence[dict],
    pending: Optional[dict],
    checkpoint_version: Optional[str],
) -> CommitCheck:
    messages = state.messages
    try:
        start = int(payload.get("from_index", -1))
        end = int(payload.get("to_index", -1))
    except (TypeError, ValueError):
        return CommitCheck(False, "E_CONTEXT_COMPACTION_INVALID", "range is not numeric")
    if not 0 <= start < end <= len(messages):
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID",
            f"range [{start},{end}) is invalid",
        )
    request_id = payload.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID", "request_id is required",
        )
    if checkpoint_version != CHECKPOINT_VERSION:
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID",
            "checkpoint_version is required and must be current",
        )
    if payload.get("prompt_version") != PROMPT_VERSION:
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID",
            "prompt_version is required and must be current",
        )

    # Idempotency: the same transaction or the same range is already recorded.
    for record in state.compactions:
        if not isinstance(record, dict):
            continue
        if record.get("request_id") == request_id:
            return CommitCheck(True, duplicate=True)
        try:
            if int(record.get("from_index", -1)) == start \
                    and int(record.get("to_index", -1)) == end:
                return CommitCheck(True, duplicate=True)
        except (TypeError, ValueError):
            continue

    last_to = 0
    for record in state.compactions:
        if not isinstance(record, dict):
            continue
        try:
            last_to = int(record.get("to_index", last_to))
        except (TypeError, ValueError):
            continue
    if start != last_to:
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID",
            f"range starts at {start}, expected {last_to}",
        )

    if pending is not None:
        if request_id != pending.get("request_id"):
            return CommitCheck(
                False, "E_CONTEXT_COMPACTION_INVALID",
                "terminal belongs to another transaction",
            )
        if (
            start != pending.get("from_index")
            or end != pending.get("to_index")
            or payload.get("source_digest") != pending.get("source_digest")
            or payload.get("range_digest") != pending.get("range_digest")
            or payload.get("reason") != pending.get("reason")
            or payload.get("stability") != pending.get("stability")
        ):
            return CommitCheck(
                False, "E_CONTEXT_COMPACTION_INVALID",
                "terminal does not match the frozen lock",
            )

    pairs = pair_table(messages)
    if pairs is None:
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID",
            "tool-call pairing is malformed",
        )
    if not range_balanced(messages, start, end, pairs):
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID",
            "range splits a tool call pair",
        )
    if tail_starts_with_tool(messages, end):
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID",
            "range tail starts with a tool result",
        )
    if any(
        isinstance(message, dict) and message.get("role") == "system"
        for message in messages[start:end]
    ):
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID",
            "range crosses a system message",
        )

    stability = payload.get("stability")
    if stability not in ("view", "range"):
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID",
            "stability must be 'view' or 'range'",
        )
    source_digest = payload.get("source_digest")
    if not isinstance(source_digest, str) or not source_digest:
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID", "source_digest is invalid",
        )
    if stability == "view":
        system = render_system_messages(
            getattr(builder, "system_prompt", None),
            getattr(builder, "system_blocks", ()),
        )
        view = list(system) + list(
            builder.render_prefix(state, len(messages))
        )
        current_digest = builder.digest(tuple(view), tuple(tools))
        if current_digest != source_digest:
            return CommitCheck(
                False, "E_CONTEXT_COMPACTION_STALE",
                "current view digest changed since the transaction started",
            )
    else:
        range_digest = payload.get("range_digest")
        if not isinstance(range_digest, str) or not range_digest:
            return CommitCheck(
                False, "E_CONTEXT_COMPACTION_INVALID",
                "range_digest is invalid",
            )
        current_range_digest = digest_messages([
            normalise_message(message) for message in messages[start:end]
        ])
        if current_range_digest != range_digest:
            return CommitCheck(
                False, "E_CONTEXT_COMPACTION_STALE",
                "range digest changed since the transaction started",
            )

    summary = payload.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID",
            "summary must be non-empty text",
        )
    try:
        tokens = int(payload.get("tokens", -1))
        range_tokens = int(payload.get("range_tokens", -1))
        checkpoint_tokens = int(payload.get("checkpoint_tokens", -1))
        freed_tokens = int(payload.get("freed_tokens", -1))
    except (TypeError, ValueError):
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID", "token prices are invalid",
        )
    expected_tokens = estimate_tokens(summary)
    if tokens != expected_tokens:
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID",
            f"summary tokens {tokens} != estimated {expected_tokens}",
        )
    version = checkpoint_version
    expected_checkpoint = estimate_tokens(
        checkpoint_text(version, start, end, summary)
    )
    if checkpoint_tokens != expected_checkpoint:
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID",
            "checkpoint_tokens does not match the rendered checkpoint",
        )
    if stability == "range":
        current_range_tokens = range_view_tokens(state, start, end)
        if checkpoint_tokens >= current_range_tokens:
            return CommitCheck(
                False, "E_CONTEXT_COMPACTION_TOO_LARGE",
                "checkpoint is not strictly smaller than the current range view",
            )
    if checkpoint_tokens >= range_tokens:
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_TOO_LARGE",
            "checkpoint is not strictly smaller than the frozen range view",
        )
    if freed_tokens != range_tokens - checkpoint_tokens:
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID",
            "freed_tokens does not match range_tokens - checkpoint_tokens",
        )
    if freed_tokens <= 0:
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_TOO_LARGE",
            "compaction frees no tokens",
        )

    # Audit fields: the record contract (spec §6.7 / K12) must hold after the
    # commit, so reject a candidate that cannot produce a valid v2 record.
    if not isinstance(payload.get("summarizer"), str) \
            or not payload.get("summarizer"):
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID", "summarizer is required",
        )
    try:
        chunks = int(payload.get("chunks", 0))
    except (TypeError, ValueError):
        chunks = 0
    if chunks < 1:
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID", "chunks must be >= 1",
        )
    usage = payload.get("usage", {})
    if not isinstance(usage, dict) or any(
        key not in ("input_tokens", "output_tokens", "cache_read_tokens")
        or isinstance(value, bool)
        or not isinstance(value, (int, float))
        for key, value in usage.items()
    ):
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID",
            "usage must be canonical numeric fields",
        )
    if "fallback" in payload and not isinstance(payload["fallback"], bool):
        return CommitCheck(
            False, "E_CONTEXT_COMPACTION_INVALID", "fallback must be a bool",
        )
    return CommitCheck(True)

__all__ = [
    "COMPACTION_REASONS",
    "COMPACTION_STABILITIES",
    "OUTPUT_RESERVE_OVERHEAD",
    "CommitCheck",
    "CompactionDecision",
    "ContextPolicy",
    "SelectionResult",
    "build_compaction_snapshot",
    "compaction_applied_is_v2",
    "compaction_failed_is_v2",
    "compaction_request_is_v2",
    "decide",
    "resolve_output_reserve",
    "resolve_window_tokens",
    "select_range",
    "validate_compaction_commit",
]
