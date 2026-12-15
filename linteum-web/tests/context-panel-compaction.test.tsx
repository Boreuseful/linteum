import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it } from "vitest";
import { store } from "../src/state/instance";
import { en } from "../src/strings";
import { ContextPanel } from "../src/ui/sidebar/panels/ContextPanel";
import { appliedFrame, startedFrame } from "./compaction-fixtures";

beforeEach(() => {
  store.dispatch({ type: "ui/locale", locale: "en" });
  store.dispatch({
    type: "gateway/hello",
    hello: { instance_id: "i", protocol: 1, features: ["context.compact"], limits: {} },
  });
  store.dispatch({ type: "intent/openSession", sessionId: "sess-1", info: null });
  store.dispatch({ type: "session/subscribed", sessionId: "sess-1", snapshotSeq: 0, frames: [] });
  store.dispatch({ type: "ui/selectPanel", panelId: "context" });
});

describe("context panel compaction block", () => {
  it("shows the latest terminal compaction and a compact action", () => {
    store.dispatch({ type: "gateway/frame", frame: startedFrame() });
    store.dispatch({ type: "gateway/frame", frame: appliedFrame() });
    const html = renderToStaticMarkup(<ContextPanel sessionId="sess-1" />);
    expect(html).toContain(en.chat.compactionAppliedTitle);
    expect(html).toContain("16");
    expect(html).toContain(en.slash.compact);
  });
});
