"""Event-driven context compaction: summary generation and validation.

The agent never calls a summariser.  When the derived context needs compaction
it publishes ``context.compaction.requested`` carrying an immutable snapshot;
:class:`ContextCompactor` — the only subscriber — turns that snapshot into a
candidate checkpoint and publishes ``context.compaction.applied`` or
``context.compaction.failed``.  Both are WAL facts, so replay re-applies the
recorded result instead of calling a model (spec §10 / design §5).

The summariser contract is deliberately leaf-only: it receives a
:class:`SummaryInput`, never ``AgentState``, and must not publish a
session-level ``llm.request``.  The deterministic summariser is dependency-free
and is also the default fallback; hosts can inject an LLM-backed one through
:class:`LLMSummarizer` or by implementing the protocol.
"""

from __future__ import annotations

import asyncio
import json
import math
from dataclasses import dataclass, field, replace
from typing import Awaitable, Callable, Optional, Protocol, Sequence

from ..bus.artifact import ArtifactStore, NullArtifactStore, hydrate_event
from .context import (
    CHECKPOINT_VERSION,
    PROMPT_VERSION,
    canonical_json,
    checkpoint_text,
    compaction_request,
    estimate_message_tokens,
    estimate_messages_tokens,
    estimate_tools_tokens,
    normalise_message,
    pair_table,
    range_balanced,
    tail_starts_with_tool,
)
from .errors import ErrorSource, error_info
from .llm.canonical import estimate_tokens

DEFAULT_SUMMARY_TOKENS = 768
DEFAULT_SUMMARY_INPUT_RATIO = 0.7
DEFAULT_CHUNK_INPUT_RATIO = 0.6
DEFAULT_MAX_SUMMARY_CHUNKS = 16

#: The compactor may await an LLM summarizer, so it must not live under the
#: bus' generic 5 s watchdog.  Mirror ``LLMExecutor``'s long-request budget;
#: the adapter's own profile timeout still caps one provider call.
DEFAULT_COMPACTION_HANDLER_TIMEOUT = 600.0

#: Summary transport limits (P2 §3.3 / §8.5): previews stay small, full text is
#: kept inline up to 64 KiB, and larger bodies get a ``text/markdown`` artifact.
SUMMARY_PREVIEW_BYTES = 4 * 1024
SUMMARY_INLINE_LIMIT = 64 * 1024
SUMMARY_ARTIFACT_MIME = "text/markdown"


async def externalise_summary(
    text: str, artifacts, session_id: str, *,
    inline_limit: int = SUMMARY_INLINE_LIMIT,
):
    """Return ``(preview, artifact_ref, truncated)`` for one summary body.

    The applied event keeps the full text inline (state records are the source
    of truth); clients use this helper for list/detail reads where a bounded
    preview plus a Markdown artifact is the contract.
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= inline_limit:
        return text, None, False
    preview = encoded[:SUMMARY_PREVIEW_BYTES].decode("utf-8", "ignore")
    artifact_ref = None
    if artifacts is not None and getattr(artifacts, "available", False):
        try:
            artifact = await artifacts.put(
                encoded, mime=SUMMARY_ARTIFACT_MIME, session_id=session_id,
            )
            artifact_ref = artifact.ref
        except Exception:  # noqa: BLE001 - the inline preview still renders
            artifact_ref = None
    return preview, artifact_ref, True

#: The fixed section structure requested by the current summary prompt.  It is
#: a quality target (linted as a warning), never a hard validation rule (spec
#: §10.3 / design §5.10.2).
SUMMARY_SECTIONS = (
    "Primary Request and Intent",
    "Key Technical Concepts",
    "Files and Code",
    "Errors and Fixes",
    "Pending Tasks",
    "Current Work",
    "Next Step",
    "Key Context",
)

SUMMARY_INSTRUCTIONS = {
    PROMPT_VERSION: (
        "You are writing a checkpoint that replaces the conversation range "
        "below. The checkpoint must let the assistant continue the task "
        "without re-reading the range.\n\n"
        "Output exactly these eight sections, in order:\n"
        "1. Primary Request and Intent — the user's original and evolving "
        "intent; quote key wording verbatim when it matters.\n"
        "2. Key Technical Concepts — technologies, frameworks, patterns, "
        "conventions.\n"
        "3. Files and Code — exact paths, their purpose, and the changes "
        "made.\n"
        "4. Errors and Fixes — the exact error text, the fix, and related "
        "user feedback.\n"
        "5. Pending Tasks — work explicitly requested but not finished.\n"
        "6. Current Work — what was happening at the moment of the "
        "checkpoint.\n"
        "7. Next Step — the single next action.\n"
        "8. Key Context — decisions and reasons, constraints, preferences, "
        "open questions.\n\n"
        "Fidelity rules:\n"
        "- Write in concise engineering English, regardless of the "
        "conversation language.\n"
        "- Preserve exact file paths, commands, error strings, identifiers, "
        "numbers, function signatures and syntax fragments verbatim.\n"
        "- Record user feedback and corrections faithfully.\n"
        "- Write 'None' in an empty section; do not omit a section.\n"
        "- If the range already contains an earlier checkpoint, merge it into "
        "the new checkpoint instead of copying it.\n"
        "- Do not mention the compaction process itself.\n"
        "- Output only the checkpoint text. Do not call tools and do not "
        "output images or attachments.\n"
    ),
}


class SummaryFailure(Exception):
    """A classified summary failure that the compactor turns into a terminal."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        stage: str = "summarize",
        retryable: bool = False,
        fallback_allowed: bool = True,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.stage = stage
        self.retryable = retryable
        self.fallback_allowed = fallback_allowed


