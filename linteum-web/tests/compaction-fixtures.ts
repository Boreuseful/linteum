import type { ViewFrame } from "../src/protocol/frames";

const meta = (seq: number, ordinal = 0) => ({
  wire: "x", seq, ordinal, replay: false, ephemeral: false,
});

export function startedFrame(
  overrides: Partial<Extract<ViewFrame, { kind: "compaction.started" }>> = {},
): Extract<ViewFrame, { kind: "compaction.started" }> {
  return {
    ...meta(1), kind: "compaction.started", requestId: "req-1",
    fromIndex: 12, toIndex: 28, targetTokens: 80000,
    reason: "manual", stability: "range", ...overrides,
  };
}

export function appliedFrame(
  overrides: Partial<Extract<ViewFrame, { kind: "compaction.applied" }>> = {},
): Extract<ViewFrame, { kind: "compaction.applied" }> {
  return {
    ...meta(2), kind: "compaction.applied", requestId: "req-1",
    fromIndex: 12, toIndex: 28, summary: "## Summary", summaryTokens: 4200,
    rangeTokens: 42300, checkpointTokens: 4390, freedTokens: 37910,
    summarizer: "deterministic", fallback: false, reason: "manual",
    stability: "range", errorInfo: null, ...overrides,
  };
}

export function reductionStartedFrame(
  overrides: Partial<Extract<ViewFrame, { kind: "reduction.started" }>> = {},
): Extract<ViewFrame, { kind: "reduction.started" }> {
  return {
    ...meta(5), kind: "reduction.started", requestId: "red-1",
    messageIndex: 7, toolCallId: "c1", reason: "manual",
    originalTokens: 6000, targetTokens: 2000, ...overrides,
  };
}

export function reductionAppliedFrame(
  overrides: Partial<Extract<ViewFrame, { kind: "reduction.applied" }>> = {},
): Extract<ViewFrame, { kind: "reduction.applied" }> {
  return {
    ...meta(6), kind: "reduction.applied", requestId: "red-1",
    messageIndex: 7, toolCallId: "c1", tokens: 1800,
    originalTokens: 6000, reducer: "deterministic", ...overrides,
  };
}

export function failedFrame(
  overrides: Partial<Extract<ViewFrame, { kind: "compaction.failed" }>> = {},
): Extract<ViewFrame, { kind: "compaction.failed" }> {
  return {
    ...meta(3), kind: "compaction.failed", requestId: "req-1",
    fromIndex: 12, toIndex: 28, stage: "summarize", code: "E_X",
    reason: "manual", stability: "range", retryable: false,
    viewChanged: false, errorInfo: { code: "E_X", message: "bad" }, ...overrides,
  };
}

export function removedFrame(
  overrides: Partial<Extract<ViewFrame, { kind: "compaction.removed" }>> = {},
): Extract<ViewFrame, { kind: "compaction.removed" }> {
  return {
    ...meta(3), kind: "compaction.removed", requestId: "req-1",
    fromIndex: 12, toIndex: 28, reason: "user", ...overrides,
  };
}

export function reductionFailedFrame(
  overrides: Partial<Extract<ViewFrame, { kind: "reduction.failed" }>> = {},
): Extract<ViewFrame, { kind: "reduction.failed" }> {
  return {
    ...meta(4), kind: "reduction.failed", requestId: "req-2",
    messageIndex: 7, toolCallId: "call-1", stage: "reduce", code: "E_Y",
    retryable: false, viewChanged: false,
    errorInfo: { code: "E_Y", message: "trim" }, ...overrides,
  };
}
