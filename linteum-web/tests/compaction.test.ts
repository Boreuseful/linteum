import { describe, expect, it } from "vitest";
import {
  appendReductionFailure, compactionMessageCount, latestTerminalCompaction,
  markStartedInterrupted, upsertCompaction,
} from "../src/state/transcript";
import type { CompactionItem } from "../src/state/types";
import { appliedFrame, failedFrame, startedFrame } from "./compaction-fixtures";

describe("compaction transcript correlation", () => {
  it("updates one card for request_id started -> applied", () => {
    const items = upsertCompaction([], startedFrame());
    const next = upsertCompaction(items, appliedFrame());
    expect(next).toHaveLength(1);
    const item = next[0] as CompactionItem;
    expect(item.status).toBe("applied");
    expect(item.requestId).toBe("req-1");
    expect(item.summaryTokens).toBe(4200);
    expect(item.rangeTokens).toBe(42300);
    expect(item.freedTokens).toBe(37910);
    expect(item.fromIndex).toBe(12);
  });

  it("keeps the first terminal and ignores a later opposite terminal", () => {
    const failed = upsertCompaction([], failedFrame());
    const applied = upsertCompaction(failed, appliedFrame());
    expect(applied).toHaveLength(1);
    expect((applied[0] as CompactionItem).status).toBe("failed");
  });

  it("drops frames without request correlation", () => {
    const items = upsertCompaction([], startedFrame({ requestId: undefined }));
    expect(items).toHaveLength(0);
    const next = upsertCompaction(items, appliedFrame({ requestId: undefined }));
    expect(next).toHaveLength(0);
  });

  it("upgrades a client interrupted card for the same request", () => {
    const items = upsertCompaction([], startedFrame());
    const interrupted = markStartedInterrupted(items);
    const next = upsertCompaction(interrupted, appliedFrame());
    expect(next).toHaveLength(1);
    expect((next[0] as CompactionItem).status).toBe("applied");
  });

  it("does not let a duplicate started revert interrupted", () => {
    const items = upsertCompaction([], startedFrame());
    const interrupted = markStartedInterrupted(items);
    const next = upsertCompaction(interrupted, startedFrame());
    expect((next[0] as CompactionItem).status).toBe("interrupted");
  });

  it("appends a reduction failure as a notice", () => {
    const next = appendReductionFailure([], {
      wire: "reduction.failed", seq: 4, ordinal: 0, replay: false, ephemeral: false,
      kind: "reduction.failed", requestId: "req-2", messageIndex: 7,
      toolCallId: "call-1", stage: "reduce", code: "E_Y",
      retryable: false, viewChanged: false, errorInfo: null,
    });
    expect(next).toHaveLength(1);
    expect(next[0].kind).toBe("notice");
  });

  it("selects only the latest applied/failed card", () => {
    const items = upsertCompaction([], startedFrame());
    const applied = upsertCompaction(items, appliedFrame());
    expect(latestTerminalCompaction(applied)?.requestId).toBe("req-1");
  });
});

describe("compaction range sentinels", () => {
  it("does not let negative applied indices overwrite a valid started range", () => {
    const items = upsertCompaction([], startedFrame());
    const next = upsertCompaction(items, appliedFrame({
      fromIndex: -1, toIndex: -1,
    }));
    const item = next[0] as CompactionItem;
    expect(item.fromIndex).toBe(12);
    expect(item.toIndex).toBe(28);
  });

  it("keeps the last known range for a failed frame with unknown range", () => {
    const items = upsertCompaction([], startedFrame());
    const next = upsertCompaction(items, failedFrame({
      fromIndex: -1, toIndex: -1,
    }));
    const item = next[0] as CompactionItem;
    expect(item.status).toBe("failed");
    expect(item.fromIndex).toBe(12);
    expect(item.toIndex).toBe(28);
  });

  it("returns no message count for negative or inverted endpoints", () => {
    const started = upsertCompaction([], startedFrame());
    const item = started[0] as CompactionItem;
    expect(compactionMessageCount({ ...item, fromIndex: -1, toIndex: -1 })).toBeUndefined();
    expect(compactionMessageCount({ ...item, fromIndex: 28, toIndex: 12 })).toBeUndefined();
    expect(compactionMessageCount(item)).toBe(16);
  });
});