@dataclass(frozen=True, slots=True)
class SummaryInput:
    """One summariser call: the snapshot groups plus the selected instruction."""

    system: tuple[dict, ...]
    prefix: tuple[dict, ...]
    messages: tuple[dict, ...]
    tools: tuple[dict, ...]
    instruction: str
    target_tokens: int
    window_tokens: int
    chunk_index: int = 0
    chunk_count: int = 1


@dataclass(frozen=True, slots=True)
class SummaryResult:
    text: str
    tokens: int
    summarizer: str = "deterministic"
    fallback: bool = False
    usage: dict = field(default_factory=dict)
    finish_reason: str = "stop"
    truncated: bool = False
    chunks: int = 1


@dataclass(frozen=True, slots=True)
class SummaryValidation:
    ok: bool
    code: str = ""
    message: str = ""


class Summarizer(Protocol):
    @property
    def window_tokens(self) -> int: ...

    async def summarize(
        self, request: SummaryInput, *, session_id: str
    ) -> SummaryResult: ...


# ── input construction (spec §10.2) ────────────────────────────────────────
def _dict_tuple(value) -> tuple[dict, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(dict(item) for item in value if isinstance(item, dict))


def build_summary_input(
    snapshot: dict,
    *,
    prompt_version: str,
    window_tokens: int,
) -> SummaryInput:
    """Turn a frozen snapshot into one summariser request (spec §10.2)."""
    instruction = SUMMARY_INSTRUCTIONS.get(prompt_version)
    if instruction is None:
        raise SummaryFailure(
            "E_CONTEXT_COMPACTION_INVALID",
            f"unknown summary prompt version: {prompt_version!r}",
            stage="validate",
            retryable=False,
            fallback_allowed=False,
        )
    try:
        target = int(snapshot.get("target_tokens") or DEFAULT_SUMMARY_TOKENS)
    except (TypeError, ValueError):
        target = DEFAULT_SUMMARY_TOKENS
    return SummaryInput(
        system=_dict_tuple(snapshot.get("system")),
        prefix=_dict_tuple(snapshot.get("prefix")),
        messages=_dict_tuple(snapshot.get("messages")),
        tools=_dict_tuple(snapshot.get("tools")),
        instruction=instruction,
        target_tokens=max(1, target),
        window_tokens=max(0, int(window_tokens or 0)),
    )


# ── validation (spec §10.3) ────────────────────────────────────────────────
def validate_summary(
    result: SummaryResult,
    request: SummaryInput,
    *,
    checkpoint_version: str,
    range_tokens: int,
    max_summary_tokens: int,
) -> SummaryValidation:
    """The three hard checks: complete, clean, strictly smaller (spec §10.3).

    ``request`` documents which input produced the result; the frame price uses
    the zero range as a stable validation estimate.  The compactor re-prices the
    actual ``from:to`` frame before publishing ``applied``.
    """
    del request  # the snapshot indices are carried by the compactor
    if result.truncated or result.finish_reason in ("length", "max_tokens"):
        return SummaryValidation(
            False,
            "E_CONTEXT_COMPACTION_TRUNCATED",
            "summary output was truncated by the provider limit",
        )
    text = result.text
    if not isinstance(text, str) or not text.strip():
        return SummaryValidation(
            False,
            "E_CONTEXT_COMPACTION_INVALID",
            "summary must be a non-empty string",
        )
    summary_tokens = estimate_tokens(text)
    if summary_tokens > max(0, int(max_summary_tokens)):
        return SummaryValidation(
            False,
            "E_CONTEXT_COMPACTION_TOO_LARGE",
            f"summary body is {summary_tokens} tokens, over the "
            f"{max_summary_tokens}-token budget",
        )
    checkpoint_tokens = estimate_tokens(
        checkpoint_text(checkpoint_version, 0, 0, text)
    )
    if checkpoint_tokens >= max(0, int(range_tokens)):
        return SummaryValidation(
            False,
            "E_CONTEXT_COMPACTION_TOO_LARGE",
            "checkpoint is not strictly smaller than the range view",
        )
    return SummaryValidation(True)


def _validate_partial(result: SummaryResult, *, max_summary_tokens: int):
    """Completeness + cleanliness + body size for an intermediate chunk."""
    if result.truncated or result.finish_reason in ("length", "max_tokens"):
        return SummaryValidation(
            False,
            "E_CONTEXT_COMPACTION_TRUNCATED",
            "intermediate summary output was truncated",
        )
    if not isinstance(result.text, str) or not result.text.strip():
        return SummaryValidation(
            False,
            "E_CONTEXT_COMPACTION_INVALID",
            "intermediate summary must be a non-empty string",
        )
    tokens = estimate_tokens(result.text)
    if tokens > max(0, int(max_summary_tokens)):
        return SummaryValidation(
            False,
            "E_CONTEXT_COMPACTION_TOO_LARGE",
            f"intermediate summary is {tokens} tokens, over the "
            f"{max_summary_tokens}-token budget",
        )
    return SummaryValidation(True)


# ── chunk planning (spec §10.4) ────────────────────────────────────────────
def plan_summary_chunks(
    request: SummaryInput,
    *,
    window_tokens: int,
    summary_input_ratio: float,
    chunk_input_ratio: float,
    max_chunks: int,
) -> list[SummaryInput]:
    """Split one request into contiguous, pair-safe summary chunks."""
    if max_chunks < 1:
        raise SummaryFailure(
            "E_CONTEXT_COMPACTION_TOO_LARGE",
            "max_summary_chunks must be >= 1",
            stage="summarize",
            retryable=False,
        )
    window = max(0, int(window_tokens))
    if window <= 0:
        # No declared provider limit (the deterministic summariser).
        return [replace(request, chunk_index=0, chunk_count=1)]
    overhead = (
        estimate_messages_tokens(tuple(request.system) + tuple(request.prefix))
        + estimate_tools_tokens(request.tools)
        + estimate_tokens(request.instruction)
    )
    input_budget = int(window * float(summary_input_ratio))
    range_budget = input_budget - overhead
    if range_budget <= 0:
        raise SummaryFailure(
            "E_CONTEXT_COMPACTION_TOO_LARGE",
            "summary input overhead leaves no room for the range",
            stage="summarize",
            retryable=False,
        )
    if estimate_messages_tokens(request.messages) <= range_budget:
        return [replace(request, chunk_index=0, chunk_count=1)]

    chunk_budget = int(window * float(chunk_input_ratio)) - overhead
    if chunk_budget <= 0:
        raise SummaryFailure(
            "E_CONTEXT_COMPACTION_TOO_LARGE",
            "chunk budget leaves no room for the range",
            stage="summarize",
            retryable=False,
        )
    groups = _chunk_messages(list(request.messages), chunk_budget)
    if len(groups) > max_chunks:
        raise SummaryFailure(
            "E_CONTEXT_COMPACTION_TOO_LARGE",
            f"summary needs {len(groups)} chunks, over the {max_chunks} limit",
            stage="summarize",
            retryable=False,
        )
    total = len(groups)
    return [
        replace(
            request,
            messages=tuple(group),
            chunk_index=index,
            chunk_count=total,
        )
        for index, group in enumerate(groups)
    ]


def _safe_cut(messages: Sequence[dict], start: int, end: int, pairs: dict) -> bool:
    return (
        range_balanced(messages, start, end, pairs)
        and not tail_starts_with_tool(messages, end)
    )


def _chunk_messages(messages: list[dict], budget: int) -> list[list[dict]]:
    """Greedy, pair-safe message groups bounded by ``budget`` tokens."""
    pairs = pair_table(messages)
    if pairs is None:
        raise SummaryFailure(
            "E_CONTEXT_COMPACTION_INVALID",
            "range has malformed tool-call pairing",
            stage="summarize",
            retryable=False,
        )
    groups: list[list[dict]] = []
    total = len(messages)
    start = 0
    while start < total:
        best = None
        used = 0
        for end in range(start + 1, total + 1):
            used += estimate_message_tokens(messages[end - 1])
            if used > budget:
                break
            if _safe_cut(messages, start, end, pairs):
                best = end
        if best is None:
            if estimate_message_tokens(messages[start]) > budget:
                for part in _split_message(messages[start], budget):
                    groups.append([part])
                start += 1
                continue
            # The smallest safe unit (e.g. a tool pair) is itself over budget;
            # keep the pair intact rather than cutting through it.
            best = next(
                (
                    end for end in range(start + 1, total + 1)
                    if _safe_cut(messages, start, end, pairs)
                ),
                None,
            )
            if best is None:
                raise SummaryFailure(
                    "E_CONTEXT_COMPACTION_INVALID",
                    "range has no safe summary chunk boundary",
                    stage="summarize",
                    retryable=False,
                )
        groups.append(messages[start:best])
        start = best
    return groups


def _split_message(message: dict, budget: int) -> list[dict]:
    """Character-slice an oversized message, tagging ``[part i/n]`` (spec §10.4)."""
    content = message.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, (dict, list)):
        text = canonical_json(content)
    elif content is None:
        text = ""
    else:
        text = str(content)
    if not text:
        raise SummaryFailure(
            "E_CONTEXT_COMPACTION_TOO_LARGE",
            "oversized message has no splittable text",
            stage="summarize",
            retryable=False,
        )
    base = dict(message)
    base["content"] = ""
    overhead = estimate_message_tokens(base)
    if overhead >= budget:
        raise SummaryFailure(
            "E_CONTEXT_COMPACTION_TOO_LARGE",
            "message metadata alone exceeds the chunk budget",
            stage="summarize",
            retryable=False,
        )
    approx_chars = max(1, (budget - overhead) * 4)
    count = max(1, math.ceil(len(text) / approx_chars))
    limit = max(1, len(text))
    while count <= limit:
        parts = _slice_with_count(message, text, count)
        if all(estimate_message_tokens(part) <= budget for part in parts):
            return parts
        count += 1
    raise SummaryFailure(
        "E_CONTEXT_COMPACTION_TOO_LARGE",
        "oversized message cannot be split within the chunk budget",
        stage="summarize",
        retryable=False,
    )


