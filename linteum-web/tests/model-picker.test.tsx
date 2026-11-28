import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it } from "vitest";
import type { ConfigFieldValue, ConfigGetResult } from "../src/protocol/commands";
import type { ViewFrame } from "../src/protocol/frames";
import { store } from "../src/state/instance";
import { en } from "../src/strings";
import { TopBar } from "../src/ui/layout/TopBar";
import { ModelPicker } from "../src/ui/overlays/ModelPicker";

function fieldValue(value: unknown): ConfigFieldValue {
  return { value, source: "file", secret: false, set: true, masked: null };
}

function configResult(
  fields: Record<string, ConfigFieldValue> = {
    "agent.profiles": fieldValue({
      alpha: { provider: "openai", model: "gpt-4o" },
      beta: { provider: "anthropic", model: "claude-sonnet" },
    }),
    "agent.default_profile": fieldValue("alpha"),
  },
): ConfigGetResult {
  return {
    revision: "rev-1",
    path: "/home/user/config.yaml",
    exists: true,
    manage: true,
    writable: true,
    schema: null,
    fields,
    runtimeScopes: {},
    issues: [],
  };
}

function connect(features: string[] = ["session.profile"]): void {
  store.dispatch({
    type: "gateway/hello",
    hello: { instance_id: "instance-1", protocol: 1, features, limits: {} },
  });
}

function loadConfig(fields?: Record<string, ConfigFieldValue>): void {
  store.dispatch({ type: "configuration/loaded", result: configResult(fields) });
}

function openSession(id: string, metadata?: Record<string, unknown>): void {
  store.dispatch({
    type: "session/created",
    info: {
      session_id: id,
      created_at: 0,
      updated_at: 0,
      phase: "idle",
      round: 0,
      message_count: 0,
      last_seq: 0,
      metadata,
    },
  });
}

function phaseFrame(sessionId: string, to: string): ViewFrame {
  return {
    kind: "phase.changed",
    wire: "phase.changed",
    seq: 1,
    ordinal: 0,
    replay: false,
    ephemeral: false,
    sessionId,
    from: "idle",
    to,
  };
}

function approvalFrame(sessionId: string): ViewFrame {
  return {
    kind: "approval.required",
    wire: "approval.required",
    seq: 2,
    ordinal: 0,
    replay: false,
    ephemeral: false,
    sessionId,
    approval: { callId: "call-1", name: "bash" },
  };
}

function assistantFrame(sessionId: string, provider: string, model: string): ViewFrame {
  return {
    kind: "assistant.message",
    wire: "assistant.message",
    seq: 3,
    ordinal: 0,
    replay: false,
    ephemeral: false,
    sessionId,
    text: "hi",
    reasoning: "",
    toolCalls: [],
    finish: "stop",
    usage: {},
    cost: {},
    provider,
    model,
    round: 1,
    interrupted: false,
  };
}

function disabledCount(html: string): number {
  return (html.match(/disabled=""/g) ?? []).length;
}

beforeEach(() => {
  store.dispatch({ type: "ui/locale", locale: "en" });
  connect();
  loadConfig();
});

