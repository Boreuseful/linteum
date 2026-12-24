import { MAX_INLINE_OUTPUT_CHARS, MAX_TRANSCRIPT_ITEMS } from "../config";
import type { SubagentInfo, ViewFrame } from "../protocol/frames";
import type {
  AssistantItem,
  CompactionItem,
  ErrorItem,
  ItemBase,
  NoticeItem,
  SubagentItem,
  ToolItem,
  ToolStatus,
  TranscriptItem,
  UserItem,
} from "./types";

type UserFrame = Extract<ViewFrame, { kind: "user.message" }>;
type StartedFrame = Extract<ViewFrame, { kind: "assistant.started" }>;
type MessageFrame = Extract<ViewFrame, { kind: "assistant.message" }>;
type ToolFrame = Extract<
  ViewFrame,
  { kind: "tool.requested" | "tool.started" | "tool.delta" | "tool.result" }
>;
type NoticeFrame = Extract<ViewFrame, { kind: "notice" }>;
type ErrorFrame = Extract<ViewFrame, { kind: "error" }>;
type ReductionStartedFrame = Extract<ViewFrame, { kind: "reduction.started" }>;
type ReductionAppliedFrame = Extract<ViewFrame, { kind: "reduction.applied" }>;
type CompactionFrame = Extract<
  ViewFrame,
  {
    kind:
      | "compaction.started"
      | "compaction.applied"
      | "compaction.failed";
  }
>;
type ReductionFailedFrame = Extract<ViewFrame, { kind: "reduction.failed" }>;
type CompletedFrame = Extract<ViewFrame, { kind: "agent.completed" }>;

function base(frame: ViewFrame, id: string): ItemBase {
  return { id, seq: frame.seq, ordinal: frame.ordinal, createdAt: 0 };
}

function replaceAt<T>(items: readonly T[], index: number, item: T): T[] {
  const copy = items.slice();
  copy[index] = item;
  return copy;
}

function cap(items: TranscriptItem[]): TranscriptItem[] {
  if (items.length <= MAX_TRANSCRIPT_ITEMS) return items;
  return items.slice(items.length - MAX_TRANSCRIPT_ITEMS);
}

function isInstructionNotice(item: TranscriptItem): boolean {
  return item.kind === "notice" && item.noticeKind === "instructions_injected";
}

function trailingInstructionNotices(items: TranscriptItem[]): {
  before: TranscriptItem[];
  notices: TranscriptItem[];
} {
  let start = items.length;
  while (start > 0 && isInstructionNotice(items[start - 1])) start -= 1;
  return { before: items.slice(0, start), notices: items.slice(start) };
}

function isBetweenTurns(items: TranscriptItem[]): boolean {
  if (items.length === 0) return false;
  const last = items[items.length - 1];
  return last.kind === "assistant" && !last.streaming;
}

/**
 * Hide instruction notices that arrived between turns (for example on
 * session resume) until the next user message consumes them. Also hide the
 * initial baseline notice before the first user message.
 */
export function displayedTranscript(items: TranscriptItem[]): TranscriptItem[] {
  if (!items.some((item) => item.kind === "user")) {
    return items.filter((item) => !isInstructionNotice(item));
  }
  const { before, notices } = trailingInstructionNotices(items);
  if (notices.length > 0 && isBetweenTurns(before)) {
    return before;
  }
  return items;
}

export function appendUser(items: TranscriptItem[], frame: UserFrame): TranscriptItem[] {
  if (!frame.text && !frame.clientMessageId) return items;
  const item: UserItem = {
    ...base(frame, `user-${frame.seq}-${frame.ordinal}`),
    kind: "user",
    text: frame.text,
    ...(frame.content ? { content: frame.content } : {}),
    clientMessageId: frame.clientMessageId,
    eventId: frame.eventId,
    traceId: frame.traceId,
  };
  // Baseline instructions are injected when the session opens, before any user
  // message. Show them after the first user message so the transcript reads
  // user -> injection -> assistant rather than injection sitting above the
  // conversation.
  if (items.length > 0 && items.every(isInstructionNotice)) {
    return cap([item, ...items]);
  }
  // An instruction notice can arrive while idle between turns (e.g. session
  // resume detected changed files). Hold it until the next user message so it
  // reads as part of that turn instead of trailing the previous answer.
  const { before, notices } = trailingInstructionNotices(items);
  if (notices.length > 0 && isBetweenTurns(before)) {
    return cap([...before, item, ...notices]);
  }
  return cap([...items, item]);
}

