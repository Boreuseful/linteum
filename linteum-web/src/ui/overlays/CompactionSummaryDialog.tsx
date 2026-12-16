import { useEffect, useMemo, useState } from "react";
import { useStrings } from "../../hooks/useStrings";
import { store, useAppState } from "../../hooks/useStore";
import { compactionMessageCount } from "../../state/transcript";
import type { CompactionItem } from "../../state/types";
import { controller } from "../../transport/controller";
import { Dialog } from "../common/Dialog";
import { PanelLoading } from "../common/EmptyState";
import { copyText, formatTokens } from "../common/format";
import { Markdown } from "../chat/Markdown";
import { compactionReasonLabel } from "../chat/items/CompactionItem";
import { decodeArtifactText } from "./artifactText";

export function CompactionSummaryDialog({
  itemId,
  onClose,
}: {
  itemId: string;
  onClose: () => void;
}) {
  const strings = useStrings();
  const state = useAppState();
  const [copied, setCopied] = useState(false);
  const item = state.active?.transcript.find(
    (entry): entry is CompactionItem =>
      entry.kind === "compaction" && entry.id === itemId,
  );
  const summaryArtifact = item?.summaryArtifact;
  const artifact = summaryArtifact
    ? state.ui.artifacts[summaryArtifact]
    : undefined;
  const inline = item?.summary?.trim() ? item.summary : "";

  useEffect(() => {
    if (summaryArtifact && !artifact) controller.readArtifact(summaryArtifact);
  }, [summaryArtifact, artifact]);

  const artifactText = useMemo(() => {
    if (!artifact || artifact.chunks.length === 0) return "";
    return decodeArtifactText(artifact.chunks);
  }, [artifact]);

  const error =
    summaryArtifact && !artifactText ? artifact?.error ?? null : null;
  // Prefer the full Markdown artifact; fall back to the inline summary.
  const text = summaryArtifact ? artifactText || inline : inline;
  const loading =
    Boolean(summaryArtifact) &&
    !artifactText &&
    !error &&
    !text &&
    (!artifact || artifact.loading);
  const messageCount = item ? compactionMessageCount(item) : undefined;
  const truncated = Boolean(item?.summaryTruncated);

  const copy = async () => {
    if (await copyText(text)) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    }
  };

  return (
    <Dialog
      title={strings.overlays.compactionSummaryTitle}
      onClose={onClose}
      wide
    >
      {item ? (
        <div className="compaction-summary-meta">
          <span>
            {strings.chat.compactionMessages}:{" "}
            {messageCount === undefined ? "—" : messageCount.toLocaleString()}
          </span>
          <span>
            {strings.chat.compactionRangeTokens}:{" "}
            <span title={item.rangeTokens?.toLocaleString()}>
              {formatTokens(item.rangeTokens)}
            </span>
          </span>
          <span>
            {strings.chat.compactionSummaryTokens}:{" "}
            <span title={item.summaryTokens?.toLocaleString()}>
              {formatTokens(item.summaryTokens)}
            </span>
          </span>
          {item.reason ? (
            <span className="badge">
              {compactionReasonLabel(strings, item.reason)}
            </span>
          ) : null}
        </div>
      ) : null}

      {error && !text ? (
        <div className="form-error">
          <div>
            {strings.overlays.compactionSummaryLoadFailed} ({error.code}:{" "}
            {error.message})
          </div>
          {summaryArtifact ? (
            <button
              type="button"
              className="btn btn-sm"
              style={{ marginTop: 8 }}
              onClick={() =>
                store.dispatch({
                  type: "intent/readArtifact",
                  ref: summaryArtifact,
                })
              }
            >
              {strings.overlays.retry}
            </button>
          ) : null}
        </div>
      ) : loading ? (
        <PanelLoading label={strings.overlays.compactionSummaryLoading} />
      ) : text ? (
        <>
          <div className="compaction-summary-body">
            <Markdown text={text} />
          </div>
          {truncated ? (
            <p className="small muted">
              {strings.overlays.compactionSummaryTruncated}
            </p>
          ) : null}
        </>
      ) : (
        <div className="empty-state">
          {strings.overlays.compactionSummaryEmpty}
        </div>
      )}

      <div className="compaction-actions">
        <button
          type="button"
          className="btn btn-sm"
          disabled={!text}
          onClick={() => void copy()}
        >
          {copied
            ? strings.overlays.compactionSummaryCopied
            : strings.overlays.compactionSummaryCopy}
        </button>
        <button type="button" className="btn btn-sm" onClick={onClose}>
          {strings.overlays.close}
        </button>
      </div>
    </Dialog>
  );
}
