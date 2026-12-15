import { Send, Square } from "lucide-react";
import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { useStrings } from "../../hooks/useStrings";
import { store, useAppState } from "../../hooks/useStore";
import { canRequestCompaction } from "../../state/session";
import { controller } from "../../transport/controller";
import {
  exactSlashCommand,
  isCompactInputWithArgs,
  SlashMenu,
  slashCommands,
  type SlashCommand,
  type SlashCommandContext,
} from "./SlashMenu";

export function Composer() {
  const strings = useStrings();
  const state = useAppState();
  const text = state.ui.composer;
  const active = state.active;
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const [activeIndex, setActiveIndex] = useState(0);
  const gate = canRequestCompaction(state);
  const slashContext: SlashCommandContext = {
    showCompact: active !== null,
    compact: gate,
    strings,
  };
  const commands = slashCommands(strings, slashContext);

  const filtered = (() => {
    if (!text.startsWith("/") || text.includes("\n")) return [];
    const query = text.slice(1).toLowerCase();
    return commands.filter(
      (command) =>
        command.command.slice(1).startsWith(query) ||
        command.label.toLowerCase().includes(query),
    );
  })();

  const slashOpen = filtered.length > 0;

  useEffect(() => {
    setActiveIndex(0);
  }, [text]);

  useEffect(() => {
    const element = textareaRef.current;
    if (!element) return;
    element.style.height = "auto";
    element.style.height = `${Math.min(element.scrollHeight, 220)}px`;
  }, [text]);

  const selectCommand = (command: SlashCommand) => {
    if (command.disabled) {
      // The keyboard path must obey the same gate as exact-text submission;
      // keep the draft instead of discarding it for a blocked command.
      if (command.command === "/compact" && !gate.ok) {
        store.dispatch({
          type: "session/compactRejected",
          reason: gate.reason,
        });
      }
      return;
    }
    store.dispatch({ type: "ui/composer", text: "" });
    command.run();
  };

  const send = () => {
    const trimmed = text.trim();
    if (!trimmed || !active || state.connection.status !== "ready") return;

    const exact = exactSlashCommand(trimmed, commands);
    if (exact) {
      store.dispatch({ type: "ui/composer", text: "" });
      if (exact.disabled) {
        if (exact.command === "/compact" && !gate.ok) {
          store.dispatch({ type: "session/compactRejected", reason: gate.reason });
        }
        return;
      }
      exact.run();
      return;
    }

    if (isCompactInputWithArgs(trimmed)) {
      store.dispatch({ type: "ui/composer", text: "" });
      store.dispatch({ type: "session/compactRejected", reason: "args" });
      return;
    }

    controller.sendMessage(trimmed);
  };

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.nativeEvent.isComposing) return;

    if (slashOpen) {
      if (event.key === "ArrowDown") {
        event.preventDefault();
        setActiveIndex((index) => (index + 1) % filtered.length);
        return;
      }
      if (event.key === "ArrowUp") {
        event.preventDefault();
        setActiveIndex((index) => (index - 1 + filtered.length) % filtered.length);
        return;
      }
      if (event.key === "Enter" || event.key === "Tab") {
        event.preventDefault();
        const command = filtered[activeIndex] ?? filtered[0];
        if (command) selectCommand(command);
        return;
      }
      if (event.key === "Escape") {
        event.preventDefault();
        store.dispatch({ type: "ui/composer", text: "" });
        return;
      }
    }

    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      send();
    }
  };

  const busy = active?.busy === true;
  const connected = state.connection.status === "ready";

  return (
    <div className="composer-shell">
      {slashOpen ? (
        <SlashMenu
          commands={filtered}
          activeIndex={activeIndex}
          onSelect={selectCommand}
          onHover={setActiveIndex}
        />
      ) : null}
      <textarea
        ref={textareaRef}
        className="composer-textarea"
        value={text}
        rows={1}
        spellCheck={false}
        placeholder={busy ? strings.composer.placeholderBusy : strings.composer.placeholder}
        onChange={(event) =>
          store.dispatch({ type: "ui/composer", text: event.target.value })
        }
        onKeyDown={onKeyDown}
        aria-label={strings.composer.messageLabel}
      />
      <div className="composer-bar">
        <span className="composer-hint">
          {busy
            ? strings.composer.busy
            : connected
              ? strings.chat.composerHint
              : strings.chat.waitingForGateway}
        </span>
        <span className="composer-bar-spacer" />
        {busy ? (
          <button className="composer-stop" onClick={() => controller.interrupt()}>
            <Square size={12} fill="currentColor" /> {strings.composer.stop}
          </button>
        ) : null}
        <button
          className="composer-send"
          onClick={send}
          disabled={!text.trim() || !connected}
          title={strings.composer.send}
          aria-label={strings.composer.send}
        >
          <Send size={16} />
        </button>
      </div>
    </div>
  );
}