export function startAssistant(items: TranscriptItem[], frame: StartedFrame): TranscriptItem[] {
  const item: AssistantItem = {
    ...base(frame, `assistant-${frame.seq}-${frame.ordinal}`),
    kind: "assistant",
    text: "",
    reasoning: "",
    streaming: true,
    interrupted: false,
    provider: frame.provider,
    model: frame.model,
    usage: {},
    cost: {},
    toolCalls: [],
  };
  return cap([...items, item]);
}

function lastStreamingAssistantIndex(items: TranscriptItem[]): number {
  for (let index = items.length - 1; index >= 0; index -= 1) {
    const item = items[index];
    if (item.kind === "assistant" && item.streaming) return index;
  }
  return -1;
}

export function appendAssistantDelta(
  items: TranscriptItem[],
  kind: "text" | "reasoning",
  text: string,
): TranscriptItem[] {
  if (!text) return items;
  const index = lastStreamingAssistantIndex(items);
  if (index < 0) {
    const item: AssistantItem = {
      kind: "assistant",
      id: `assistant-live-${items.length}`,
      seq: 0,
      ordinal: 0,
      createdAt: 0,
      text: kind === "text" ? text : "",
      reasoning: kind === "reasoning" ? text : "",
      streaming: true,
      interrupted: false,
      usage: {},
      cost: {},
      toolCalls: [],
    };
    return cap([...items, item]);
  }
  const current = items[index] as AssistantItem;
  const updated: AssistantItem =
    kind === "text"
      ? { ...current, text: current.text + text }
      : { ...current, reasoning: current.reasoning + text };
  return replaceAt(items, index, updated);
}

export function finalizeAssistant(items: TranscriptItem[], frame: MessageFrame): TranscriptItem[] {
  const index = lastStreamingAssistantIndex(items);
  if (index < 0) {
    const item: AssistantItem = {
      ...base(frame, `assistant-${frame.seq}-${frame.ordinal}`),
      kind: "assistant",
      text: frame.text,
      reasoning: frame.reasoning ?? "",
      streaming: false,
      interrupted: frame.interrupted,
      provider: frame.provider,
      model: frame.model,
      usage: frame.usage,
      cost: frame.cost,
      finish: frame.finish,
      toolCalls: frame.toolCalls,
    };
    return cap([...items, item]);
  }
  const current = items[index] as AssistantItem;
  const updated: AssistantItem = {
    ...current,
    text: frame.text || current.text,
    reasoning: frame.reasoning ?? current.reasoning,
    streaming: false,
    interrupted: frame.interrupted,
    provider: frame.provider ?? current.provider,
    model: frame.model ?? current.model,
    usage: frame.usage,
    cost: frame.cost,
    finish: frame.finish,
    toolCalls: frame.toolCalls,
  };
  return replaceAt(items, index, updated);
}

function findToolIndex(items: TranscriptItem[], callId: string): number {
  for (let index = items.length - 1; index >= 0; index -= 1) {
    const item = items[index];
    if (item.kind === "tool" && item.callId === callId) return index;
  }
  return -1;
}

function toolStatus(frame: Extract<ViewFrame, { kind: "tool.result" }>): ToolStatus {
  if (!frame.background) return frame.ok ? "ok" : "failed";
  if (frame.backgroundStatus === "failed") return "failed";
  if (frame.backgroundStatus === "queued") return "queued";
  return "backgrounded";
}

