import { describe, expect, it } from "vitest";
import {
  DEFAULT_LEFT_RAIL_WIDTH,
  DEFAULT_RIGHT_RAIL_WIDTH,
} from "../src/config";
import { reduce } from "../src/state/reducer";
import { canUndoCompaction } from "../src/state/session";
import { INITIAL_CONFIGURATION } from "../src/state/configuration";
import type { ActiveSessionState, AppState, CompactionItem } from "../src/state/types";
import { appliedFrame, removedFrame, startedFrame } from "./compaction-fixtures";

function activeSession(): ActiveSessionState {
  return {
    id: "sess-1",
    info: null,
    phase: "idle",
    round: 0,
    busy: false,
    streaming: null,
    usage: {},
    boundModel: null,
    profile: null,
    mode: null,
    contextDigest: null,
    lastError: null,
    lastSeq: 0,
    hydrating: false,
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
  };
}

function state(
  { features = ["context.compact", "context.compact.manage"], active = {} }: {
    features?: string[];
    active?: Partial<ActiveSessionState>;
  } = {},
): AppState {
  return {
    connection: {
      status: "ready",
      url: "ws://127.0.0.1:8765/",
      instanceId: "instance-1",
      protocol: 1,
      features,
      limits: {},
      error: null,
      retryAt: null,
    },
    catalog: { items: [], loading: false, error: null },
    active: { ...activeSession(), ...active },
    plugins: {
      items: [],
      loading: false,
      manage: false,
      allow: null,
      applying: false,
      lastApply: null,
      error: null,
      pendingId: null,
      lastAction: null,
    },
    configuration: INITIAL_CONFIGURATION,
    ui: {
      page: "chat",
      theme: "dark",
      locale: "en",
      leftRailOpen: true,
      rightRailOpen: true,
      leftRailWidth: DEFAULT_LEFT_RAIL_WIDTH,
      rightRailWidth: DEFAULT_RIGHT_RAIL_WIDTH,
      filePaneOpen: false,
      filePaneWidth: 460,
      filePanePosition: "outer",
      openFiles: [],
      activeFilePath: null,
      panelMode: "stack",
      openPanels: {},
      activePanelId: null,
      overlays: [],
      composer: "",
      activityOpen: false,
      activity: [],
      artifacts: {},
    },
  };
}

function appliedItem(requestId: string): CompactionItem {
  return {
    kind: "compaction", id: `compaction-${requestId}`, seq: 1, ordinal: 0,
    createdAt: 0, status: "applied", requestId, fromIndex: 12, toIndex: 28,
    summary: "## Summary", reason: "manual", fallback: false, errorInfo: null,
  };
}

function withApplied(base: AppState, requestId = "req-1"): AppState {
  return {
    ...base,
    active: base.active
      ? {
          ...base.active,
          transcript: [appliedItem(requestId)],
        }
      : null,
  };
}

describe("compaction undo gate", () => {
  it("allows undo only for the latest applied card on an idle root session", () => {
    const base = withApplied(state());
    expect(canUndoCompaction(base, "req-1")).toEqual({ ok: true });
    expect(canUndoCompaction(base)).toEqual({ ok: true });
  });

  it("rejects the missing feature and connection states", () => {
    expect(canUndoCompaction(withApplied(state({ features: ["context.compact"] })), "req-1"))
      .toEqual({ ok: false, reason: "unsupported" });
    const offline = state();
    offline.connection = { ...offline.connection, status: "closed" };
    expect(canUndoCompaction(withApplied(offline), "req-1"))
      .toEqual({ ok: false, reason: "offline" });
    const noSession = state();
    noSession.active = null;
    expect(canUndoCompaction(noSession, "req-1"))
      .toEqual({ ok: false, reason: "no_session" });
  });

  it("rejects hydrating and subagent sessions", () => {
    expect(canUndoCompaction(withApplied(state({ active: { hydrating: true } })), "req-1"))
      .toEqual({ ok: false, reason: "replaying" });
    expect(canUndoCompaction(
      withApplied(state({ active: { info: { kind: "subagent" } as never } })),
      "req-1",
    )).toEqual({ ok: false, reason: "subagent" });
  });

  it("rejects non-idle and busy sessions", () => {
    expect(canUndoCompaction(
      withApplied(state({ active: { phase: "thinking", busy: true } })),
      "req-1",
    )).toEqual({ ok: false, reason: "busy" });
    expect(canUndoCompaction(
      withApplied(state({ active: { phase: "thinking", busy: false } })),
      "req-1",
    )).toEqual({ ok: false, reason: "not_idle" });
  });

  it("rejects open or pending compaction work", () => {
    const open = withApplied(state());
    open.active!.transcript = [
      ...open.active!.transcript,
      {
        kind: "compaction", id: "compaction-open", seq: 2, ordinal: 0,
        createdAt: 0, status: "started", requestId: "req-open", fallback: false,
      },
    ];
    expect(canUndoCompaction(open, "req-1"))
      .toEqual({ ok: false, reason: "in_flight" });
    expect(canUndoCompaction(
      withApplied(state({
        active: { compactionCommand: { state: "removing", startedAt: 1 } },
      })),
      "req-1",
    )).toEqual({ ok: false, reason: "in_flight" });
    expect(canUndoCompaction(
      withApplied(state({
        active: {
          context: { compaction: { pending: "compaction" } } as never,
        },
      })),
      "req-1",
    )).toEqual({ ok: false, reason: "in_flight" });
  });

  it("rejects an older record and a request that is not the latest", () => {
    const base = withApplied(state());
    base.active!.transcript = [
      appliedItem("req-1"),
      appliedItem("req-2"),
    ];
    expect(canUndoCompaction(base, "req-1"))
      .toEqual({ ok: false, reason: "not_latest" });
    expect(canUndoCompaction(base, "req-2")).toEqual({ ok: true });
  });
});

