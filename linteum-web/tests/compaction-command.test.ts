import { describe, expect, it } from "vitest";
import {
  DEFAULT_LEFT_RAIL_WIDTH,
  DEFAULT_RIGHT_RAIL_WIDTH,
} from "../src/config";
import { reduce } from "../src/state/reducer";
import { canRequestCompaction } from "../src/state/session";
import { INITIAL_CONFIGURATION } from "../src/state/configuration";
import type { ActiveSessionState, AppState } from "../src/state/types";
import { startedFrame } from "./compaction-fixtures";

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
  { features = ["context.compact"], active = {} }: {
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

describe("compaction command lifecycle", () => {
  it("sends one session.compact and clears the composer", () => {
    const result = reduce(state(), { type: "intent/compact" });
    expect(result.effects).toEqual([
      { type: "command", name: "session.compact", args: {}, sessionId: "sess-1" },
    ]);
    expect(result.state.active?.compactionCommand).toMatchObject({ state: "sending" });
  });

  it("rejects locally when the session is not idle", () => {
    const result = reduce(
      state({ active: { phase: "thinking", busy: true } }),
      { type: "intent/compact" },
    );
    expect(result.effects).toEqual([]);
    expect(result.state.active?.compactionCommand).toMatchObject({
      state: "rejected", reason: "busy",
    });
  });

  it("rejects gate reasons without sending a command", () => {
    const cases = [
      [{ active: { hydrating: true } }, "replaying"],
      [{ active: { phase: "thinking", busy: false } }, "not_idle"],
      [{ active: { info: { kind: "subagent" } as never } }, "subagent"],
      [{ active: { compactionCommand: { state: "accepted", startedAt: 1 } } }, "in_flight"],
    ] as const;
    for (const [override, reason] of cases) {
      const result = reduce(state(override), { type: "intent/compact" });
      expect(result.effects).toEqual([]);
      expect(result.state.active?.compactionCommand).toMatchObject({
        state: "rejected", reason,
      });
    }
    const unsupported = reduce(state({ features: [] }), { type: "intent/compact" });
    expect(unsupported.effects).toEqual([]);
    expect(unsupported.state.active?.compactionCommand).toMatchObject({
      state: "rejected", reason: "unsupported",
    });
  });

  it("accepts a reduction stage and keeps its context estimate", () => {
    const sent = reduce(state(), { type: "intent/compact" });
    const result = reduce(sent.state, {
      type: "session/compactResult",
      result: { sessionId: "sess-1", requested: true, stage: "reduction", contextTokens: 99 },
    });
    expect(result.state.active?.compactionCommand).toMatchObject({
      state: "accepted", stage: "reduction", contextTokens: 99,
    });
  });

  it("maps requested:false to a rejected banner", () => {
    const sent = reduce(state(), { type: "intent/compact" });
    const result = reduce(sent.state, {
      type: "session/compactResult",
      result: { sessionId: "sess-1", requested: false, reason: "nothing_to_compact" },
    });
    expect(result.state.active?.compactionCommand).toMatchObject({
      state: "rejected", reason: "nothing_to_compact",
    });
  });

  it("ignores a result that arrives after a started frame", () => {
    const sent = reduce(state(), { type: "intent/compact" });
    const started = reduce(sent.state, { type: "gateway/frame", frame: startedFrame() });
    const late = reduce(started.state, {
      type: "session/compactResult",
      result: { sessionId: "sess-1", requested: true, stage: "compaction" },
    });
    expect(late.state.active?.compactionCommand).toMatchObject({
      state: "accepted", stage: "compaction", requestId: "req-1",
    });
  });

  it("times out an accepted banner and dismisses matching banners only", () => {
    const sent = reduce(state(), { type: "intent/compact" });
    const accepted = reduce(sent.state, {
      type: "session/compactResult",
      result: { sessionId: "sess-1", requested: true, stage: "reduction" },
    });
    const startedAt = accepted.state.active?.compactionCommand?.startedAt ?? 0;
    const timed = reduce(accepted.state, { type: "session/compactTimeout", startedAt });
    expect(timed.state.active?.compactionCommand).toMatchObject({
      state: "not_started", reason: "not_started", timedOut: true,
    });
    expect(timed.state.ui.activity.at(-1)?.kind).toBe("notice");
    const fresh = reduce(timed.state, {
      type: "session/compactDismiss", startedAt: startedAt - 1,
    });
    expect(fresh.state.active?.compactionCommand).not.toBeNull();
    const dismissed = reduce(timed.state, {
      type: "session/compactDismiss",
      startedAt: timed.state.active?.compactionCommand?.startedAt ?? 0,
    });
    expect(dismissed.state.active?.compactionCommand).toBeNull();
  });

  it("maps a command error and ignores it after the banner was cleared", () => {
    const sent = reduce(state(), { type: "intent/compact" });
    const failed = reduce(sent.state, {
      type: "gateway/commandFailed",
      name: "session.compact",
      sessionId: "sess-1",
      error: { code: "E_BUSY", message: "busy", retryable: true },
    });
    expect(failed.state.active?.compactionCommand).toMatchObject({
      state: "rejected", code: "E_BUSY", retryable: true,
    });
    const started = reduce(sent.state, { type: "gateway/frame", frame: startedFrame() });
    const late = reduce(started.state, {
      type: "gateway/commandFailed",
      name: "session.compact",
      sessionId: "sess-1",
      error: { code: "E_BUSY", message: "busy" },
    });
    expect(late.state.active?.compactionCommand).toMatchObject({
      state: "accepted", stage: "compaction", requestId: "req-1",
    });
  });

  it("maps a local rejected action", () => {
    const result = reduce(state(), { type: "session/compactRejected", reason: "args" });
    expect(result.state.active?.compactionCommand).toMatchObject({
      state: "rejected", reason: "args",
    });
  });

  it("disables the command when the known policy is off", () => {
    const result = canRequestCompaction(state({
      active: {
        context: {
          session_id: "sess-1", kind: "root", phase: "idle", round: 0,
          source: "live", system_blocks_included: false, digest: "d",
          estimated_tokens: 10, messages: [], messages_total: 0,
          offset: 0, next_offset: 0, has_more: false, truncated: false,
          tools: [],
          compaction: { enabled: false, policy: "passthrough" },
        },
      },
    }));
    expect(result).toEqual({ ok: false, reason: "disabled" });
  });
});
