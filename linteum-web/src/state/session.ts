import type { SessionInfo, Usage } from "../protocol/commands";
import {
  FEATURE_CONTEXT_COMPACT,
  FEATURE_CONTEXT_COMPACT_MANAGE,
} from "../protocol/features";
import type { SnapshotData } from "../protocol/frames";
import { latestAppliedCompaction, markStartedInterrupted } from "./transcript";
import type { ActiveSessionState, AppState, TranscriptItem } from "./types";

/** The persisted profile alias, ignoring malformed metadata from old hosts. */
function metadataProfile(info: SessionInfo | null): string | null {
  const value = info?.metadata?.profile;
  return typeof value === "string" && value !== "" ? value : null;
}

export function initialActiveSession(
  id: string,
  info: SessionInfo | null,
): ActiveSessionState {
  return {
    id,
    info,
    phase: "idle",
    round: 0,
    busy: false,
    streaming: null,
    usage: {},
    boundModel: null,
    profile: metadataProfile(info),
    mode: null,
    contextDigest: null,
    lastError: null,
    lastSeq: 0,
    // Every new active session waits for its `session.subscribe` replay.
    hydrating: true,
    seen: new Set(),
    transcript: [],
    approvals: [],
    background: {},
    subagents: {},
    childSessions: [],
    modes: [],
    modesLoading: false,
    context: null,
    contextLoading: false,
    contextError: null,
    tasksLoading: false,
    compactionCommand: null,
    pendingInstructionNotices: [],
  };
}

export function mergeUsage(base: Usage, delta: Usage): Usage {
  const result: Usage = { ...base };
  for (const [key, value] of Object.entries(delta)) {
    if (typeof value === "number" && Number.isFinite(value)) {
      const current = typeof result[key] === "number" ? (result[key] as number) : 0;
      result[key] = current + value;
    } else if (!(key in result)) {
      result[key] = value;
    }
  }
  return result;
}

export function applySnapshot(
  active: ActiveSessionState,
  snapshot: SnapshotData,
): ActiveSessionState {
  const background: ActiveSessionState["background"] = {};
  for (const task of snapshot.background) {
    background[task.taskId] = task;
  }
  // A snapshot after a reconnect can report a binding that changed while the
  // socket was down; the cached context plan still embeds the old tool table.
  const modeChanged =
    active.mode?.id !== snapshot.mode?.id ||
    (active.mode?.digest ?? null) !== (snapshot.mode?.digest ?? null);
  return {
    ...active,
    phase: snapshot.phase,
    round: snapshot.round,
    busy: snapshot.busy,
    streaming: snapshot.streaming
      ? {
          requestId: snapshot.streaming.requestId,
          kind: snapshot.streaming.kind,
          text: snapshot.streaming.text,
        }
      : null,
    usage: snapshot.usage ?? {},
    boundModel: snapshot.boundModel,
    profile: snapshot.profile,
    mode: snapshot.mode,
    contextDigest: snapshot.contextDigest,
    lastError: snapshot.lastError,
    approvals: snapshot.approvals,
    background,
    lastSeq: Math.max(active.lastSeq, snapshot.lastSeq),
    compactionCommand: null,
    transcript:
      !active.hydrating && !snapshot.busy
        ? markStartedInterrupted(active.transcript)
        : active.transcript,
    ...(modeChanged
      ? { context: null, contextLoading: false, contextError: null }
      : {}),
  };
}

export type CompactBlockReason =
  | "offline"
  | "no_session"
  | "unsupported"
  | "replaying"
  | "subagent"
  | "in_flight"
  | "busy"
  | "not_idle"
  | "disabled";

export type CompactGate =
  | { ok: true }
  | { ok: false; reason: CompactBlockReason };

export function hasOpenCompaction(items: TranscriptItem[]): boolean {
  return items.some(
    (item) => item.kind === "compaction" && item.status === "started",
  );
}