def _slice_with_count(message: dict, text: str, count: int) -> list[dict]:
    size = math.ceil(len(text) / count)
    parts = []
    for index in range(count):
        chunk = text[index * size:(index + 1) * size]
        part = dict(message)
        part["content"] = f"[part {index + 1}/{count}] {chunk}"
        parts.append(part)
    return parts


# ── summarisers ────────────────────────────────────────────────────────────
def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if not isinstance(part, dict):
                parts.append(str(part))
            elif part.get("type") == "text":
                parts.append(str(part.get("text", "")))
            elif part.get("ref"):
                parts.append(f"[{part.get('type', 'attachment')}: {part['ref']}]")
        return "".join(parts)
    return "" if content is None else str(content)


def _render_message(message: dict, *, limit: int) -> str:
    role = message.get("role", "?")
    calls = message.get("tool_calls") or []
    if message.get("tool_call_id") is not None:
        role = f"tool({message['tool_call_id']})"
    text = _text_of(message.get("content", ""))
    if calls:
        rendered = ", ".join(
            f"{call.get('name', '?')}("
            f"{json.dumps(call.get('args') or {}, ensure_ascii=False)})"
            for call in calls if isinstance(call, dict)
        )
        text = f"{text} [tool_calls: {rendered}]".strip()
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[:limit] + "…"
    return f"{role}: {text}"


