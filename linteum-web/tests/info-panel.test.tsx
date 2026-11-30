import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it } from "vitest";
import { store } from "../src/state/instance";
import { en } from "../src/strings";
import { InfoPanel } from "../src/ui/sidebar/panels/InfoPanel";

beforeEach(() => {
  store.dispatch({ type: "ui/locale", locale: "en" });
  store.dispatch({
    type: "gateway/hello",
    hello: {
      instance_id: "instance-1",
      protocol: 1,
      features: ["session.profile"],
      limits: {},
    },
  });
  store.dispatch({
    type: "session/created",
    info: {
      session_id: "sess-info",
      created_at: 0,
      updated_at: 0,
      phase: "idle",
      round: 0,
      message_count: 0,
      last_seq: 0,
      metadata: { profile: "fast", profile_explicit: true },
    },
  });
});

describe("InfoPanel", () => {
  it("shows the profile alias next to the provider/model", () => {
    const html = renderToStaticMarkup(<InfoPanel sessionId="sess-info" />);
    expect(html).toContain(en.panel.profile);
    expect(html).toContain("fast");
  });
});
