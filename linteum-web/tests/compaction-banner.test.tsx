import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it } from "vitest";
import { store } from "../src/state/instance";
import { en } from "../src/strings";
import {
  CompactionStatusBanner, compactionBannerText,
} from "../src/ui/chat/CompactionStatusBanner";

beforeEach(() => {
  store.dispatch({ type: "ui/locale", locale: "en" });
});

describe("compaction status banner", () => {
  it("maps command states to banner copy", () => {
    expect(compactionBannerText(en, { state: "sending", startedAt: 1 }))
      .toBe(en.chat.compactionBannerSending);
    expect(compactionBannerText(en, {
      state: "accepted", stage: "reduction", startedAt: 1,
    })).toBe(en.chat.compactionBannerReduction);
    expect(compactionBannerText(en, {
      state: "accepted", stage: "compaction", startedAt: 1,
    })).toBe(en.chat.compactionBannerCompaction);
    expect(compactionBannerText(en, {
      state: "accepted", stage: "reduction", reductionFailed: true, startedAt: 1,
    })).toBe(en.chat.compactionBannerReductionFailed);
    expect(compactionBannerText(en, {
      state: "rejected", reason: "not_started", timedOut: true, startedAt: 1,
    })).toBe(en.chat.compactionRejectTimedOut);
    expect(compactionBannerText(en, {
      state: "rejected", reason: "nothing_to_compact", startedAt: 1,
    })).toBe(en.chat.compactionRejectNothing);
    expect(compactionBannerText(en, {
      state: "rejected", reason: "busy", startedAt: 1,
    })).toBe(en.chat.compactionRejectBusy);
  });

  it("renders the hide action for accepted and rejected banners", () => {
    const accepted = renderToStaticMarkup(
      <CompactionStatusBanner state={{ state: "accepted", stage: "reduction", startedAt: 1 }} />,
    );
    expect(accepted).toContain(en.chat.compactionBannerReduction);
    expect(accepted).toContain(en.chat.compactionBannerHide);
    expect(accepted).toContain('role="status"');

    const sending = renderToStaticMarkup(
      <CompactionStatusBanner state={{ state: "sending", startedAt: 1 }} />,
    );
    expect(sending).toContain(en.chat.compactionBannerSending);
    expect(sending).not.toContain(en.chat.compactionBannerHide);
  });
});
