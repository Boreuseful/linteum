import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it } from "vitest";
import { store } from "../src/state/instance";
import { en } from "../src/strings";
import { CompactionSummaryDialog } from "../src/ui/overlays/CompactionSummaryDialog";
import { appliedFrame } from "./compaction-fixtures";

function open(
  sessionId: string,
  requestId: string,
  summary?: string,
  summaryArtifact?: string,
) {
  store.dispatch({ type: "ui/locale", locale: "en" });
  store.dispatch({
    type: "gateway/hello",
    hello: { instance_id: "i", protocol: 1, features: ["context.compact"], limits: {} },
  });
  store.dispatch({ type: "intent/openSession", sessionId, info: null });
  store.dispatch({ type: "session/subscribed", sessionId, snapshotSeq: 0, frames: [] });
  store.dispatch({
    type: "gateway/frame",
    frame: appliedFrame({ requestId, summary, summaryArtifact }),
  });
  return `compaction-${requestId}`;
}

function artifactChunk(ref: string, text: string) {
  return {
    wire: "artifact.chunk", seq: 9, ordinal: 0, replay: false, ephemeral: false,
    kind: "artifact.chunk" as const,
    chunk: {
      ref, offset: 0, limit: 65536, size: text.length, encoding: "base64",
      data: btoa(text), eof: true, bytes: text.length,
    },
  };
}

beforeEach(() => {
  store.dispatch({ type: "ui/locale", locale: "en" });
});

describe("compaction summary dialog", () => {
  it("renders the inline summary as Markdown", () => {
    const id = open("sess-summary-1", "req-summary-1", "## Summary\n\n- item");
    const html = renderToStaticMarkup(
      <CompactionSummaryDialog itemId={id} onClose={() => undefined} />,
    );
    expect(html).toContain("<h2>Summary</h2>");
    expect(html).toContain("item");
    expect(html).toContain(en.overlays.compactionSummaryCopy);
  });

  it("shows an empty state without a summary", () => {
    const id = open("sess-summary-2", "req-summary-2", undefined);
    const html = renderToStaticMarkup(
      <CompactionSummaryDialog itemId={id} onClose={() => undefined} />,
    );
    expect(html).toContain(en.overlays.compactionSummaryEmpty);
  });

  it("prefers the full summary artifact over the inline preview", () => {
    const id = open(
      "sess-summary-3", "req-summary-3", "## Preview", "art:full",
    );
    store.dispatch({
      type: "gateway/frame",
      frame: artifactChunk("art:full", "## Full summary"),
    });
    const html = renderToStaticMarkup(
      <CompactionSummaryDialog itemId={id} onClose={() => undefined} />,
    );
    expect(html).toContain("<h2>Full summary</h2>");
    expect(html).not.toContain("<h2>Preview</h2>");
  });
});
