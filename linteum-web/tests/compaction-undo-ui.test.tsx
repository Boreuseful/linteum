import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it } from "vitest";
import { store } from "../src/state/instance";
import { en } from "../src/strings";
import type { CompactionItem } from "../src/state/types";
import { CompactionItemView } from "../src/ui/chat/items/CompactionItem";
import { CompactionUndoDialog } from "../src/ui/overlays/CompactionUndoDialog";
import { appliedFrame } from "./compaction-fixtures";

const item: CompactionItem = {
  kind: "compaction", id: "compaction-req-1", seq: 1, ordinal: 0,
  createdAt: 0, status: "applied", requestId: "req-1",
  fromIndex: 12, toIndex: 28, summary: "## Summary", reason: "manual",
  fallback: false, errorInfo: null,
};

let instance = 0;

function activate(features: string[], sessionId: string) {
  instance += 1;
  store.dispatch({
    type: "gateway/hello",
    hello: {
      instance_id: `instance-${instance}`,
      protocol: 1,
      features,
      limits: {},
    },
  });
  store.dispatch({ type: "intent/openSession", sessionId });
  store.dispatch({
    type: "session/subscribed",
    sessionId,
    snapshotSeq: 0,
    frames: [appliedFrame({ sessionId })],
  });
}

beforeEach(() => {
  store.dispatch({ type: "ui/locale", locale: "en" });
});

describe("compaction undo entry", () => {
  it("shows Undo on the latest applied card when the feature is present", () => {
    activate(
      ["context.compact", "context.compact.manage"],
      "sess-manage",
    );
    const html = renderToStaticMarkup(<CompactionItemView item={item} />);
    expect(html).toContain(en.chat.compactionUndo);
  });

  it("hides Undo on a gateway without the manage feature", () => {
    activate(["context.compact"], "sess-legacy");
    const html = renderToStaticMarkup(<CompactionItemView item={item} />);
    expect(html).not.toContain(en.chat.compactionUndo);
  });

  it("renders the confirmation copy", () => {
    const html = renderToStaticMarkup(
      <CompactionUndoDialog requestId="req-1" onClose={() => undefined} />,
    );
    expect(html).toContain(en.chat.compactionUndoTitle);
    expect(html).toContain(en.chat.compactionUndoBody);
    expect(html).toContain(en.chat.compactionUndoConfirm);
    expect(html).toContain(en.chat.compactionUndoCancel);
  });
});
