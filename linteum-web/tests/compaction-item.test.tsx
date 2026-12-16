import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it } from "vitest";
import { store } from "../src/state/instance";
import { en } from "../src/strings";
import { compactionMessageCount } from "../src/state/transcript";
import type { CompactionItem } from "../src/state/types";
import { CompactionItemView, compactionReasonLabel } from "../src/ui/chat/items/CompactionItem";

const base: CompactionItem = {
  kind: "compaction", id: "c1", seq: 1, ordinal: 0, createdAt: 0,
  status: "applied", requestId: "req-1", fromIndex: 12, toIndex: 28,
  rangeTokens: 42300, freedTokens: 37910, summaryTokens: 4200,
  checkpointTokens: 4390, summary: "## Summary", reason: "manual",
  fallback: false, errorInfo: null,
};

beforeEach(() => {
  store.dispatch({ type: "ui/locale", locale: "en" });
});

describe("compaction card", () => {
  it("shows message and token stats", () => {
    const html = renderToStaticMarkup(<CompactionItemView item={base} />);
    expect(html).toContain(en.chat.compactionAppliedTitle);
    expect(html).toContain("16");
    expect(html).toContain("42.3k");
    expect(html).toContain("37.9k");
    expect(html).toContain("4.2k");
    expect(html).toContain(en.chat.compactionViewSummary);

    const missing = renderToStaticMarkup(
      <CompactionItemView item={{ ...base, rangeTokens: undefined, freedTokens: undefined }} />,
    );
    expect(missing).toContain("—");
  });

  it("shows fallback and failed details without success styling", () => {
    const fallback = renderToStaticMarkup(
      <CompactionItemView item={{ ...base, fallback: true, errorInfo: { code: "E_X", message: "fallback" } }} />,
    );
    expect(fallback).toContain(en.chat.compactionFallback);
    expect(fallback).toContain("E_X");

    const failed = renderToStaticMarkup(
      <CompactionItemView item={{
        ...base, status: "failed", stage: "summarize", code: "E_X",
        viewChanged: false, errorInfo: { code: "E_X", message: "bad" },
      }} />,
    );
    expect(failed).toContain(en.chat.compactionFailedTitle);
    expect(failed).toContain(en.chat.compactionViewUnchanged);
  });

  it("renders interrupted cards without success stats", () => {
    const html = renderToStaticMarkup(
      <CompactionItemView item={{ ...base, status: "interrupted" }} />,
    );
    expect(html).toContain(en.chat.compactionInterruptedTitle);
    expect(html).not.toContain(en.chat.compactionViewSummary);
  });

  it("labels pressure and overflow reasons", () => {
    expect(compactionReasonLabel(en, "pressure")).toBe(en.chat.compactionReasonPressure);
    expect(compactionReasonLabel(en, "overflow")).toBe(en.chat.compactionReasonOverflow);
    expect(compactionReasonLabel(en, "custom")).toBe("custom");
  });
});

describe("failure frame with unknown range", () => {
  it("renders a request-correlated failed card without a message count", () => {
    const failed: CompactionItem = {
      ...base, status: "failed", requestId: "req-1",
      fromIndex: -1, toIndex: -1,
      stage: "hydrate", code: "E_ARTIFACT_MISSING",
      viewChanged: false,
      errorInfo: { code: "E_ARTIFACT_MISSING", message: "missing" },
    };
    expect(compactionMessageCount(failed)).toBeUndefined();
    const html = renderToStaticMarkup(<CompactionItemView item={failed} />);
    expect(html).toContain(en.chat.compactionFailedTitle);
  });
});
