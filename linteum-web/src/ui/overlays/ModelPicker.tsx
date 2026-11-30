import { RefreshCw } from "lucide-react";
import { useEffect } from "react";
import { useStrings } from "../../hooks/useStrings";
import { useAppState } from "../../hooks/useStore";
import {
  needsProfileFields,
  profileCatalog,
  profileValues,
} from "../../state/configuration";
import { controller } from "../../transport/controller";
import { Dialog } from "../common/Dialog";
import { PanelLoading } from "../common/EmptyState";

/**
 * Explicit per-session model switch (fix_config_llm §3.7).
 *
 * Profiles come from `agent.profiles`; the gateway pins the chosen alias for
 * this session only. Switching rewrites the host binding, so every entry is
 * disabled unless the session is exactly idle (not paused or busy) and the
 * connection is ready.
 */
export function ModelPicker({ onClose }: { onClose: () => void }) {
  const strings = useStrings();
  const state = useAppState();
  const { active, configuration, connection } = state;
  const { defaultProfile, names } = profileCatalog(configuration.fields);
  // The host only accepts a switch from exactly `idle` (paused sessions are
  // rejected too), and a pending approval still blocks the turn.  While the
  // session is hydrating the subscribe snapshot has not been applied yet, so
  // the current-profile marker is unreliable and a switch would race the
  // replay.
  const busy =
    active !== null &&
    (active.phase !== "idle" || active.busy || active.approvals.length > 0);
  const paused = active !== null && active.phase === "paused";
  const offline = connection.status !== "ready";
  const disabled = active === null || busy || offline || active.hydrating;
  // The catalogue lives in `agent.profiles`.  Until the scoped read lands the
  // fields map has no such entry, and rendering the empty state then would
  // flash "no profiles configured" before the list arrives.
  const awaitingProfiles =
    connection.status === "ready" &&
    !configuration.error &&
    configuration.fields["agent.profiles"] === undefined;
  const loading = configuration.loading || awaitingProfiles;
  const hint = offline
    ? strings.overlays.profileOfflineHint
    : paused
      ? strings.overlays.profilePausedHint
      : busy
        ? strings.overlays.profileBusyHint
        : null;

  // Fetch the catalogue on open when the settings page (or the New Session
  // dialog) has not done so yet.  A missing `agent.default_profile` also
  // counts: it is part of the same scoped read.
  useEffect(() => {
    if (connection.status === "ready" && needsProfileFields(configuration)) {
      controller.refreshConfig(["agent.profiles"]);
    }
  }, [connection.status, configuration.fields]);

  return (
    <Dialog title={strings.overlays.modelPickerTitle} onClose={onClose}>
      {loading ? <PanelLoading label={strings.sidebar.loading} /> : null}
      {!loading && names.length === 0 ? (
        <div className="palette-empty">{strings.overlays.noProfiles}</div>
      ) : null}
      <div className="profile-list">
        {names.map((name) => {
          const values = profileValues(configuration.fields, name);
          const provider = typeof values.provider === "string" ? values.provider : "";
          const model = typeof values.model === "string" ? values.model : "";
          const summary = [provider, model].filter(Boolean).join(" / ");
          const current = name === active?.profile;
          return (
            <button
              key={name}
              className={`profile-item${current ? " active" : ""}`}
              disabled={disabled}
              onClick={() => {
                controller.setProfile(name);
                onClose();
              }}
            >
              <span className="profile-item-name">
                {name}
                {name === defaultProfile ? (
                  <span className="badge" title={strings.overlays.sessionProfileDefault}>
                    {strings.overlays.defaultBadge}
                  </span>
                ) : null}
                {current ? (
                  <span className="badge badge-accent">
                    {strings.overlays.currentBadge}
                  </span>
                ) : null}
              </span>
              {summary ? <span className="profile-item-meta">{summary}</span> : null}
            </button>
          );
        })}
      </div>
      {hint ? <div className="form-hint">{hint}</div> : null}
      <div>
        <button
          className="btn btn-sm"
          onClick={() => controller.refreshConfig(["agent.profiles"])}
        >
          <RefreshCw size={13} /> {strings.sidebar.refresh}
        </button>
      </div>
    </Dialog>
  );
}