export function upsertTool(items: TranscriptItem[], frame: ToolFrame): TranscriptItem[] {
  if (!frame.callId) return items;
  const index = findToolIndex(items, frame.callId);

  if (frame.kind === "tool.requested") {
    if (index >= 0) return items;
    const item: ToolItem = {
      ...base(frame, `tool-${frame.callId}`),
      kind: "tool",
      callId: frame.callId,
      name: frame.name,
      args: frame.args,
      status: "requested",
    };
    return cap([...items, item]);
  }

  if (frame.kind === "tool.started") {
    if (index < 0) {
      const item: ToolItem = {
        ...base(frame, `tool-${frame.callId}`),
        kind: "tool",
        callId: frame.callId,
        name: frame.name ?? "tool",
        status: frame.background ? "backgrounded" : "running",
        sideEffect: frame.sideEffect,
        background: frame.background,
      };
      return cap([...items, item]);
    }
    const current = items[index] as ToolItem;
    const updated: ToolItem = {
      ...current,
      name: frame.name ?? current.name,
      status: frame.background ? "backgrounded" : "running",
      sideEffect: frame.sideEffect ?? current.sideEffect,
      background: current.background || frame.background,
      startedAt: current.startedAt,
    };
    return replaceAt(items, index, updated);
  }

  if (frame.kind === "tool.delta") {
    if (index < 0) {
      const item: ToolItem = {
        ...base(frame, `tool-${frame.callId}`),
        kind: "tool",
        callId: frame.callId,
        name: "tool",
        status: frame.background ? "backgrounded" : "running",
        background: frame.background,
        taskId: frame.backgroundTaskId ?? null,
        output: frame.text.slice(0, MAX_INLINE_OUTPUT_CHARS),
      };
      return cap([...items, item]);
    }
    const current = items[index] as ToolItem;
    const previous = typeof current.output === "string" ? current.output : "";
    const output = (previous + frame.text).slice(0, MAX_INLINE_OUTPUT_CHARS);
    const updated: ToolItem = {
      ...current,
      status: current.status === "requested" ? "running" : current.status,
      output,
      background: current.background || frame.background,
      taskId: current.taskId ?? frame.backgroundTaskId ?? null,
    };
    return replaceAt(items, index, updated);
  }

  const status = toolStatus(frame);
  if (index < 0) {
    const item: ToolItem = {
      ...base(frame, `tool-${frame.callId}`),
      kind: "tool",
      callId: frame.callId,
      name: frame.name ?? "tool",
      status,
      output: frame.output,
      outputRef: frame.outputRef,
      code: frame.code,
      error: frame.error,
      errorInfo: frame.errorInfo,
      background: frame.background,
      taskId: frame.taskId,
    };
    return cap([...items, item]);
  }
  const current = items[index] as ToolItem;
  const updated: ToolItem = {
    ...current,
    name: frame.name ?? current.name,
    status,
    output: frame.output !== undefined ? frame.output : current.output,
    outputRef: frame.outputRef ?? current.outputRef,
    code: frame.code ?? current.code,
    error: frame.error ?? current.error,
    errorInfo: frame.errorInfo ?? current.errorInfo,
    background: current.background || frame.background,
    taskId: frame.taskId ?? current.taskId,
  };
  return replaceAt(items, index, updated);
}

export function upsertSubagentItem(
  items: TranscriptItem[],
  callId: string,
  update: (current: SubagentInfo | undefined) => SubagentInfo,
): TranscriptItem[] {
  if (!callId) return items;
  for (let index = items.length - 1; index >= 0; index -= 1) {
    const item = items[index];
    if (item.kind === "subagent" && item.subagent.callId === callId) {
      const current = item as SubagentItem;
      return replaceAt(items, index, {
        ...current,
        subagent: update(current.subagent),
      });
    }
  }
  const item: SubagentItem = {
    kind: "subagent",
    id: `subagent-${callId}`,
    seq: 0,
    ordinal: 0,
    createdAt: 0,
    subagent: update(undefined),
  };
  return cap([...items, item]);
}

function newCompactionItem(
  frame: CompactionFrame,
  id: string,
  requestId: string,
): CompactionItem {
  const common = {
    ...base(frame, id),
    kind: "compaction" as const,
    requestId,
    fromIndex: frame.fromIndex,
    toIndex: frame.toIndex,
    messageCount: frame.messageCount,
    reason: frame.reason,
    stability: frame.stability,
  };
  if (frame.kind === "compaction.started") {
    return {
      ...common,
      status: "started",
      targetTokens: frame.targetTokens,
      rangeTokens: frame.rangeTokens,
      estimatedTokens: frame.estimatedTokens,
      sourceDigest: frame.sourceDigest,
    };
  }
  if (frame.kind === "compaction.applied") {
    return {
      ...common,
      status: "applied",
      summary: frame.summary,
      summaryArtifact: frame.summaryArtifact,
      summaryTruncated: frame.summaryTruncated,
      summaryTokens: frame.summaryTokens,
      rangeTokens: frame.rangeTokens,
      checkpointTokens: frame.checkpointTokens,
      freedTokens: frame.freedTokens,
      summarizer: frame.summarizer,
      fallback: frame.fallback,
      chunks: frame.chunks,
      usage: frame.usage,
      promptVersion: frame.promptVersion,
      checkpointVersion: frame.checkpointVersion,
      errorInfo: frame.errorInfo,
    };
  }
  return {
    ...common,
    status: "failed",
    stage: frame.stage,
    code: frame.code,
    retryable: frame.retryable,
    viewChanged: frame.viewChanged,
    errorInfo: frame.errorInfo,
  };
}

/**
 * A `failed` terminal may carry `-1` when the snapshot could not be hydrated
 * (range unknown). Keep the last known endpoint instead of replacing a real
 * range with the sentinel; v2 `started`/`applied` ranges are non-negative.
 */