describe("compaction undo command lifecycle", () => {
  it("sends session.compaction.delete_last with the request id", () => {
    const base = withApplied(state());
    const result = reduce(base, {
      type: "intent/undoCompaction",
      requestId: "req-1",
    });
    expect(result.effects).toEqual([{
      type: "command",
      name: "session.compaction.delete_last",
      args: { request_id: "req-1" },
      sessionId: "sess-1",
    }]);
    expect(result.state.active?.compactionCommand).toMatchObject({
      state: "removing", requestId: "req-1",
    });
  });

  it("omits the request id when undoing the latest record", () => {
    const result = reduce(withApplied(state()), { type: "intent/undoCompaction" });
    expect(result.effects[0]).toMatchObject({
      type: "command",
      name: "session.compaction.delete_last",
      args: {},
    });
  });

  it("does not send when the local gate rejects", () => {
    const result = reduce(withApplied(state({ features: [] })), {
      type: "intent/undoCompaction",
      requestId: "req-1",
    });
    expect(result.effects).toEqual([]);
    expect(result.state.active?.compactionCommand).toMatchObject({
      state: "rejected", reason: "unsupported",
    });
  });

  it("removes the card and clears the context after removed:true", () => {
    const sent = reduce(withApplied(state()), {
      type: "intent/undoCompaction",
      requestId: "req-1",
    });
    const result = reduce(sent.state, {
      type: "session/deleteLastCompactionResult",
      result: {
        sessionId: "sess-1", removed: true, requestId: "req-1",
        fromIndex: 12, toIndex: 28,
      },
    });
    expect(result.state.active?.transcript).toEqual([]);
    expect(result.state.active?.context).toBeNull();
    expect(result.state.active?.compactionCommand).toBeNull();
    expect(result.state.ui.activity.at(-1)?.message)
      .toContain("Compaction undone. Trimmed tool output remains trimmed.");
  });

  it("keeps the card and reports not_latest as a refreshable result", () => {
    const sent = reduce(withApplied(state()), {
      type: "intent/undoCompaction",
      requestId: "req-1",
    });
    const result = reduce(sent.state, {
      type: "session/deleteLastCompactionResult",
      result: { sessionId: "sess-1", removed: false, reason: "not_latest" },
    });
    expect(result.state.active?.transcript[0]).toMatchObject({
      kind: "compaction", status: "applied",
    });
    expect(result.state.active?.compactionCommand).toMatchObject({
      state: "rejected", reason: "not_latest",
    });
    expect(result.state.ui.activity.at(-1)?.message)
      .toContain("compaction list changed");
  });

  it("maps a command error to the removal banner", () => {
    const sent = reduce(withApplied(state()), {
      type: "intent/undoCompaction",
      requestId: "req-1",
    });
    const result = reduce(sent.state, {
      type: "gateway/commandFailed",
      name: "session.compaction.delete_last",
      sessionId: "sess-1",
      error: { code: "E_BUSY", message: "busy", retryable: true },
    });
    expect(result.state.active?.compactionCommand).toMatchObject({
      state: "rejected", code: "E_BUSY", retryable: true,
    });
  });
});

describe("compaction.removed frames", () => {
  it("removes the applied card, clears context and shows the reductions notice", () => {
    const base = withApplied(state());
    const result = reduce(base, {
      type: "gateway/frame",
      frame: removedFrame(),
    });
    expect(result.state.active?.transcript).toEqual([]);
    expect(result.state.active?.context).toBeNull();
    expect(result.state.ui.activity.at(-1)?.message)
      .toContain("Compaction undone. Trimmed tool output remains trimmed.");
  });

  it("is idempotent for duplicate removal frames", () => {
    const first = reduce(withApplied(state()), {
      type: "gateway/frame",
      frame: removedFrame(),
    });
    const second = reduce(first.state, {
      type: "gateway/frame",
      frame: removedFrame({ seq: 9 }),
    });
    expect(second.state.active?.transcript).toEqual([]);
  });

  it("replays applied followed by removed without resurrecting the card", () => {
    const applied = reduce(state(), {
      type: "gateway/frame",
      frame: appliedFrame(),
    });
    const removed = reduce(applied.state, {
      type: "gateway/frame",
      frame: removedFrame(),
    });
    expect(removed.state.active?.transcript).toEqual([]);
  });

  it("does not let a late frame resurrect a removed record", () => {
    const removed = reduce(withApplied(state()), {
      type: "gateway/frame",
      frame: removedFrame(),
    });
    const replayed = reduce(removed.state, {
      type: "gateway/frame",
      frame: startedFrame({ seq: 10 }),
    });
    expect(replayed.state.active?.transcript.some(
      (item) => item.kind === "compaction",
    )).toBe(false);
  });
});