describe("ModelPicker", () => {
  it("lists the profile catalogue with its provider/model", () => {
    openSession("sess-profiles", { profile: "beta" });
    const html = renderToStaticMarkup(<ModelPicker onClose={() => undefined} />);
    expect(html).toContain("alpha");
    expect(html).toContain("beta");
    expect(html).toContain("openai");
    expect(html).toContain("gpt-4o");
    expect(html).toContain("anthropic");
    expect(html).toContain("claude-sonnet");
  });

  it("marks the default profile and the current session profile", () => {
    openSession("sess-markers", { profile: "beta" });
    const html = renderToStaticMarkup(<ModelPicker onClose={() => undefined} />);
    const alpha = html.indexOf(">alpha<");
    const defaultBadge = html.indexOf(`>${en.overlays.defaultBadge}<`);
    const beta = html.indexOf(">beta<");
    const currentBadge = html.indexOf(`>${en.overlays.currentBadge}<`);
    expect(alpha).toBeGreaterThanOrEqual(0);
    expect(defaultBadge).toBeGreaterThan(alpha);
    expect(defaultBadge).toBeLessThan(beta);
    expect(currentBadge).toBeGreaterThan(beta);
  });

  it("disables every profile while the session is busy", () => {
    openSession("sess-busy", { profile: "alpha" });
    store.dispatch({ type: "gateway/frame", frame: phaseFrame("sess-busy", "thinking") });
    const html = renderToStaticMarkup(<ModelPicker onClose={() => undefined} />);
    expect(disabledCount(html)).toBe(2);
    expect(html).toContain(en.overlays.profileBusyHint);
  });

  it("disables every profile while the session is paused", () => {
    openSession("sess-paused", { profile: "alpha" });
    store.dispatch({ type: "gateway/frame", frame: phaseFrame("sess-paused", "paused") });
    const html = renderToStaticMarkup(<ModelPicker onClose={() => undefined} />);
    expect(disabledCount(html)).toBe(2);
    expect(html).toContain(en.overlays.profileBusyHint);
  });

  it("disables every profile while a tool call is pending", () => {
    openSession("sess-pending", { profile: "alpha" });
    store.dispatch({
      type: "gateway/frame",
      frame: {
        kind: "snapshot",
        wire: "snapshot",
        seq: 4,
        ordinal: 0,
        replay: true,
        ephemeral: false,
        sessionId: "sess-pending",
        snapshot: {
          lastSeq: 4,
          phase: "idle",
          round: 0,
          busy: false,
          pending: ["call-1"],
          streaming: null,
          approvals: [],
          usage: {},
          boundModel: null,
          profile: "alpha",
          mode: null,
          contextDigest: null,
          lastError: null,
          background: [],
          backgroundRunning: 0,
          backgroundTaskIds: [],
        },
      },
    });
    const html = renderToStaticMarkup(<ModelPicker onClose={() => undefined} />);
    expect(disabledCount(html)).toBe(2);
    expect(html).toContain(en.overlays.profileBusyHint);
  });

  it("disables every profile while an approval is pending", () => {
    openSession("sess-approval", { profile: "alpha" });
    store.dispatch({ type: "gateway/frame", frame: approvalFrame("sess-approval") });
    const html = renderToStaticMarkup(<ModelPicker onClose={() => undefined} />);
    expect(disabledCount(html)).toBe(2);
  });

  it("disables every profile while disconnected", () => {
    openSession("sess-offline", { profile: "alpha" });
    store.dispatch({ type: "gateway/status", status: "closed" });
    const html = renderToStaticMarkup(<ModelPicker onClose={() => undefined} />);
    expect(disabledCount(html)).toBe(2);
    expect(html).toContain(en.overlays.profileOfflineHint);
  });

  it("keeps the profiles enabled when idle and connected", () => {
    openSession("sess-idle", { profile: "alpha" });
    const html = renderToStaticMarkup(<ModelPicker onClose={() => undefined} />);
    expect(disabledCount(html)).toBe(0);
  });

  it("points at the settings page when no profile is configured", () => {
    loadConfig({ "agent.profiles": fieldValue({}) });
    const html = renderToStaticMarkup(<ModelPicker onClose={() => undefined} />);
    expect(html).toContain(en.overlays.noProfiles);
  });
});

describe("TopBar model button", () => {
  it("shows the current profile and opens the picker on supported gateways", () => {
    connect(["session.profile"]);
    loadConfig();
    openSession("sess-topbar", { profile: "beta" });
    const html = renderToStaticMarkup(<TopBar />);
    expect(html).toContain(">beta<");
    expect(html).toContain(en.commands.pickModel);
  });

  it("shows a select-model label when the session has no profile", () => {
    connect(["session.profile"]);
    loadConfig();
    openSession("sess-topbar-unset");
    const html = renderToStaticMarkup(<TopBar />);
    expect(html).toContain(en.overlays.modelSelectLabel);
    expect(html).toContain(en.commands.pickModel);
  });

  it("keeps the read-only bound model on gateways without the feature", () => {
    connect([]);
    loadConfig();
    openSession("sess-topbar-old");
    store.dispatch({
      type: "gateway/frame",
      frame: assistantFrame("sess-topbar-old", "openai", "gpt-old"),
    });
    const html = renderToStaticMarkup(<TopBar />);
    expect(html).toContain("openai/gpt-old");
    expect(html).not.toContain(en.overlays.modelSelectLabel);
    expect(html).not.toContain(en.commands.pickModel);
  });
});