function keepIndex(
  current: number | undefined,
  value: number | undefined,
): number | undefined {
  return value !== undefined && Number.isInteger(value) && value >= 0
    ? value
    : current;
}

function mergeCompaction(
  current: CompactionItem,
  frame: CompactionFrame,
): CompactionItem {
  const requestId = frame.requestId ?? current.requestId;
  if (frame.kind === "compaction.started") {
    return {
      ...current,
      status: "started",
      requestId,
      fromIndex: keepIndex(current.fromIndex, frame.fromIndex),
      toIndex: keepIndex(current.toIndex, frame.toIndex),
      messageCount: frame.messageCount ?? current.messageCount,
      targetTokens: frame.targetTokens ?? current.targetTokens,
      rangeTokens: frame.rangeTokens ?? current.rangeTokens,
      estimatedTokens: frame.estimatedTokens ?? current.estimatedTokens,
      sourceDigest: frame.sourceDigest ?? current.sourceDigest,
      reason: frame.reason ?? current.reason,
      stability: frame.stability ?? current.stability,
    };
  }
  if (frame.kind === "compaction.applied") {
    return {
      ...current,
      status: "applied",
      requestId,
      fromIndex: keepIndex(current.fromIndex, frame.fromIndex),
      toIndex: keepIndex(current.toIndex, frame.toIndex),
      messageCount: frame.messageCount ?? current.messageCount,
      summary: frame.summary ?? current.summary,
      summaryArtifact: frame.summaryArtifact ?? current.summaryArtifact,
      summaryTruncated: frame.summaryTruncated ?? current.summaryTruncated,
      summaryTokens: frame.summaryTokens ?? current.summaryTokens,
      rangeTokens: frame.rangeTokens ?? current.rangeTokens,
      checkpointTokens: frame.checkpointTokens ?? current.checkpointTokens,
      freedTokens: frame.freedTokens ?? current.freedTokens,
      summarizer: frame.summarizer ?? current.summarizer,
      fallback: frame.fallback,
      chunks: frame.chunks ?? current.chunks,
      usage: frame.usage ?? current.usage,
      promptVersion: frame.promptVersion ?? current.promptVersion,
      checkpointVersion:
        frame.checkpointVersion ?? current.checkpointVersion,
      reason: frame.reason ?? current.reason,
      stability: frame.stability ?? current.stability,
      errorInfo: frame.errorInfo,
    };
  }
  return {
    ...current,
    status: "failed",
    requestId,
    fromIndex: keepIndex(current.fromIndex, frame.fromIndex),
    toIndex: keepIndex(current.toIndex, frame.toIndex),
    messageCount: frame.messageCount ?? current.messageCount,
    stage: frame.stage,
    code: frame.code,
    reason: frame.reason ?? current.reason,
    stability: frame.stability ?? current.stability,
    retryable: frame.retryable,
    viewChanged: frame.viewChanged,
    errorInfo: frame.errorInfo,
  };
}

export function compactionMessageCount(
  item: CompactionItem,
): number | undefined {
  if (item.messageCount !== undefined) return item.messageCount;
  const from = item.fromIndex;
  const to = item.toIndex;
  if (from === undefined || to === undefined) return undefined;
  if (!Number.isInteger(from) || !Number.isInteger(to)) return undefined;
  if (from < 0 || to < 0 || to < from) return undefined;
  return to - from;
}

export function upsertCompaction(
  items: TranscriptItem[],
  frame: CompactionFrame,
): TranscriptItem[] {
  const requestId = frame.requestId;
  // A frame without request correlation is unsupported: no card, ever.
  if (!requestId) return items;
  const isStarted = frame.kind === "compaction.started";

  const index = items.findIndex(
    (item) => item.kind === "compaction" && item.requestId === requestId,
  );
  if (index >= 0) {
    const current = items[index] as CompactionItem;
    // First real terminal wins.
    if (current.status === "applied" || current.status === "failed") {
      return items;
    }
    // A duplicate started must not revert a client-side interrupted card.
    if (isStarted && current.status === "interrupted") {
      return items;
    }
    return replaceAt(items, index, mergeCompaction(current, frame));
  }
  return cap([
    ...items,
    newCompactionItem(frame, `compaction-${requestId}`, requestId),
  ]);
}

export function markStartedInterrupted(
  items: TranscriptItem[],
): TranscriptItem[] {
  let changed = false;
  const next = items.map((item) => {
    if (item.kind !== "compaction" || item.status !== "started") return item;
    changed = true;
    return { ...item, status: "interrupted" as const };
  });
  return changed ? next : items;
}

