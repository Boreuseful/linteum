import { AlertTriangle, Loader2, X } from "lucide-react";
import { useEffect } from "react";
import {
  COMPACTION_ACCEPTED_TIMEOUT_MS,
  COMPACTION_REJECTED_DISMISS_MS,
} from "../../config";
import { useStrings } from "../../hooks/useStrings";
import { store } from "../../hooks/useStore";
import type { CompactionCommandState } from "../../state/types";
import type { Strings } from "../../strings";

export function compactionBannerText(
  strings: Strings,
  state: CompactionCommandState,
): string {
  if (state.state === "sending") return strings.chat.compactionBannerSending;
  if (state.state === "removing") return strings.chat.compactionBannerRemoving;
  if (state.state === "accepted") {
    if (state.reductionFailed) {
      return strings.chat.compactionBannerReductionFailed;
    }
    return state.stage === "reduction"
      ? strings.chat.compactionBannerReduction
      : strings.chat.compactionBannerCompaction;
  }

  if (state.state === "not_started") {
    return strings.chat.compactionBannerNotStarted;
  }
  if (state.timedOut) return strings.chat.compactionRejectTimedOut;
  if (state.removal && state.code === "E_BUSY") {
    return strings.chat.compactionRejectBusy;
  }
  if (state.code) return `${strings.chat.compactionError}: ${state.code}`;
  if (state.removal) {
    switch (state.reason) {
      case "none":
        return strings.chat.compactionUndoNone;
      case "not_latest":
        return strings.chat.compactionUndoNotLatest;
      case "publish_failed":
        return strings.chat.compactionUndoPublishFailed;
      case "offline":
        return strings.chat.compactionRejectOffline;
      case "no_session":
        return strings.chat.compactionRejectNoSession;
      case "replaying":
        return strings.chat.compactionRejectReplaying;
      case "unsupported":
        return strings.chat.compactionRejectUnsupported;
      case "subagent":
        return strings.chat.compactionRejectSubagent;
      case "in_flight":
        return strings.chat.compactionRejectInFlight;
      case "busy":
        return strings.chat.compactionRejectBusy;
      case "not_idle":
        return strings.chat.compactionRejectNotIdle;
      default:
        return strings.chat.compactionUndoNotLatest;
    }
  }
  switch (state.reason) {
    case "busy":
      return strings.chat.compactionRejectBusy;
    case "disabled":
      return strings.chat.compactionRejectDisabled;
    case "replay":
      return strings.chat.compactionRejectReplay;
    case "nothing_to_compact":
      return strings.chat.compactionRejectNothing;
    case "publish_failed":
      return strings.chat.compactionRejectPublishFailed;
    case "invalid_state":
      return strings.chat.compactionRejectInvalidState;
    case "not_started":
      return strings.chat.compactionBannerNotStarted;
    case "args":
      return strings.chat.compactionRejectArgs;
    case "offline":
      return strings.chat.compactionRejectOffline;
    case "no_session":
      return strings.chat.compactionRejectNoSession;
    case "unsupported":
      return strings.chat.compactionRejectUnsupported;
    case "replaying":
      return strings.chat.compactionRejectReplaying;
    case "subagent":
      return strings.chat.compactionRejectSubagent;
    case "in_flight":
      return strings.chat.compactionRejectInFlight;
    case "not_idle":
      return strings.chat.compactionRejectNotIdle;
    default:
      return strings.chat.compactionRejectUnknown;
  }
}

export function CompactionStatusBanner({
  state,
}: {
  state: CompactionCommandState;
}) {
  const strings = useStrings();
  const rejected = state.state === "rejected";
  const accepted = state.state === "accepted";
  const waiting = state.state === "not_started";

  useEffect(() => {
    if (rejected) {
      const timer = window.setTimeout(() => {
        store.dispatch({
          type: "session/compactDismiss",
          startedAt: state.startedAt,
        });
      }, COMPACTION_REJECTED_DISMISS_MS);
      return () => window.clearTimeout(timer);
    }
    if (accepted) {
      // Safety net: the backend emits a terminal for every accepted manual
      // transaction, but a dropped frame must not leave the banner pending
      // forever. The watchdog only downgrades to "waiting", never failure.
      const timer = window.setTimeout(() => {
        store.dispatch({
          type: "session/compactTimeout",
          startedAt: state.startedAt,
        });
      }, COMPACTION_ACCEPTED_TIMEOUT_MS);
      return () => window.clearTimeout(timer);
    }
    return undefined;
  }, [rejected, accepted, state.startedAt]);

  const text = compactionBannerText(strings, state);
  const error =
    Boolean(state.code) ||
    state.reason === "publish_failed" ||
    state.reason === "invalid_state";
  const pending =
    state.state === "sending" || state.state === "removing" || accepted || waiting;

  return (
    <div
      className={`compaction-banner${error ? " is-error" : ""}${
        pending ? " is-pending" : ""
      }`}
      role="status"
      aria-live="polite"
    >
      {pending ? (
        <Loader2 size={14} className="compaction-spinner" />
      ) : (
        <AlertTriangle size={14} className="compaction-warning" />
      )}
      <span className="compaction-banner-text">{text}</span>
      {rejected || accepted || waiting ? (
        <button
          type="button"
          className="compaction-banner-hide"
          onClick={() =>
            store.dispatch({
              type: "session/compactDismiss",
              startedAt: state.startedAt,
            })
          }
        >
          <X size={12} />
          {strings.chat.compactionBannerHide}
        </button>
      ) : null}
    </div>
  );
}
