"""Default ``summary_profile`` assembly for context compaction (P2 §8.4).

The host resolves ``agent.context.summary_profile`` into an
:class:`~linteum_agent.runtime.compaction.LLMSummarizer` whose ``complete``
callable goes straight to an adapter through the router.  It never publishes a
session-level ``llm.request``: the compactor already owns the summary
transaction, and a nested request would corrupt the round/tool pairing.

An empty profile keeps the deterministic summariser; a configured but unknown
profile is an explicit configuration error (never a silent truncation).
Provider SDKs stay lazy: this module only touches canonical types and the
adapter object the host already built.
"""

from __future__ import annotations

import asyncio

from ..config.schema import AppConfig, ConfigError
from .compaction import (
    LLMSummarizer,
    SummaryFailure,
    SummaryResult,
)
from .context import resolve_window_tokens
from .llm.canonical import LlmMessage, LlmRequest, estimate_tokens


def build_default_summarizer(
    cfg: AppConfig,
    router,
    *,
    window_resolver=None,
):
    """Return the configured LLM summariser, or ``None`` for deterministic."""
    ctx = cfg.agent.context
    name = str(ctx.summary_profile or "").strip()
    if not name:
        return None
    profile = cfg.agent.profile(name)  # ConfigError when the profile is missing
    window_tokens = resolve_window_tokens(
        ctx.window_tokens,
        profile.context_window,
        resolver=window_resolver,
        provider=profile.provider,
        model=profile.model,
    )
    if window_tokens <= 0:
        raise ConfigError(
            "agent.context.summary_profile requires context_window or "
            "window_tokens > 0",
            key="agent.context.summary_profile",
            code="E_CONFIG",
        )
    identity = f"{profile.provider}/{profile.model}"

    async def complete(messages: list[dict], tools: list[dict]) -> SummaryResult:
        request = LlmRequest(
            model=name,
            messages=tuple(LlmMessage.from_dict(message) for message in messages),
            tools=tuple(tools),
            max_tokens=profile.max_tokens or None,
            temperature=profile.temperature,
            top_p=profile.top_p,
            stream=False,
        )
        candidates = router.candidates(request, f"summarizer:{name}")
        if not candidates:
            raise SummaryFailure(
                "E_CONTEXT_COMPACTION_SUMMARY",
                f"no adapter available for summary profile {name!r}",
                stage="summarize",
                retryable=True,
            )
        last_error: Exception | None = None
        for provider, model, adapter, _adapter_key in candidates:
            scoped = request.replace(model=model)
            try:
                response = await adapter.acomplete(scoped)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - fallback candidate / failure is data
                last_error = exc
                continue
            text = response.message.text if response.message is not None else ""
            if not text.strip():
                last_error = ValueError("provider returned an empty summary")
                continue
            return SummaryResult(
                text=text,
                tokens=estimate_tokens(text),
                summarizer=f"{provider}/{response.model_actual or model}",
                usage={
                    "input_tokens": response.usage.input_tokens,
                    "output_tokens": response.usage.output_tokens,
                    "cache_read_tokens": response.usage.cache_read,
                },
                finish_reason=response.finish,
            )
        detail = (
            f"{type(last_error).__name__}: {last_error}"
            if last_error is not None else "no candidate succeeded"
        )
        raise SummaryFailure(
            "E_CONTEXT_COMPACTION_SUMMARY",
            f"summary provider failed: {detail}",
            stage="summarize",
            retryable=True,
        )

    return LLMSummarizer(
        complete, window_tokens=window_tokens, identity=identity,
    )


__all__ = ["build_default_summarizer"]