export function appendReductionFailure(
  items: TranscriptItem[],
  frame: ReductionFailedFrame,
): TranscriptItem[] {
  const item: NoticeItem = {
    ...base(frame, `reduction-failed-${frame.seq}-${frame.ordinal}`),
    kind: "notice",
    noticeKind: "compaction_reduction_failed",
    payload: {
      stage: frame.stage,
      code: frame.code,
      message_index: frame.messageIndex,
      tool_call_id: frame.toolCallId,
      error_info: frame.errorInfo,
    },
  };
  return cap([...items, item]);
}

export function appendReductionStarted(
  items: TranscriptItem[],
  frame: ReductionStartedFrame,
): TranscriptItem[] {
  const item: NoticeItem = {
    ...base(frame, `reduction-started-${frame.seq}-${frame.ordinal}`),
    kind: "notice",
    noticeKind: "compaction_reduction_started",
    payload: {
      message_index: frame.messageIndex,
      tool_call_id: frame.toolCallId,
      reason: frame.reason,
      original_tokens: frame.originalTokens,
      target_tokens: frame.targetTokens,
    },
  };
  return cap([...items, item]);
}

export function appendReductionApplied(
  items: TranscriptItem[],
  frame: ReductionAppliedFrame,
): TranscriptItem[] {
  const item: NoticeItem = {
    ...base(frame, `reduction-applied-${frame.seq}-${frame.ordinal}`),
    kind: "notice",
    noticeKind: "compaction_reduction_applied",
    payload: {
      message_index: frame.messageIndex,
      tool_call_id: frame.toolCallId,
      tokens: frame.tokens,
      original_tokens: frame.originalTokens,
      reducer: frame.reducer,
    },
  };
  return cap([...items, item]);
}

/** The most recent applied compaction card (the only undoable record). */
export function latestAppliedCompaction(
  items: TranscriptItem[],
): CompactionItem | null {
  for (let index = items.length - 1; index >= 0; index -= 1) {
    const item = items[index];
    if (item.kind === "compaction" && item.status === "applied") {
      return item;
    }
  }
  return null;
}

/** Drop one compaction card; returns the same array when it was absent. */
export function removeCompaction(
  items: TranscriptItem[],
  requestId: string,
): TranscriptItem[] {
  const index = items.findIndex(
    (item) => item.kind === "compaction" && item.requestId === requestId,
  );
  if (index < 0) return items;
  return [...items.slice(0, index), ...items.slice(index + 1)];
}

export function latestTerminalCompaction(
  items: TranscriptItem[],
): CompactionItem | null {
  for (let index = items.length - 1; index >= 0; index -= 1) {
    const item = items[index];
    if (
      item.kind === "compaction" &&
      (item.status === "applied" || item.status === "failed")
    ) {
      return item;
    }
  }
  return null;
}

export function noticeItem(frame: NoticeFrame): NoticeItem {
  return {
    ...base(frame, `notice-${frame.seq}-${frame.ordinal}-${frame.noticeKind}`),
    kind: "notice",
    noticeKind: frame.noticeKind,
    payload: frame.payload,
  };
}

export function appendNotice(items: TranscriptItem[], frame: NoticeFrame): TranscriptItem[] {
  return cap([...items, noticeItem(frame)]);
}

export function appendPendingInstructionNotices(
  items: TranscriptItem[],
  pending: readonly NoticeItem[] | undefined,
): TranscriptItem[] {
  if (!pending || pending.length === 0) return items;
  return cap([...items, ...pending]);
}

export function appendError(items: TranscriptItem[], frame: ErrorFrame): TranscriptItem[] {
  const item: ErrorItem = {
    ...base(frame, `error-${frame.seq}-${frame.ordinal}`),
    kind: "error",
    errorInfo: frame.errorInfo,
    code: frame.code,
    round: frame.round,
  };
  return cap([...items, item]);
}

/**
 * A round-level error from `agent.completed` is otherwise only stored in
 * `lastError`; make it visible without duplicating an `llm.failed` error that
 * already landed for the same round and code.
 */
export function appendCompletedError(
  items: TranscriptItem[],
  frame: CompletedFrame,
): TranscriptItem[] {
  const info = frame.errorInfo;
  if (frame.finish !== "error" || !info) return items;
  const duplicate = items.some(
    (item) =>
      item.kind === "error" &&
      item.round === frame.round &&
      item.errorInfo.code === info.code,
  );
  if (duplicate) return items;
  const item: ErrorItem = {
    ...base(frame, `error-${frame.seq}-${frame.ordinal}`),
    kind: "error",
    errorInfo: info,
    code: frame.code,
    round: frame.round,
  };
  return cap([...items, item]);
}