class DeterministicSummarizer:
    """Token-bounded, dependency-free transcript folding.

    Its output is a strategic fold, not a truncated model response, so it always
    reports ``truncated=False``.  The final compaction validation still applies.
    """

    def __init__(self, *, per_message_chars: int = 400) -> None:
        self.per_message_chars = max(40, int(per_message_chars))

    @property
    def window_tokens(self) -> int:
        return 0  # no provider limit

    async def summarize(
        self, request: SummaryInput, *, session_id: str
    ) -> SummaryResult:
        del session_id
        target = max(1, int(request.target_tokens))
        header = f"[Earlier conversation: {len(request.messages)} message(s) compacted]"
        lines = [header]
        # Keep a deterministic character budget; ``estimate_tokens`` is
        # ``ceil(chars / 4)``, so this bounds the body without a tokenizer.
        used_chars = len(header)
        budget_chars = max(80, target * 4) - 32  # reserve the omitted marker
        omitted = 0
        for message in request.messages:
            remaining = budget_chars - used_chars
            if remaining < 24:
                omitted += 1
                continue
            rendered = _render_message(
                message, limit=min(self.per_message_chars, remaining),
            )
            if estimate_tokens("\n".join([*lines, rendered])) + 4 > target:
                omitted += 1
                continue
            lines.append(rendered)
            used_chars += len(rendered) + 1
        if omitted:
            marker = f"[{omitted} message(s) omitted for brevity]"
            if estimate_tokens("\n".join([*lines, marker])) <= target:
                lines.append(marker)
        text = "\n".join(lines)
        while estimate_tokens(text) > target and len(lines) > 1:
            lines.pop()
            text = "\n".join(lines)
        if estimate_tokens(text) > target:
            text = text[: max(1, target * 4)]
        return SummaryResult(
            text=text,
            tokens=estimate_tokens(text),
            summarizer="deterministic",
            finish_reason="stop",
            truncated=False,
        )


class LLMSummarizer:
    """Adapter-shaped summariser over a host-injected ``complete`` callable.

    ``complete(messages, tools)`` must call the provider directly (adapter /
    router / executor); it must not publish a session-level ``llm.request``.
    """

    def __init__(
        self,
        complete: Callable[[list[dict], list[dict]], Awaitable[SummaryResult]],
        *,
        window_tokens: int,
        identity: str,
    ) -> None:
        window = int(window_tokens)
        if window <= 0:
            raise ValueError("LLMSummarizer requires window_tokens > 0")
        self._complete = complete
        self.window_tokens = window
        self.identity = identity or "llm"

    async def summarize(
        self, request: SummaryInput, *, session_id: str
    ) -> SummaryResult:
        del session_id
        messages = [dict(message) for message in request.system]
        messages.extend(dict(message) for message in request.prefix)
        messages.extend(dict(message) for message in request.messages)
        messages.append({"role": "user", "content": request.instruction})
        tools = [dict(tool) for tool in request.tools]
        result = await self._complete(messages, tools)
        if not isinstance(result, SummaryResult):
            raise TypeError("complete() must return a SummaryResult")
        if not result.summarizer:
            result = replace(result, summarizer=self.identity)
        return result


