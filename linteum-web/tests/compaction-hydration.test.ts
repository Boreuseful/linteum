import { describe, expect, it } from "vitest";
import {
  DEFAULT_LEFT_RAIL_WIDTH,
  DEFAULT_RIGHT_RAIL_WIDTH,
} from "../src/config";
import { reduce } from "../src/state/reducer";
import { INITIAL_CONFIGURATION } from "../src/state/configuration";
import type { ActiveSessionState, AppState } from "../src/state/types";
import { upsertCompaction } from "../src/state/transcript";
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

describe("compaction hydration and reconnect", () => {
  it("marks an unreachable started card interrupted after a completed replay", () => {
    const base = state({ active: {
      hydrating: false, busy: false, phase: "idle",
      transcript: upsertCompaction([], startedFrame()),
    } });
    const result = reduce(base, {
      type: "session/subscribed", sessionId: "sess-1", snapshotSeq: 0, frames: [],
    });
    expect(result.state.active?.transcript[0]).toMatchObject({
      kind: "compaction", status: "interrupted",
    });
  });

  it("does not mark interrupted while a gap resubscribe is pending", () => {
    const base = state({ active: {
      hydrating: true, busy: false, phase: "idle",
      transcript: upsertCompaction([], startedFrame()),
    } });
    const result = reduce(base, {
      type: "session/subscribed", sessionId: "sess-1", snapshotSeq: 0,
      frames: [{
        wire: "gap", seq: 2, ordinal: 0, replay: false, ephemeral: false,
        kind: "gap", fromSeq: 1, toSeq: 2,
      }],
    });
    expect(result.state.active?.transcript[0]).toMatchObject({ status: "started" });
    expect(result.effects.some(
      (e) => e.type === "command" && e.name === "session.subscribe",
    )).toBe(true);
  });

  it("clears the command banner on subscription and reconnect snapshot", () => {
    const result = reduce(state({ active: {
      compactionCommand: { state: "accepted", startedAt: 1 },
    } }), { type: "session/subscribed", sessionId: "sess-1", snapshotSeq: 0, frames: [] });
    expect(result.state.active?.compactionCommand).toBeNull();
  });

  it("marks started cards interrupted when the phase becomes idle", () => {
    const base = state({ active: {
      phase: "thinking", busy: true,
      transcript: upsertCompaction([], startedFrame()),
    } });
    const result = reduce(base, {
      type: "gateway/frame",
      frame: {
        wire: "phase.changed", seq: 3, ordinal: 0, replay: false, ephemeral: false,
        kind: "phase.changed", from: "thinking", to: "idle",
      },
    });
    expect(result.state.active?.transcript[0]).toMatchObject({ status: "interrupted" });
  });
});
