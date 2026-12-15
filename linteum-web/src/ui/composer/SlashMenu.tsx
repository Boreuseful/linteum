import { useStrings } from "../../hooks/useStrings";
import { store } from "../../hooks/useStore";
import type { CompactBlockReason, CompactGate } from "../../state/session";
import { controller } from "../../transport/controller";
import type { Strings } from "../../strings";

export interface SlashCommand {
  command: string;
  label: string;
  /** When true the item is visible but cannot run. */
  disabled?: boolean;
  /** Short reason shown next to a disabled item. */
  hint?: string;
  run: () => void;
}

export interface SlashCommandContext {
  /** Whether an active session exists (controls visibility). */
  showCompact: boolean;
  /** Gate result for the compact command. */
  compact: CompactGate;
  strings: Strings;
}

export function compactBlockHint(
  strings: Strings,
  reason: CompactBlockReason,
): string {
  switch (reason) {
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
    case "busy":
      return strings.chat.compactionRejectBusy;
    case "not_idle":
      return strings.chat.compactionRejectNotIdle;
    case "disabled":
      return strings.chat.compactionRejectDisabled;
  }
}

export function exactSlashCommand(
  text: string,
  commands: SlashCommand[],
): SlashCommand | null {
  const trimmed = text.trim();
  return commands.find((command) => command.command === trimmed) ?? null;
}

/** `/compact` takes no arguments; `/compact foo` must not become a message. */
export function isCompactInputWithArgs(text: string): boolean {
  return /^\/compact\s+\S/.test(text.trim());
}

export function slashCommands(
  strings: Strings,
  context?: SlashCommandContext,
): SlashCommand[] {
  const compact: SlashCommand[] = context?.showCompact
    ? [
        {
          command: "/compact",
          label: strings.slash.compact,
          disabled: !context.compact.ok,
          hint: context.compact.ok
            ? undefined
            : compactBlockHint(strings, context.compact.reason),
          run: () => controller.compact(),
        },
      ]
    : [];
  return [
    ...compact,
    {
      command: "/new",
      label: strings.slash.newSession,
      run: () => store.dispatch({ type: "ui/openOverlay", overlay: { kind: "new-session" } }),
    },
    {
      command: "/files",
      label: strings.slash.openWorkspace,
      run: () => store.dispatch({ type: "ui/selectPanel", panelId: "workspace" }),
    },
    {
      command: "/sidebar",
      label: strings.commands.toggleRightRail,
      run: () => store.dispatch({ type: "ui/toggleRightRail" }),
    },
    {
      command: "/preview",
      label: strings.slash.workspacePreview,
      run: () => store.dispatch({ type: "ui/selectPanel", panelId: "workspace" }),
    },
    {
      command: "/info",
      label: strings.slash.infoPanel,
      run: () => store.dispatch({ type: "ui/selectPanel", panelId: "info" }),
    },
    {
      command: "/subagents",
      label: strings.slash.subagentsPanel,
      run: () => store.dispatch({ type: "ui/selectPanel", panelId: "subagents" }),
    },
    {
      command: "/plugins",
      label: strings.slash.pluginsPanel,
      run: () => store.dispatch({ type: "ui/selectPanel", panelId: "plugins" }),
    },
    {
      command: "/refresh",
      label: strings.slash.refreshSessions,
      run: () => controller.refreshSessions(),
    },
    {
      command: "/merge",
      label: strings.slash.stackPanels,
      run: () => store.dispatch({ type: "ui/panelMode", mode: "stack" }),
    },
    {
      command: "/split",
      label: strings.slash.tabPanels,
      run: () => store.dispatch({ type: "ui/panelMode", mode: "tabs" }),
    },
    {
      command: "/collapse",
      label: strings.slash.collapsePanel,
      run: () => {
        const panelId = store.getState().ui.activePanelId;
        if (panelId) store.dispatch({ type: "ui/togglePanel", panelId });
      },
    },
    {
      command: "/expand",
      label: strings.slash.expandPanel,
      run: () => {
        const panelId = store.getState().ui.activePanelId;
        if (panelId) store.dispatch({ type: "ui/selectPanel", panelId });
      },
    },
    {
      command: "/stop",
      label: strings.slash.stopAgent,
      run: () => controller.interrupt(),
    },
    {
      command: "/leave",
      label: strings.slash.leaveSession,
      run: () => controller.leaveSession(),
    },
    {
      command: "/help",
      label: strings.slash.help,
      run: () => store.dispatch({ type: "ui/openOverlay", overlay: { kind: "help" } }),
    },
    {
      command: "/quit",
      label: strings.slash.disconnect,
      run: () => controller.disconnect(),
    },
  ];
}

export function SlashMenu({
  commands,
  activeIndex,
  onSelect,
  onHover,
}: {
  commands: SlashCommand[];
  activeIndex: number;
  onSelect: (command: SlashCommand) => void;
  onHover: (index: number) => void;
}) {
  const strings = useStrings();
  if (commands.length === 0) return null;
  return (
    <div
      className="slash-menu"
      role="listbox"
      aria-label={strings.overlays.helpSlashCommands}
    >
      <div className="slash-menu-title">{strings.slash.title}</div>
      {commands.map((command, index) => (
        <button
          key={command.command}
          role="option"
          aria-selected={index === activeIndex}
          aria-disabled={command.disabled ? true : undefined}
          disabled={command.disabled}
          className={`slash-item${index === activeIndex ? " active" : ""}${
            command.disabled ? " disabled" : ""
          }`}
          title={command.hint}
          onMouseEnter={() => onHover(index)}
          onMouseDown={(event) => {
            event.preventDefault();
            if (!command.disabled) onSelect(command);
          }}
        >
          <span className="slash-command">
            <code>{command.command}</code>
            {command.hint ? (
              <span className="slash-hint">{command.hint}</span>
            ) : null}
          </span>
          <span>{command.label}</span>
        </button>
      ))}
    </div>
  );
}
