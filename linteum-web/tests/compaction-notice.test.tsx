import { describe, expect, it } from "vitest";
import { en } from "../src/strings";
import { noticeText } from "../src/ui/chat/items/NoticeItem";

it("renders the reduction-failure notice with stage and code", () => {
  const text = noticeText(en, "compaction_reduction_failed", {
    stage: "reduce", code: "E_Y",
  });
  expect(text).toContain(en.chat.compactionNoticeReductionFailed);
  expect(text).toContain("reduce");
  expect(text).toContain("E_Y");
});
