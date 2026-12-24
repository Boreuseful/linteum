import { describe, expect, it } from "vitest";
import type { FrameEnvelope } from "../src/protocol/envelope";
import {
  attachmentAdmitArgs,
  attachmentUploadArgs,
  userMessageArgs,
} from "../src/protocol/commands";
import { parseFrame } from "../src/protocol/frames";
import { reduce } from "../src/state/reducer";
import type { AppState } from "../src/state/types";

function frame(
  name: string,
  payload: Record<string, unknown>,
): FrameEnvelope {
  return {
    v: 1,
    kind: "frame",
    id: "f-1",
    frame: name,
    payload,
    ephemeral: false,
    replay: false,
    ordinal: 0,
    seq: 1,
  };
}

function state(): AppState {
  return {
    connection: {
      status: "ready",
      url: "ws://127.0.0.1:8765/",
      instanceId: "i",
      protocol: 1,
      features: ["attachments.user"],
      limits: { max_command_bytes: 262144 },
      error: null,
      retryAt: null,
    },
    catalog: { items: [], loading: false, error: null },
    active: {
      id: "s1",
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
    },
    plugins: {
      items: [], loading: false, error: null, manage: false, allow: null,
      pendingId: null, lastAction: null, applying: false, lastApply: null,
      loaded: false,
    },
    configuration: {} as AppState["configuration"],
    ui: {
      page: "chat",
      theme: "system",
      locale: "en",
      leftRailOpen: true,
      rightRailOpen: true,
      leftRailWidth: 240,
      rightRailWidth: 300,
      filePaneOpen: false,
      filePaneWidth: 320,
      filePanePosition: "outer",
      openFiles: [],
      activeFilePath: null,
      panelMode: "stack",
      openPanels: {},
      activePanelId: null,
      overlays: [],
      composer: "hello",
      activityOpen: false,
      activity: [],
      artifacts: {},
    },
  } as AppState;
}

describe("user image protocol", () => {
  it("parses user.message content blocks", () => {
    const parsed = parseFrame(frame("user.message", {
      text: "look",
      content: [
        { type: "text", text: "look" },
        {
          type: "image", ref: "art:" + "a".repeat(64), mime: "image/png",
          bytes: 10, width: 1, height: 1, name: "chart.png",
        },
      ],
    }));
    expect(parsed?.kind).toBe("user.message");
    if (parsed?.kind === "user.message") {
      expect(parsed.content).toHaveLength(2);
      expect(parsed.content?.[1]).toMatchObject({
        type: "image", ref: "art:" + "a".repeat(64), name: "chart.png",
      });
    }
  });

  it("builds attachment and content commands", () => {
    expect(attachmentAdmitArgs("aGk=", "a.png")).toEqual({
      data: "aGk=", name: "a.png",
    });
    expect(attachmentUploadArgs("u1", "aGk=", false, "a.png")).toEqual({
      upload_id: "u1", data: "aGk=", eof: false, name: "a.png",
    });
    expect(userMessageArgs("hi", "m1")).toEqual({
      text: "hi", client_message_id: "m1",
    });
    expect(userMessageArgs("", "m1", [{ type: "image", ref: "art:x" }])).toEqual({
      content: [{ type: "image", ref: "art:x" }], client_message_id: "m1",
    });
  });

  it("intent/send emits a content user.message command", () => {
    const block = {
      type: "image", ref: "art:" + "b".repeat(64), mime: "image/png",
      bytes: 10, width: 1, height: 1,
    };
    const result = reduce(state(), {
      type: "intent/send",
      text: "",
      content: [block],
    });
    expect(result.state.ui.composer).toBe("");
    expect(result.effects[0]).toMatchObject({
      type: "command",
      name: "user.message",
      args: { content: [block] },
      sessionId: "s1",
    });
  });
});