export function canRequestCompaction(state: AppState): CompactGate {
  const active = state.active;
  if (state.connection.status !== "ready") {
    return { ok: false, reason: "offline" };
  }
  if (!active) return { ok: false, reason: "no_session" };
  if (!state.connection.features.includes(FEATURE_CONTEXT_COMPACT)) {
    return { ok: false, reason: "unsupported" };
  }
  if (active.hydrating) return { ok: false, reason: "replaying" };
  if (active.info?.kind === "subagent") {
    return { ok: false, reason: "subagent" };
  }
  if (
    active.compactionCommand &&
    active.compactionCommand.state !== "rejected"
  ) {
    return { ok: false, reason: "in_flight" };
  }
  if (active.busy) return { ok: false, reason: "busy" };
  if (active.phase !== "idle") return { ok: false, reason: "not_idle" };
  if (hasOpenCompaction(active.transcript)) {
    return { ok: false, reason: "in_flight" };
  }
  // Known policy that is not enabled disables the command outright; an
  // unknown policy keeps the server-side rejection as the fallback.
  if (active.context?.compaction?.enabled === false) {
    return { ok: false, reason: "disabled" };
  }
  return { ok: true };
}

export type UndoBlockReason =
  | "offline"
  | "no_session"
  | "unsupported"
  | "replaying"
  | "subagent"
  | "in_flight"
  | "busy"
  | "not_idle"
  | "not_latest";

export type UndoGate = { ok: true } | { ok: false; reason: UndoBlockReason };

/**
 * Gate for undoing the latest compaction (phase-3 design §8.1).
 *
 * The server is authoritative; this gate only hides an entry that cannot work
 * and keeps the four shared client conditions (feature + root + idle + latest)
 * aligned with the TUI and CLI.
 */
export function canUndoCompaction(
  state: AppState,
  requestId?: string,
): UndoGate {
  const active = state.active;
  if (state.connection.status !== "ready") {
    return { ok: false, reason: "offline" };
  }
  if (!active) return { ok: false, reason: "no_session" };
  if (!state.connection.features.includes(FEATURE_CONTEXT_COMPACT)) {
    return { ok: false, reason: "unsupported" };
  }
  if (!state.connection.features.includes(FEATURE_CONTEXT_COMPACT_MANAGE)) {
    return { ok: false, reason: "unsupported" };
  }
  if (active.hydrating) return { ok: false, reason: "replaying" };
  if (active.info?.kind === "subagent") {
    return { ok: false, reason: "subagent" };
  }
  if (
    active.compactionCommand &&
    active.compactionCommand.state !== "rejected"
  ) {
    return { ok: false, reason: "in_flight" };
  }
  if (active.busy) return { ok: false, reason: "busy" };
  if (active.phase !== "idle") return { ok: false, reason: "not_idle" };
  if (hasOpenCompaction(active.transcript)) {
    return { ok: false, reason: "in_flight" };
  }
  const pending = active.context?.compaction?.pending;
  if (pending === "compaction" || pending === "reduction") {
    return { ok: false, reason: "in_flight" };
  }
  const latest = latestAppliedCompaction(active.transcript);
  if (!latest || latest.status !== "applied") {
    return { ok: false, reason: "not_latest" };
  }
  if (requestId !== undefined && latest.requestId !== requestId) {
    return { ok: false, reason: "not_latest" };
  }
  return { ok: true };
}

export function finalizeHydrated(
  active: ActiveSessionState,
  { defer }: { defer: boolean },
): ActiveSessionState {
  const idle = active.phase === "idle" || active.phase === "paused";
  return {
    ...active,
    compactionCommand: null,
    transcript:
      !defer && !active.busy && idle
        ? markStartedInterrupted(active.transcript)
        : active.transcript,
  };
}

export function resetForNewInstance(active: ActiveSessionState): ActiveSessionState {
  return initialActiveSession(active.id, active.info);
}

export function phaseIsBusy(phase: string): boolean {
  return phase !== "idle" && phase !== "paused";
}
