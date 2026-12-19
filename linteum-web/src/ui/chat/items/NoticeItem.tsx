import { Info } from "lucide-react";
import { useStrings } from "../../../hooks/useStrings";
import { useAppState } from "../../../hooks/useStore";
import type { NoticeItem as NoticeItemModel } from "../../../state/types";
import type { Strings } from "../../../strings";

function text(value: unknown): string | undefined {
  return typeof value === "string" ? value : undefined;
}

const DEFAULT_INJECTED_FILES = "AGENTS.md / CLAUDE.md";

function instructionFiles(payload: Record<string, unknown>): string[] {
  if (!Array.isArray(payload.files)) return [];
  const seen = new Set<string>();
  const files: string[] = [];
  for (const item of payload.files) {
    if (typeof item === "string" && item && !seen.has(item)) {
      seen.add(item);
      files.push(item);
    }
  }
  return files;
}

/** Short label: AGENTS.md, or subdir/AGENTS.md relative to the workspace. */
export function compactInstructionPath(
  path: string,
  workspace?: string | null,
): string {
  const value = path.trim();
  if (!value) return value;
  const basename = value.slice(value.lastIndexOf("/") + 1) || value;
  if (value.startsWith("~/") || value.startsWith("$")) {
    return basename;
  }
  let relative = value;
  if (value.startsWith("/") && workspace) {
    const root = workspace.replace(/\/+$/, "");
    if (value === root) return basename;
    if (value.startsWith(root + "/")) {
      relative = value.slice(root.length + 1);
    } else {
      return basename;
    }
  }
  if (!relative.includes("/") || !workspace) return relative || basename;
  const parts = workspace.replace(/^\/+|\/+$/g, "").split("/").filter(Boolean);
  for (let index = 0; index < parts.length; index += 1) {
    const prefix = parts.slice(index).join("/");
    if (relative.startsWith(prefix + "/")) {
      return relative.slice(prefix.length + 1) || basename;
    }
  }
  return relative;
}

function compactInstructionFiles(
  payload: Record<string, unknown>,
  workspace?: string | null,
): string[] {
  const seen = new Set<string>();
  const result: string[] = [];
  for (const raw of instructionFiles(payload)) {
    const compact = compactInstructionPath(raw, workspace);
    if (compact && !seen.has(compact)) {
      seen.add(compact);
      result.push(compact);
    }
  }
  return result;
}

export function noticeText(
  strings: Strings,
  kind: string,
  payload: Record<string, unknown>,
  workspace?: string | null,
): string {
  const s = strings.chat;
  switch (kind) {
    case "interrupt":
      return s.noticeInterrupted;
    case "instructions_injected": {
      const files = compactInstructionFiles(payload, workspace);
      return s.instructionsInjected.replace(
        "{files}",
        files.length > 0 ? files.join(" / ") : DEFAULT_INJECTED_FILES,
      );
    }
    case "budget": {
      const reason = text(payload.reason);
      return `${s.noticeBudget}${reason ? `: ${reason}` : ""}.`;
    }
    case "provider":
      return `${strings.settings.provider} ${text(payload.provider) ?? ""} ${
        text(payload.status) ?? "degraded"
      }.`;
    case "params_dropped": {
      const keys = Array.isArray(payload.keys) ? payload.keys.join(", ") : "unknown";
      return `${s.noticeParamsDropped}: ${keys}.`;
    }
    case "warnings": {
      const warnings = Array.isArray(payload.warnings)
        ? payload.warnings.join("; ")
        : s.noticeSeeActivity;
      return `${s.noticeWarnings}: ${warnings}`;
    }
    case "context_transplanted":
      return s.noticeModelSwitched;
    case "plugin":
      return `${strings.settings.plugins} ${text(payload.plugin_id) ?? ""} ${
        text(payload.status) ?? s.noticeChanged
      }.`;
    case "steering_failed":
      return `${s.noticeSteeringFailed} ${text(payload.tool) ?? s.toolFallback} ${
        s.noticeToBackground
      }${text(payload.code) ? ` (${text(payload.code)})` : ""}.`;
    case "subagent_cancel":
      return s.noticeSubagentCancelled;
    case "background_cancel":
      return s.noticeBackgroundCancel;
    case "gap":
      return s.noticeHistoryReplayed;
    case "memory.write.applied":
      return s.noticeMemoryUpdated;
    case "memory.deleted":
      return s.noticeMemoryDeleted;
    case "session.erased":
      return s.noticeSessionErased;
    case "compaction_reduction_failed": {
      const parts = [text(payload.stage), text(payload.code)].filter(
        (part): part is string => Boolean(part),
      );
      return `${s.compactionNoticeReductionFailed}${
        parts.length > 0 ? ` (${parts.join(" / ")})` : ""
      }`;
    }
    case "compaction_reduction_started":
      return s.compactionNoticeReductionStarted;
    case "compaction_reduction_applied":
      return s.compactionNoticeReductionApplied;
    default:
      return kind || s.noticeUnknown;
  }
}

export function NoticeItemView({ item }: { item: NoticeItemModel }) {
  const strings = useStrings();
  const app = useAppState();
  const workspace = app.active?.info?.workspace ?? null;
  const label = noticeText(strings, item.noticeKind, item.payload, workspace);
  if (item.noticeKind === "instructions_injected") {
    return (
      <div className="reasoning instruction-injection" role="note">
        <div className="reasoning-body">{label}</div>
      </div>
    );
  }
  return (
    <div className="notice-item">
      <Info size={14} className="notice-icon" />
      <span>{label}</span>
    </div>
  );
}
