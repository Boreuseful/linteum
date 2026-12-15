import { describe, expect, it } from "vitest";
import {
  DEFAULT_LEFT_RAIL_WIDTH,
  DEFAULT_RIGHT_RAIL_WIDTH,
} from "../src/config";
import { reduce } from "../src/state/reducer";
import { INITIAL_CONFIGURATION } from "../src/state/configuration";
import type { ActiveSessionState, AppState } from "../src/state/types";
import type { ViewFrame } from "../src/protocol/frames";
import {
  appliedFrame, failedFrame, reductionAppliedFrame, reductionFailedFrame,
  reductionStartedFrame, startedFrame,
} from "./compaction-fixtures";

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

describe("compaction frame reducer", () => {
  it("inserts a started card and keeps the banner in compacting state", () => {
    const sent = reduce(state(), { type: "intent/compact" });
    const result = reduce(sent.state, { type: "gateway/frame", frame: startedFrame() });
    expect(result.state.active?.compactionCommand).toMatchObject({
      state: "accepted", stage: "compaction", requestId: "req-1",
    });
    expect(result.state.active?.transcript[0]).toMatchObject({
      kind: "compaction", status: "started",
    });
  });

  it("applies an automatic pressure frame without clearing streaming", () => {
    const base = state({ active: { streaming: { requestId: "r1", kind: "text", text: "x" } } });
    const started = reduce(base, {
      type: "gateway/frame", frame: startedFrame({ reason: "pressure" }),
    });
    const result = reduce(started.state, {
      type: "gateway/frame", frame: appliedFrame({ reason: "pressure" }),
    });
    const item = result.state.active?.transcript[0];
    expect(item).toMatchObject({
      kind: "compaction", status: "applied", summaryTokens: 4200,
    });
    expect(result.state.active?.streaming?.text).toBe("x");
    expect(result.state.active?.compactionCommand).toBeNull();
  });

  it("does not invalidate context on failure", () => {
    const base = state({ active: { context: { digest: "d" } as never } });
    const result = reduce(base, { type: "gateway/frame", frame: failedFrame() });
    expect(result.state.active?.context).not.toBeNull();
    expect(result.state.active?.transcript[0]).toMatchObject({
      kind: "compaction", status: "failed",
    });
  });

  it("keeps a reduction failure as a notice and marks the accepted command", () => {
    const sent = reduce(state(), { type: "intent/compact" });
    const accepted = reduce(sent.state, {
      type: "session/compactResult",
      result: { sessionId: "sess-1", requested: true, stage: "reduction" },
    });
    const result = reduce(accepted.state, {
      type: "gateway/frame",
      frame: reductionFailedFrame(),
    });
    expect(result.state.active?.transcript[0].kind).toBe("notice");
    expect(result.state.active?.compactionCommand).toMatchObject({
      state: "accepted", reductionFailed: true,
    });
  });

  it("keeps multiple automatic compaction cards", () => {
    const first = reduce(state(), {
      type: "gateway/frame", frame: startedFrame({ requestId: "a" }),
    });
    const firstDone = reduce(first.state, {
      type: "gateway/frame",
      frame: appliedFrame({ requestId: "a", reason: "pressure" }),
    });
    const second = reduce(firstDone.state, {
      type: "gateway/frame",
      frame: startedFrame({ requestId: "b", seq: 3, ordinal: 1 }),
    });
    expect(second.state.active?.transcript.filter(
      (i) => i.kind === "compaction",
    )).toHaveLength(2);
    expect(second.state.active?.compactionCommand).toBeNull();
  });

  it("keeps the initial overflow error when recovery compaction succeeds", () => {
    const initial: ViewFrame = {
      wire: "error", seq: 1, ordinal: 0, replay: false, ephemeral: false,
      kind: "error", code: "E_CONTEXT_OVERFLOW", round: 1,
      errorInfo: { code: "E_CONTEXT_OVERFLOW", message: "overflow" },
    };
    const errored = reduce(state(), { type: "gateway/frame", frame: initial });
    const started = reduce(errored.state, {
      type: "gateway/frame", frame: startedFrame({ reason: "overflow" }),
    });
    const applied = reduce(started.state, {
      type: "gateway/frame", frame: appliedFrame({ reason: "overflow" }),
    });
    expect(applied.state.active?.transcript.filter(
      (i) => i.kind === "error",
    )).toHaveLength(1);
    expect(applied.state.active?.transcript.some(
      (i) => i.kind === "compaction" && i.reason === "overflow",
    )).toBe(true);
  });

  it("adds a visible completed error once per round+code", () => {
    const completed = (round: number, code: string): ViewFrame => ({
      wire: "agent.completed", seq: 5, ordinal: 0, replay: false, ephemeral: false,
      kind: "agent.completed", round, finish: "error", code,
      errorInfo: { code, message: "overflow" }, recovered: false,
    });
    const once = reduce(state(), {
      type: "gateway/frame", frame: completed(3, "E_CONTEXT_OVERFLOW"),
    });
    const twice = reduce(once.state, {
      type: "gateway/frame", frame: completed(3, "E_CONTEXT_OVERFLOW"),
    });
    expect(once.state.active?.transcript.filter(
      (i) => i.kind === "error",
    )).toHaveLength(1);
    expect(twice.state.active?.transcript.filter(
      (i) => i.kind === "error",
    )).toHaveLength(1);
  });

  it("renders reduction progress as notices and invalidates context", () => {
    const base = state({ active: { context: { digest: "d" } as never } });
    const started = reduce(base, {
      type: "gateway/frame", frame: reductionStartedFrame(),
    });
    expect(started.state.active?.transcript[0]).toMatchObject({
      kind: "notice", noticeKind: "compaction_reduction_started",
    });
    const applied = reduce(started.state, {
      type: "gateway/frame", frame: reductionAppliedFrame(),
    });
    expect(applied.state.active?.transcript[1]).toMatchObject({
      kind: "notice", noticeKind: "compaction_reduction_applied",
    });
    expect(applied.state.active?.context).toBeNull();
  });

  it("ignores legacy compaction frames without side effects", () => {
    const sent = reduce(state(), { type: "intent/compact" });
    const started = reduce(sent.state, {
      type: "gateway/frame", frame: startedFrame(),
    });
    const legacy = reduce(started.state, {
      type: "gateway/frame", frame: appliedFrame({ requestId: undefined }),
    });
    expect(legacy.state.active?.compactionCommand).toMatchObject({
      state: "accepted", stage: "compaction",
    });
    expect(legacy.state.active?.transcript).toHaveLength(1);
  });
});
