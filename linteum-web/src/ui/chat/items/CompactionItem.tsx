import {
  AlertTriangle,
  Archive,
  CheckCircle2,
  HelpCircle,
  Loader2,
} from "lucide-react";
import { useStrings } from "../../../hooks/useStrings";
import { store, useAppState } from "../../../hooks/useStore";
import {
  canRequestCompaction,
  canUndoCompaction,
} from "../../../state/session";
import { compactionMessageCount } from "../../../state/transcript";
import type { CompactionItem as CompactionItemModel } from "../../../state/types";
import type { Strings } from "../../../strings";
import { controller } from "../../../transport/controller";
import { formatTokens, truncate } from "../../common/format";

export function compactionReasonLabel(
  strings: Strings,
  reason?: string,
): string {
  switch (reason) {
    case "manual":
      return strings.chat.compactionReasonManual;
    case "pressure":
      return strings.chat.compactionReasonPressure;
    case "overflow":
      return strings.chat.compactionReasonOverflow;
    case "model_switch":
      return strings.chat.compactionReasonModelSwitch;
    default:
      return reason ?? "";
  }
}

function stageLabel(strings: Strings, stage?: string): string {
  switch (stage) {
    case "hydrate":
      return strings.chat.compactionStageHydrate;
    case "summarize":
      return strings.chat.compactionStageSummarize;
    case "validate":
      return strings.chat.compactionStageValidate;
    case "cancel":
      return strings.chat.compactionStageCancel;
    default:
      return stage || strings.chat.compactionStageUnknown;
  }
}

function tokenStat(
  label: string,
  value: number | undefined,
): { label: string; display: string; exact?: string } {
  return {
    label,
    display: formatTokens(value),
    exact: value === undefined ? undefined : value.toLocaleString(),
  };
}

export function CompactionItemView({ item }: { item: CompactionItemModel }) {
  const strings = useStrings();
  const state = useAppState();
  const gate = canRequestCompaction(state);
  const undoGate = canUndoCompaction(state, item.requestId);
  const reason = compactionReasonLabel(strings, item.reason);
  const messageCount = compactionMessageCount(item);

  const icon =
    item.status === "started" ? (
      <Loader2 size={15} className="compaction-spinner" />
    ) : item.status === "applied" ? (
      <CheckCircle2 size={15} className="compaction-success" />
    ) : item.status === "failed" ? (
      <AlertTriangle size={15} className="compaction-warning" />
    ) : (
      <HelpCircle size={15} className="compaction-muted" />
    );

  const title =
    item.status === "started"
      ? strings.chat.compactionStarted
      : item.status === "applied"
        ? strings.chat.compactionAppliedTitle
        : item.status === "failed"
          ? strings.chat.compactionFailedTitle
          : strings.chat.compactionInterruptedTitle;

  const showSummary =
    item.status === "applied" && Boolean(item.summary || item.summaryArtifact);

  return (
    <div className={`compaction-card is-${item.status}`} role="status" aria-live="polite">
      {icon}
      <div className="compaction-body">
        <div className="compaction-head">
          <strong>{title}</strong>
          {reason ? <span className="badge">{reason}</span> : null}
          {item.fallback ? (
            <span className="badge badge-warning">{strings.chat.compactionFallback}</span>
          ) : null}
          {item.status === "started" && item.targetTokens !== undefined ? (
            <span className="small muted">
              {strings.chat.compactionTarget} ≤ {formatTokens(item.targetTokens)} tok
            </span>
          ) : null}
        </div>

        {item.status === "started" ? (
          <div className="small muted">
            {strings.chat.compactionMessages} {messageCount ?? "—"}
            {item.sourceDigest ? ` · ${item.sourceDigest.slice(0, 12)}` : ""}
          </div>
        ) : null}

        {item.status === "applied" ? (
          <>
            <dl className="compaction-stats">
              {[
                {
                  label: strings.chat.compactionMessages,
                  display: messageCount === undefined ? "—" : String(messageCount),
                  exact:
                    messageCount === undefined
                      ? undefined
                      : messageCount.toLocaleString(),
                },
                tokenStat(strings.chat.compactionRangeTokens, item.rangeTokens),
                tokenStat(strings.chat.compactionFreedTokens, item.freedTokens),
                tokenStat(strings.chat.compactionSummaryTokens, item.summaryTokens),
              ].map((stat) => (
                <div className="compaction-stat" key={stat.label}>
                  <dt>{stat.label}</dt>
                  <dd title={stat.exact}>{stat.display}</dd>
                </div>
              ))}
            </dl>
            {item.checkpointTokens !== undefined ? (
              <div className="small muted">
                {strings.chat.compactionCheckpointTokens}:{" "}
                <span title={item.checkpointTokens.toLocaleString()}>
                  {formatTokens(item.checkpointTokens)}
                </span>
              </div>
            ) : null}
            {item.fallback && item.errorInfo ? (
              <div className="small compaction-error-text">
                {item.errorInfo.code}: {item.errorInfo.message}
              </div>
            ) : null}
            {item.summary ? (
              <div className="compaction-summary-preview">
                {truncate(item.summary, 320)}
              </div>
            ) : null}
            {showSummary || undoGate.ok ? (
              <div className="compaction-actions">
                {showSummary ? (
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={() =>
                      store.dispatch({
                        type: "ui/openOverlay",
                        overlay: { kind: "compaction-summary", itemId: item.id },
                      })
                    }
                  >
                    {strings.chat.compactionViewSummary}
                  </button>
                ) : null}
                {undoGate.ok ? (
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={() =>
                      store.dispatch({
                        type: "ui/openOverlay",
                        overlay: {
                          kind: "compaction-undo",
                          requestId: item.requestId,
                        },
                      })
                    }
                  >
                    {strings.chat.compactionUndo}
                  </button>
                ) : null}
              </div>
            ) : null}
          </>
        ) : null}

        {item.status === "failed" ? (
          <>
            <div className="small">
              {strings.chat.compactionStage}: {stageLabel(strings, item.stage)}
              {item.code ? ` · ${item.code}` : ""}
            </div>
            {item.errorInfo ? (
              <div className="small compaction-error-text">
                {item.errorInfo.code}: {item.errorInfo.message}
              </div>
            ) : null}
            <div className="small muted">
              {item.viewChanged
                ? strings.chat.compactionViewChanged
                : strings.chat.compactionViewUnchanged}
              {item.retryable ? ` · ${strings.chat.compactionRetryable}` : ""}
            </div>
            {item.reason === "manual" ? (
              <div className="compaction-actions">
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={!gate.ok}
                  onClick={() => controller.compact()}
                >
                  {strings.chat.compactionRetry}
                </button>
              </div>
            ) : null}
          </>
        ) : null}

        {item.status === "interrupted" ? (
          <div className="small muted">{strings.chat.compactionInterruptedBody}</div>
        ) : null}
      </div>
    </div>
  );
}
