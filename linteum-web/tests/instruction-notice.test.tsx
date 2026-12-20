import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it } from "vitest";
import { INITIAL_CONFIGURATION } from "../src/state/configuration";
import { store } from "../src/state/instance";
import { reduce } from "../src/state/reducer";
import { displayedTranscript } from "../src/state/transcript";
import type { NoticeItem, TranscriptItem } from "../src/state/types";
import { en, zhCN } from "../src/strings";
import {
  NoticeItemView,
  compactInstructionPath,
  noticeText,
} from "../src/ui/chat/items/NoticeItem";


function baseActive() {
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
    seen: new Set<string>(),
    transcript: [] as TranscriptItem[],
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

function baseState() {
  return {
    connection: {
      status: "ready" as const,
      url: "ws://127.0.0.1:8765/",
      instanceId: "instance-1",
      protocol: 1,
      features: [],
      limits: {},
      error: null,
      retryAt: null,
    },
    catalog: { items: [], loading: false, error: null },
    active: baseActive(),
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
      page: "chat" as const,
      theme: "dark" as const,
      locale: "en" as const,
      leftRailOpen: true,
      rightRailOpen: true,
      leftRailWidth: 280,
      rightRailWidth: 320,
      filePaneOpen: false,
      filePaneWidth: 460,
      filePanePosition: "outer" as const,
      openFiles: [],
      activeFilePath: null,
      panelMode: "stack" as const,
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

function item(payload: Record<string, unknown>): NoticeItem {
  return {
    kind: "notice",
    id: "notice-1",
    seq: 1,
    ordinal: 0,
    createdAt: 0,
    noticeKind: "instructions_injected",
    payload,
  };
}

beforeEach(() => {
  store.dispatch({ type: "ui/locale", locale: "en" });
});

describe("instruction injection notice", () => {
  it("renders injected file names in the reasoning style", () => {
    const html = renderToStaticMarkup(
      <NoticeItemView item={item({ files: ["AGENTS.md", "CLAUDE.md"] })} />,
    );
    expect(html).toContain("reasoning instruction-injection");
    expect(html).toContain("Injected AGENTS.md / CLAUDE.md");
    expect(html).not.toContain("tool-card");
    expect(html).not.toContain("notice-item");
  });

  it("uses the Chinese injection label and falls back to the standard file names", () => {
    store.dispatch({ type: "ui/locale", locale: "zh-CN" });
    const html = renderToStaticMarkup(<NoticeItemView item={item({})} />);
    expect(html).toContain(zhCN.chat.instructionsInjected.split("{files}")[0]);
    expect(html).toContain("AGENTS.md / CLAUDE.md");
    expect(noticeText(zhCN, "instructions_injected", { files: ["AGENTS.md"] })).toBe(
      "注入 AGENTS.md",
    );
  });

  it("shortens full paths to the file name or workspace-relative subdirectory", () => {
    expect(compactInstructionPath("~/.linteum/AGENTS.md", "/workspace")).toBe("AGENTS.md");
    expect(compactInstructionPath("$LINTEUM_HOME/CLAUDE.md", "/workspace")).toBe(
      "CLAUDE.md",
    );
    expect(
      compactInstructionPath("packages/app/AGENTS.md", "/repo/packages/app"),
    ).toBe("AGENTS.md");
    expect(
      compactInstructionPath("packages/app/sub/AGENTS.md", "/repo/packages/app"),
    ).toBe("sub/AGENTS.md");
    expect(
      compactInstructionPath("packages/app/AGENTS.md", "/workspace"),
    ).toBe("packages/app/AGENTS.md");
    expect(noticeText(en, "instructions_injected", {
      files: ["~/.linteum/AGENTS.md", "packages/app/CLAUDE.md"],
    }, "/repo/packages/app")).toBe("Injected AGENTS.md / CLAUDE.md");
  });


  it("holds a between-turn injection until the next user message", () => {
    const assistant: TranscriptItem = {
      kind: "assistant",
      id: "a1",
      seq: 10,
      ordinal: 0,
      createdAt: 0,
      text: "first answer",
      reasoning: "",
      streaming: false,
      interrupted: false,
      usage: {},
      cost: {},
      toolCalls: [],
    };
    const idleState = {
      ...baseState(),
      active: { ...baseActive(), phase: "idle", busy: false, transcript: [assistant] },
    };
    const afterNotice = reduce(idleState, {
      type: "gateway/frame",
      frame: {
        kind: "notice",
        wire: "notice",
        seq: 11,
        ordinal: 0,
        replay: true,
        ephemeral: false,
        noticeKind: "instructions_injected",
        payload: { files: ["AGENTS.md"] },
      },
    });
    expect(afterNotice.state.active?.transcript).toEqual([assistant]);
    expect(afterNotice.state.active?.pendingInstructionNotices).toHaveLength(1);
    const result = reduce(afterNotice.state, {
      type: "gateway/frame",
      frame: {
        kind: "user.message",
        wire: "user.message",
        seq: 12,
        ordinal: 0,
        replay: false,
        ephemeral: false,
        text: "second",
      },
    });
    const transcript = result.state.active?.transcript ?? [];
    expect(transcript.map((entry) => entry.kind)).toEqual([
      "assistant",
      "user",
      "notice",
    ]);
    expect(displayedTranscript(transcript)).toHaveLength(3);
  });

  it("keeps a mid-turn instruction notice inline in the current turn", () => {
    const user: TranscriptItem = {
      kind: "user",
      id: "u1",
      seq: 1,
      ordinal: 0,
      createdAt: 0,
      text: "do work",
    };
    const busyState = {
      ...baseState(),
      active: { ...baseActive(), phase: "awaiting_tools", busy: true, transcript: [user] },
    };
    const result = reduce(busyState, {
      type: "gateway/frame",
      frame: {
        kind: "notice",
        wire: "notice",
        seq: 2,
        ordinal: 0,
        replay: false,
        ephemeral: false,
        noticeKind: "instructions_injected",
        payload: { files: ["subdir/AGENTS.md"] },
      },
    });
    expect(result.state.active?.transcript.map((entry) => entry.kind)).toEqual([
      "user",
      "notice",
    ]);
    expect(result.state.active?.pendingInstructionNotices ?? []).toHaveLength(0);
  });

  it("holds baseline injection until the first user message", () => {
    const noticeFrame = {
      kind: "notice" as const,
      wire: "notice",
      seq: 1,
      ordinal: 0,
      replay: true,
      ephemeral: false,
      noticeKind: "instructions_injected",
      payload: { files: ["AGENTS.md"] },
    };
    const afterNotice = reduce(baseState(), {
      type: "gateway/frame",
      frame: noticeFrame,
    });
    expect(afterNotice.state.active?.transcript).toEqual([]);
    expect(afterNotice.state.active?.pendingInstructionNotices).toHaveLength(1);
    const result = reduce(afterNotice.state, {
      type: "gateway/frame",
      frame: {
        kind: "user.message",
        wire: "user.message",
        seq: 2,
        ordinal: 0,
        replay: false,
        ephemeral: false,
        text: "hello",
      },
    });
    const transcript = result.state.active?.transcript ?? [];
    expect(transcript.map((entry) => entry.kind)).toEqual(["user", "notice"]);
    expect(displayedTranscript(transcript)).toHaveLength(2);
    expect(result.state.active?.pendingInstructionNotices).toEqual([]);
  });
});
