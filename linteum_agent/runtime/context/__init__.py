"""Context subsystem.

The public surface is identical to the former ``runtime/context.py`` module, so
internal callers can keep importing from ``linteum_agent.runtime.context``.
"""

from ..llm.canonical import IMAGE_TOKEN_ESTIMATE, estimate_image_tokens, estimate_tokens
from .frame import (
    CHECKPOINT_FRAMES,
    CHECKPOINT_VERSION,
    PROMPT_VERSION,
    UnsupportedCheckpointVersion,
    checkpoint_estimate,
    checkpoint_overhead,
    checkpoint_text,
)
from .history import (
    LegacyCompactionHistoryError,
    assert_supported_compaction_history,
)
from .messages import (
    canonical_json,
    content_hash,
    digest_messages,
    estimate_content_tokens,
    estimate_message_tokens,
    estimate_messages_tokens,
    estimate_plan_tokens,
    estimate_tools_tokens,
    normalise_message,
    range_view_tokens,
    view_message,
)
from .plan import (
    CompactingContextBuilder,
    ContextBuilder,
    ContextPlan,
    PassthroughContextBuilder,
    render_system_messages,
)
from .policy import (
    COMPACTION_REASONS,
    COMPACTION_STABILITIES,
    OUTPUT_RESERVE_OVERHEAD,
    CommitCheck,
    CompactionDecision,
    ContextPolicy,
    SelectionResult,
    build_compaction_snapshot,
    compaction_applied,
    compaction_failed,
    compaction_request,
    decide,
    resolve_output_reserve,
    resolve_window_tokens,
    select_range,
    validate_compaction_commit,
)
from .range import pair_table, range_balanced, tail_starts_with_tool

__all__ = [
    "CHECKPOINT_FRAMES",
    "IMAGE_TOKEN_ESTIMATE",
    "CHECKPOINT_VERSION",
    "COMPACTION_REASONS",
    "COMPACTION_STABILITIES",
    "OUTPUT_RESERVE_OVERHEAD",
    "PROMPT_VERSION",
    "CommitCheck",
    "CompactionDecision",
    "CompactingContextBuilder",
    "ContextBuilder",
    "ContextPlan",
    "ContextPolicy",
    "LegacyCompactionHistoryError",
    "PassthroughContextBuilder",
    "SelectionResult",
    "UnsupportedCheckpointVersion",
    "assert_supported_compaction_history",
    "build_compaction_snapshot",
    "canonical_json",
    "checkpoint_estimate",
    "checkpoint_overhead",
    "checkpoint_text",
    "compaction_applied",
    "compaction_failed",
    "compaction_request",
    "content_hash",
    "decide",
    "digest_messages",
    "estimate_content_tokens",
    "estimate_image_tokens",
    "estimate_message_tokens",
    "estimate_messages_tokens",
    "estimate_plan_tokens",
    "estimate_tokens",
    "estimate_tools_tokens",
    "normalise_message",
    "pair_table",
    "range_balanced",
    "range_view_tokens",
    "render_system_messages",
    "resolve_output_reserve",
    "resolve_window_tokens",
    "select_range",
    "tail_starts_with_tool",
    "validate_compaction_commit",
    "view_message",
]
