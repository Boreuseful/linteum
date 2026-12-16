import { describe, expect, it } from "vitest";
import { en } from "../src/strings";
import {
  compactBlockHint, exactSlashCommand, isCompactInputWithArgs, slashCommands,
} from "../src/ui/composer/SlashMenu";

const ok = { ok: true as const };

describe("/compact slash command", () => {
  it("offers /compact only when a session is open", () => {
    expect(slashCommands(en, { showCompact: false, compact: ok, strings: en })
      .some((c) => c.command === "/compact")).toBe(false);
    const command = slashCommands(en, { showCompact: true, compact: ok, strings: en })
      .find((c) => c.command === "/compact");
    expect(command?.disabled).toBe(false);
    expect(command?.label).toBe(en.slash.compact);
  });

  it("disables /compact with a reason", () => {
    const command = slashCommands(en, {
      showCompact: true,
      compact: { ok: false, reason: "busy" },
      strings: en,
    }).find((c) => c.command === "/compact");
    expect(command?.disabled).toBe(true);
    expect(command?.hint).toBe(en.chat.compactionRejectBusy);
    expect(compactBlockHint(en, "unsupported")).toBe(en.chat.compactionRejectUnsupported);
  });

  it("matches exact commands and rejects /compact arguments locally", () => {
    const commands = slashCommands(en, { showCompact: true, compact: ok, strings: en });
    expect(exactSlashCommand("/compact", commands)?.command).toBe("/compact");
    expect(exactSlashCommand("/compact extra", commands)).toBeNull();
    expect(isCompactInputWithArgs("/compact extra")).toBe(true);
    expect(isCompactInputWithArgs("/compact")).toBe(false);
  });
});