# ── compactor (spec §10.5) ─────────────────────────────────────────────────
class ContextCompactor:
    """The only subscriber to ``context.compaction.requested``."""

    def __init__(
        self,
        bus,
        *,
        summarizer: Optional[Summarizer] = None,
        fallback_summarizer: Optional[Summarizer] = None,
        summary_input_ratio: float = DEFAULT_SUMMARY_INPUT_RATIO,
        chunk_input_ratio: float = DEFAULT_CHUNK_INPUT_RATIO,
        max_summary_chunks: int = DEFAULT_MAX_SUMMARY_CHUNKS,
        allow_fallback: bool = True,
        handler_timeout: Optional[float] = DEFAULT_COMPACTION_HANDLER_TIMEOUT,
        artifacts: Optional[ArtifactStore] = None,
        auto_subscribe: bool = True,
    ) -> None:
        if not 0 < float(summary_input_ratio) <= 1:
            raise ValueError("summary_input_ratio must be within (0, 1]")
        if not 0 < float(chunk_input_ratio) <= 1:
            raise ValueError("chunk_input_ratio must be within (0, 1]")
        if int(max_summary_chunks) < 1:
            raise ValueError("max_summary_chunks must be >= 1")
        if handler_timeout is not None and float(handler_timeout) <= 0:
            raise ValueError("handler_timeout must be positive or None")
        self.bus = bus
        self.handler_timeout = handler_timeout
        self.summarizer = summarizer or DeterministicSummarizer()
        self.fallback_summarizer = fallback_summarizer
        self.summary_input_ratio = float(summary_input_ratio)
        self.chunk_input_ratio = float(chunk_input_ratio)
        self.max_summary_chunks = int(max_summary_chunks)
        self.allow_fallback = bool(allow_fallback)
        chosen = artifacts if artifacts is not None else getattr(bus, "artifacts", None)
        self.artifacts = chosen if chosen is not None else NullArtifactStore()
        # A summarizer may await an LLM call for tens of seconds.  Declare a
        # compaction-specific budget so the bus' generic watchdog does not kill
        # the handler and leave ``pending_compaction`` set without a terminal.
        register_timeout = getattr(bus, "set_handler_timeout", None)
        if callable(register_timeout):
            register_timeout(
                "context.compaction.requested", handler_timeout,
            )
        self._unsubscribe = None
        if auto_subscribe:
            self.subscribe()

    def subscribe(self) -> None:
        if self._unsubscribe is not None:
            return
        self._unsubscribe = self.bus.on(
            "context.compaction.requested", self.on_request
        )

    def close(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None

    # -- event entry point --------------------------------------------------
    async def _publish_timeout(self, ev, snapshot: dict, *, stage: str) -> None:
        """Publish a correlated failure when the bus watchdog timed out.

        A plain cancellation (user/session interrupt) is left to the Agent's
        cancel terminal; only the watchdog flag means this handler was killed
        mid-summary.  Without this terminal the Agent keeps
        ``pending_compaction`` set and the session looks stuck "compacting".
        """
        if not getattr(asyncio.current_task(), "_handler_timeout", False):
            return
        info = self._error_info(
            "E_TIMEOUT",
            "context compaction handler timed out",
            retryable=True,
            stage=stage,
        )
        await self._publish_failed(
            ev, snapshot, stage=stage, code="E_TIMEOUT",
            info=info, retryable=True,
        )

    async def on_request(self, ev) -> None:
        try:
            hydrated = await hydrate_event(ev, self.artifacts)
        except asyncio.CancelledError:
            await self._publish_timeout(ev, {}, stage="hydrate")
            raise
        except Exception as exc:  # noqa: BLE001 - hydration failure is data
            info = self._error_info(
                "E_ARTIFACT_MISSING",
                "compaction snapshot could not be restored",
                exc=exc,
                retryable=True,
                stage="hydrate",
            )
            await self._publish_failed(
                ev, {}, stage="hydrate", code="E_ARTIFACT_MISSING",
                info=info, retryable=True,
            )
            return

        snapshot = hydrated.payload if isinstance(hydrated.payload, dict) else {}
        if not compaction_request(snapshot):
            # A snapshot without the required anchors is not a
            # summarization request in this contract, so it has no effect.
            self._emit({
                "kind": "context.compaction",
                "level": "warning",
                "msg": "unsupported context compaction snapshot ignored",
                "session_id": getattr(hydrated, "session_id", ""),
                "event_id": getattr(hydrated, "id", ""),
            })
            return
        if (
            snapshot.get("prompt_version") != PROMPT_VERSION
            or snapshot.get("checkpoint_version") != CHECKPOINT_VERSION
        ):
            info = self._error_info(
                "E_CONTEXT_COMPACTION_INVALID",
                "context compaction snapshot has unsupported versions",
                retryable=False,
                stage="validate",
            )
            await self._publish_failed(
                hydrated, snapshot, stage="validate",
                code="E_CONTEXT_COMPACTION_INVALID",
                info=info, retryable=False,
            )
            return
        try:
            result, chunks, fallback, usage, original_info = await self._produce(
                hydrated, snapshot,
            )
        except asyncio.CancelledError:
            # The Agent publishes the user-cancel terminal (design §5.5.3); a
            # bus watchdog timeout, however, must still produce its own
            # correlated failure or the transaction would have no terminal.
            await self._publish_timeout(
                hydrated, snapshot, stage="summarize",
            )
            raise
        except SummaryFailure as exc:
            info = self._error_info(
                exc.code, str(exc), retryable=exc.retryable, stage=exc.stage,
            )
            await self._publish_failed(
                hydrated, snapshot, stage=exc.stage, code=exc.code,
                info=info, retryable=exc.retryable,
            )
            return
        except Exception as exc:  # noqa: BLE001 - an implementation defect is data
            info = self._error_info(
                "E_INTERNAL",
                "compaction failed unexpectedly",
                exc=exc, retryable=False, stage="summarize",
            )
            self._emit({
                "kind": "context.compaction",
                "level": "error",
                "msg": "compaction failed unexpectedly",
                "session_id": getattr(hydrated, "session_id", ""),
                "error": str(exc),
            })
            await self._publish_failed(
                hydrated, snapshot, stage="summarize", code="E_INTERNAL",
                info=info, retryable=False,
            )
            return

        await self._publish_applied(
            hydrated, snapshot, result,
            chunks=chunks, fallback=fallback, usage=usage,
            original_info=original_info,
        )

    # -- primary / fallback orchestration -----------------------------------
    async def _produce(self, ev, snapshot: dict):
        prompt_version = str(snapshot.get("prompt_version") or "")
        checkpoint_version = str(snapshot.get("checkpoint_version") or "")
        range_tokens = self._range_tokens(snapshot)
        target_tokens = self._target_tokens(snapshot)
        try:
            window = self._window_tokens(self.summarizer)
            request = build_summary_input(
                snapshot,
                prompt_version=prompt_version,
                window_tokens=window,
            )
            chunks = plan_summary_chunks(
                request,
                window_tokens=window,
                summary_input_ratio=self.summary_input_ratio,
                chunk_input_ratio=self.chunk_input_ratio,
                max_chunks=self.max_summary_chunks,
            )
            result, usage = await self._run_chunks(
                ev, chunks,
                checkpoint_version=checkpoint_version,
                range_tokens=range_tokens,
                target_tokens=target_tokens,
            )
            result = replace(result, chunks=len(chunks))
            self._check_actual_price(
                snapshot, result, checkpoint_version=checkpoint_version,
            )
            if (
                not result.fallback
                and not isinstance(self.summarizer, DeterministicSummarizer)
            ):
                # The section structure is a prompt-quality target for semantic
                # summaries; a deterministic fold is never expected to match it.
                self._lint_sections(ev, result.text)
            return result, len(chunks), bool(result.fallback), usage, None
        except SummaryFailure as primary:
            if not (self.allow_fallback and primary.fallback_allowed):
                raise
            fallback = self._fallback()
            if fallback is None:
                raise
            return await self._run_fallback(
                ev, snapshot, primary, fallback,
                prompt_version=prompt_version,
                checkpoint_version=checkpoint_version,
            )

    async def _run_fallback(
        self, ev, snapshot: dict, primary: SummaryFailure, fallback: Summarizer,
        *, prompt_version: str, checkpoint_version: str,
    ):
        window = self._window_tokens(fallback)
        base = build_summary_input(
            snapshot, prompt_version=prompt_version, window_tokens=window,
        )
        range_tokens = self._range_tokens(snapshot)
        target_tokens = self._target_tokens(snapshot)
        chunks = plan_summary_chunks(
            base,
            window_tokens=window,
            summary_input_ratio=self.summary_input_ratio,
            chunk_input_ratio=self.chunk_input_ratio,
            max_chunks=self.max_summary_chunks,
        )
        try:
            result, usage = await self._run_chunks(
                ev, chunks,
                checkpoint_version=checkpoint_version,
                range_tokens=range_tokens,
                target_tokens=target_tokens,
                summarizer=fallback,
            )
        except asyncio.CancelledError:
            raise
        except SummaryFailure:
            raise
        except Exception as exc:  # noqa: BLE001 - fallback failure is data
            raise SummaryFailure(
                "E_CONTEXT_COMPACTION_SUMMARY",
                f"fallback summarizer failed: {exc}",
                stage="summarize",
                retryable=False,
            ) from exc
        result = replace(result, chunks=len(chunks))
        self._check_actual_price(
            snapshot, result, checkpoint_version=checkpoint_version,
        )
        original = self._error_info(
            primary.code, str(primary),
            retryable=primary.retryable, stage=primary.stage,
        )
        return result, len(chunks), True, usage, original

    async def _run_chunks(
        self, ev, chunks: list[SummaryInput], *, checkpoint_version: str,
        range_tokens: int, target_tokens: int,
        summarizer: Optional[Summarizer] = None,
    ):
        engine = summarizer or self.summarizer
        usage: dict = {}
        previous: Optional[str] = None
        result = None
        for index, chunk in enumerate(chunks):
            request = chunk
            if previous is not None:
                request = replace(
                    chunk,
                    prefix=tuple(chunk.prefix) + ({
                        "role": "user",
                        "content": f"[Previous summary]\n{previous}",
                    },),
                )
            try:
                result = await engine.summarize(
                    request, session_id=ev.session_id,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - summariser failure is data
                code = getattr(exc, "code", "") or "E_CONTEXT_COMPACTION_SUMMARY"
                raise SummaryFailure(
                    code,
                    f"summarizer failed: {exc}",
                    stage="summarize",
                    retryable=True,
                ) from exc
            result = self._coerce_result(result)
            final = index == len(chunks) - 1
            if final:
                validation = validate_summary(
                    result, request,
                    checkpoint_version=checkpoint_version,
                    range_tokens=range_tokens,
                    max_summary_tokens=target_tokens,
                )
            else:
                validation = _validate_partial(
                    result, max_summary_tokens=target_tokens,
                )
            if not validation.ok:
                raise SummaryFailure(
                    validation.code, validation.message,
                    stage="validate",
                    retryable=(
                        validation.code == "E_CONTEXT_COMPACTION_TRUNCATED"
                    ),
                )
            self._check_token_estimate(ev, result)
            usage = _merge_usage(usage, result.usage)
            previous = result.text
        if result is None:  # pragma: no cover - plan always returns >= 1 chunk
            raise SummaryFailure(
                "E_CONTEXT_COMPACTION_INVALID",
                "no summary chunks were produced",
                stage="summarize",
            )
        return result, usage

    # -- helpers ------------------------------------------------------------
    @staticmethod
    def _window_tokens(summarizer: Summarizer) -> int:
        declared = getattr(summarizer, "window_tokens", None)
        if declared is None:
            raise SummaryFailure(
                "E_CONTEXT_COMPACTION_SUMMARY",
                "summarizer must declare window_tokens",
                stage="summarize",
                retryable=False,
            )
        try:
            return max(0, int(declared))
        except (TypeError, ValueError) as exc:
            raise SummaryFailure(
                "E_CONTEXT_COMPACTION_SUMMARY",
                "summarizer window_tokens is invalid",
                stage="summarize",
                retryable=False,
            ) from exc

    def _fallback(self) -> Optional[Summarizer]:
        if not self.allow_fallback:
            return None
        return self.fallback_summarizer or DeterministicSummarizer()

    @staticmethod
    def _coerce_result(result) -> SummaryResult:
        if not isinstance(result, SummaryResult):
            raise SummaryFailure(
                "E_CONTEXT_COMPACTION_INVALID",
                "summarizer did not return a SummaryResult",
                stage="validate",
                retryable=False,
            )
        return result

    @staticmethod
    def _target_tokens(snapshot: dict) -> int:
        try:
            value = int(snapshot.get("target_tokens") or DEFAULT_SUMMARY_TOKENS)
        except (TypeError, ValueError):
            value = DEFAULT_SUMMARY_TOKENS
        return max(1, value)

    @staticmethod
    def _range_tokens(snapshot: dict) -> int:
        try:
            value = int(snapshot.get("range_tokens") or 0)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value
        messages = snapshot.get("messages")
        if not isinstance(messages, (list, tuple)):
            return 0
        return estimate_messages_tokens(
            [normalise_message(message) for message in messages
             if isinstance(message, dict)]
        )

    def _check_actual_price(
        self, snapshot: dict, result: SummaryResult, *,
        checkpoint_version: str,
    ) -> None:
        target = self._target_tokens(snapshot)
        range_tokens = self._range_tokens(snapshot)
        summary_tokens = estimate_tokens(result.text)
        try:
            start = int(snapshot.get("from_index", 0))
            end = int(snapshot.get("to_index", 0))
        except (TypeError, ValueError):
            start = end = 0
        checkpoint_tokens = estimate_tokens(
            checkpoint_text(checkpoint_version, start, end, result.text)
        )
        if summary_tokens > target:
            raise SummaryFailure(
                "E_CONTEXT_COMPACTION_TOO_LARGE",
                f"summary body is {summary_tokens} tokens, over the "
                f"{target}-token budget",
                stage="validate",
                retryable=False,
            )
        if checkpoint_tokens >= range_tokens:
            raise SummaryFailure(
                "E_CONTEXT_COMPACTION_TOO_LARGE",
                "checkpoint is not strictly smaller than the range view",
                stage="validate",
                retryable=False,
            )

    def _check_token_estimate(self, ev, result: SummaryResult) -> None:
        estimated = estimate_tokens(result.text) if isinstance(
            result.text, str
        ) else 0
        if not isinstance(result.tokens, int) or result.tokens != estimated:
            self._emit({
                "kind": "context.compaction",
                "level": "warning",
                "msg": "summarizer token estimate did not match",
                "session_id": getattr(ev, "session_id", ""),
                "reported_tokens": result.tokens,
                "estimated_tokens": estimated,
            })

    def _lint_sections(self, ev, text: str) -> None:
        missing = [section for section in SUMMARY_SECTIONS if section not in text]
        if missing:
            self._emit({
                "kind": "context.compaction",
                "level": "warning",
                "msg": "summary is missing requested sections",
                "session_id": getattr(ev, "session_id", ""),
                "missing_sections": missing,
            })

    def _emit(self, record: dict) -> None:
        emit = getattr(self.bus, "emit_log", None)
        if emit is None:
            return
        try:
            emit(record)
        except Exception:  # noqa: BLE001 - a log sink must never break the reducer
            pass

    def _error_info(
        self, code: str, message: str, *, exc: Optional[Exception] = None,
        retryable: bool = False, stage: str = "",
    ) -> dict:
        return error_info(
            code,
            source=ErrorSource.CONTEXT.value,
            location=(
                "linteum_agent.runtime.compaction.ContextCompactor.on_request"
            ),
            message=message,
            exc=exc,
            retryable=retryable,
            enters_history=False,
            context={"stage": stage} if stage else None,
        ).to_dict()

    # -- terminal publication ----------------------------------------------
    async def _publish_applied(
        self, ev, snapshot: dict, result: SummaryResult, *,
        chunks: int, fallback: bool, usage: dict,
        original_info: Optional[dict],
    ) -> None:
        checkpoint_version = snapshot.get("checkpoint_version")
        prompt_version = snapshot.get("prompt_version")
        if (
            checkpoint_version != CHECKPOINT_VERSION
            or prompt_version != PROMPT_VERSION
        ):
            info = self._error_info(
                "E_CONTEXT_COMPACTION_INVALID",
                "context compaction snapshot has unsupported versions",
                retryable=False,
                stage="validate",
            )
            await self._publish_failed(
                ev, snapshot, stage="validate",
                code="E_CONTEXT_COMPACTION_INVALID",
                info=info, retryable=False,
            )
            return
        try:
            start = int(snapshot.get("from_index", 0))
            end = int(snapshot.get("to_index", 0))
        except (TypeError, ValueError):
            start = end = 0
        summary_tokens = estimate_tokens(result.text)
        checkpoint_tokens = estimate_tokens(
            checkpoint_text(checkpoint_version, start, end, result.text)
        )
        summary_artifact = None
        if len(result.text.encode("utf-8")) > SUMMARY_INLINE_LIMIT \
                and getattr(self.artifacts, "available", False):
            try:
                artifact = await self.artifacts.put(
                    result.text.encode("utf-8"),
                    mime=SUMMARY_ARTIFACT_MIME,
                    session_id=getattr(ev, "session_id", "") or None,
                )
                summary_artifact = artifact.ref
            except Exception:  # noqa: BLE001 - the full summary stays inline
                summary_artifact = None
        payload = {
            "request_id": ev.id,
            "from_index": start,
            "to_index": end,
            "source_digest": str(snapshot.get("source_digest") or ""),
            "range_digest": str(snapshot.get("range_digest") or ""),
            "reason": str(snapshot.get("reason") or ""),
            "stability": str(snapshot.get("stability") or ""),
            "summary": result.text,
            "tokens": summary_tokens,
            "range_tokens": self._range_tokens(snapshot),
            "checkpoint_tokens": checkpoint_tokens,
            "freed_tokens": self._range_tokens(snapshot) - checkpoint_tokens,
            "summarizer": result.summarizer,
            "fallback": bool(fallback or result.fallback),
            "usage": self._canonical_usage(usage or result.usage),
            "chunks": int(result.chunks or chunks),
            "prompt_version": prompt_version,
            "checkpoint_version": checkpoint_version,
            "summary_artifact": summary_artifact,
            "summary_truncated": False,
        }
        if original_info is not None:
            payload["error_info"] = original_info
        self._emit({
            "kind": "context.compaction",
            "level": "info",
            "msg": "context compaction applied",
            "session_id": getattr(ev, "session_id", ""),
            "request_id": payload["request_id"],
            "from_index": payload["from_index"],
            "to_index": payload["to_index"],
            "tokens": payload["tokens"],
            "range_tokens": payload["range_tokens"],
            "checkpoint_tokens": payload["checkpoint_tokens"],
            "freed_tokens": payload["freed_tokens"],
            "summarizer": payload["summarizer"],
            "fallback": payload["fallback"],
            "chunks": payload["chunks"],
            "usage": payload["usage"],
            "prompt_version": payload["prompt_version"],
            "checkpoint_version": payload["checkpoint_version"],
        })
        await self.bus.publish(ev.child("context.compaction.applied", payload))

    async def _publish_failed(
        self, ev, snapshot: dict, *, stage: str, code: str,
        info: dict, retryable: bool,
    ) -> None:
        try:
            start = int(snapshot.get("from_index", -1))
            end = int(snapshot.get("to_index", -1))
        except (TypeError, ValueError):
            start = end = -1
        payload = {
            "request_id": getattr(ev, "id", ""),
            "from_index": start,
            "to_index": end,
            "source_digest": str(snapshot.get("source_digest") or ""),
            "range_digest": str(snapshot.get("range_digest") or ""),
            "reason": str(snapshot.get("reason") or ""),
            "stability": str(snapshot.get("stability") or ""),
            "stage": stage,
            "code": code,
            "error_info": info,
            "retryable": bool(retryable),
            "view_changed": False,
        }
        self._emit({
            "kind": "context.compaction",
            "level": "warning",
            "msg": "context compaction failed",
            "session_id": getattr(ev, "session_id", ""),
            "request_id": payload["request_id"],
            "reason": payload["reason"],
            "stage": stage,
            "code": code,
            "retryable": bool(retryable),
        })
        await self.bus.publish(ev.child("context.compaction.failed", payload))

    @staticmethod
    def _canonical_usage(usage) -> dict:
        return _canonical_usage(usage)


def _canonical_usage(usage) -> dict:
    if not isinstance(usage, dict):
        return {}
    result = {}
    for key in ("input_tokens", "output_tokens", "cache_read_tokens"):
        value = usage.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            result[key] = value
    return result


def _merge_usage(total: dict, usage) -> dict:
    merged = dict(total)
    for key, value in _canonical_usage(usage).items():
        merged[key] = merged.get(key, 0) + value
    return merged


__all__ = [
    "ContextCompactor",
    "DEFAULT_COMPACTION_HANDLER_TIMEOUT",
    "DeterministicSummarizer",
    "LLMSummarizer",
    "SummaryFailure",
    "SummaryInput",
    "SummaryResult",
    "SummaryValidation",
    "Summarizer",
    "SUMMARY_INSTRUCTIONS",
    "SUMMARY_SECTIONS",
    "build_summary_input",
    "plan_summary_chunks",
    "validate_summary",
    "DEFAULT_SUMMARY_TOKENS",
]
