import { Paperclip, Send, Square, X } from "lucide-react";
import {
  useEffect,
  useRef,
  useState,
  type ChangeEvent,
  type ClipboardEvent,
  type DragEvent,
  type KeyboardEvent,
} from "react";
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
import { UploadProgress } from "./UploadProgress";

const IMAGE_TYPES = new Set([
  "image/png",
  "image/jpeg",
  "image/webp",
  "image/gif",
]);

interface PendingImage {
  id: string;
  file: File;
  url: string;
}

export function Composer() {
  const strings = useStrings();
  const state = useAppState();
  const text = state.ui.composer;
  const active = state.active;
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [activeIndex, setActiveIndex] = useState(0);
  const [images, setImages] = useState<PendingImage[]>([]);
  const [uploading, setUploading] = useState(false);
  const [uploadProgress, setUploadProgress] = useState<Record<string, number>>({});
  const [uploadError, setUploadError] = useState<string | null>(null);
  const [dragActive, setDragActive] = useState(false);
  const imagesRef = useRef<PendingImage[]>([]);
  const uploadAbortRef = useRef<AbortController | null>(null);
  imagesRef.current = images;
  const gate = canRequestCompaction(state);
  const canImages = state.connection.features.includes("attachments.user");
  const slashContext: SlashCommandContext = {
    showCompact: active !== null,
    compact: gate,
    strings,
  };
  const commands = slashCommands(strings, slashContext);

  const filtered = (() => {
    if (images.length > 0 || !text.startsWith("/") || text.includes("\n")) return [];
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

  useEffect(
    () => () => {
      for (const image of imagesRef.current) URL.revokeObjectURL(image.url);
    },
    [],
  );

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

  const addFiles = (fileList: FileList | File[] | null) => {
    if (!fileList) return;
    if (uploading) return;
    if (!canImages) {
      setUploadError(strings.composer.attachUnavailable);
      return;
    }
    setUploadError(null);
    const added: PendingImage[] = [];
    for (const file of Array.from(fileList)) {
      if (!IMAGE_TYPES.has(file.type)) {
        setUploadError(`${strings.composer.imageUploadFailed}: ${file.name}`);
        continue;
      }
      added.push({
        id: `${Date.now()}-${Math.random().toString(36).slice(2)}`,
        file,
        url: URL.createObjectURL(file),
      });
    }
    if (added.length > 0) setImages((current) => [...current, ...added]);
  };

  const onFileChange = (event: ChangeEvent<HTMLInputElement>) => {
    addFiles(event.target.files);
    event.target.value = "";
  };

  const onPaste = (event: ClipboardEvent<HTMLTextAreaElement>) => {
    const files: File[] = [];
    for (const item of Array.from(event.clipboardData.items)) {
      if (item.kind !== "file") continue;
      const file = item.getAsFile();
      if (file && IMAGE_TYPES.has(file.type)) files.push(file);
    }
    if (files.length === 0) return;
    addFiles(files);
    if (!event.clipboardData.getData("text/plain").trim()) {
      event.preventDefault();
    }
  };

  const hasFiles = (event: DragEvent<HTMLDivElement>) =>
    Array.from(event.dataTransfer.types).includes("Files");

  const onDragOver = (event: DragEvent<HTMLDivElement>) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = canImages ? "copy" : "none";
    if (canImages) setDragActive(true);
  };

  const onDragLeave = (event: DragEvent<HTMLDivElement>) => {
    if (event.currentTarget.contains(event.relatedTarget as Node | null)) return;
    setDragActive(false);
  };

  const onDrop = (event: DragEvent<HTMLDivElement>) => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    setDragActive(false);
    addFiles(Array.from(event.dataTransfer.files));
  };

  const removeImage = (id: string) => {
    setImages((current) => {
      const removed = current.find((image) => image.id === id);
      if (removed) URL.revokeObjectURL(removed.url);
      return current.filter((image) => image.id !== id);
    });
    setUploadProgress((current) => {
      if (!(id in current)) return current;
      const next = { ...current };
      delete next[id];
      return next;
    });
  };

  const clearImages = () => {
    for (const image of imagesRef.current) URL.revokeObjectURL(image.url);
    setImages([]);
    setUploadProgress({});
    setUploadError(null);
  };

  const cancelUpload = () => {
    uploadAbortRef.current?.abort();
  };

  const send = async () => {
    const trimmed = text.trim();
    if (
      (!trimmed && images.length === 0) ||
      !active ||
      state.connection.status !== "ready" ||
      uploading
    ) {
      return;
    }

    if (images.length > 0) {
      if (!canImages) {
        setUploadError(strings.composer.attachUnavailable);
        return;
      }
      setUploading(true);
      setUploadError(null);
      const pending = images;
      const uploadController = new AbortController();
      uploadAbortRef.current = uploadController;
      setUploadProgress(
        Object.fromEntries(pending.map((image) => [image.id, 0])),
      );
      try {
        const result = await controller.sendImagesMessage(
          trimmed,
          pending.map((image) => image.file),
          {
            onProgress: (index, fraction) => {
              const id = pending[index]?.id;
              if (!id) return;
              const value = Math.max(0, Math.min(1, fraction));
              setUploadProgress((current) => {
                if ((current[id] ?? 0) >= value) return current;
                return { ...current, [id]: value };
              });
            },
            signal: uploadController.signal,
          },
        );
        if (result.ok) {
          clearImages();
          return;
        }
        setUploadProgress({});
        if (result.error?.code !== "E_CANCELLED") {
          setUploadError(
            result.error?.message || strings.composer.imageUploadFailed,
          );
        }
      } finally {
        if (uploadAbortRef.current === uploadController) {
          uploadAbortRef.current = null;
        }
        setUploading(false);
      }
      return;
    }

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
      void send();
    }
  };

  const busy = active?.busy === true;
  const connected = state.connection.status === "ready";

  return (
    <div
      className={`composer-shell${dragActive ? " drag-active" : ""}`}
      onDragOver={onDragOver}
      onDragLeave={onDragLeave}
      onDrop={onDrop}
    >
      {dragActive ? (
        <div className="composer-drop-hint">{strings.composer.dropImage}</div>
      ) : null}
      {slashOpen ? (
        <SlashMenu
          commands={filtered}
          activeIndex={activeIndex}
          onSelect={selectCommand}
          onHover={setActiveIndex}
        />
      ) : null}
      {images.length > 0 ? (
        <div className="composer-attachments">
          {images.map((image) => (
            <div className="composer-attachment" key={image.id}>
              <div className="composer-attachment-thumb">
                <img src={image.url} alt={image.file.name} />
                {uploading ? (
                  <UploadProgress progress={uploadProgress[image.id] ?? 0} />
                ) : null}
              </div>
              <span className="composer-attachment-name">{image.file.name}</span>
              <button
                type="button"
                className="composer-attachment-remove"
                onClick={() => removeImage(image.id)}
                title={strings.composer.removeImage}
                aria-label={strings.composer.removeImage}
                disabled={uploading}
              >
                <X size={12} />
              </button>
            </div>
          ))}
        </div>
      ) : null}
      {uploadError ? <div className="composer-error">{uploadError}</div> : null}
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
        onPaste={onPaste}
        aria-label={strings.composer.messageLabel}
      />
      <div className="composer-bar">
        <input
          ref={fileInputRef}
          type="file"
          accept="image/png,image/jpeg,image/webp,image/gif"
          multiple
          className="composer-file-input"
          onChange={onFileChange}
        />
        <button
          type="button"
          className="composer-attach"
          onClick={() => fileInputRef.current?.click()}
          disabled={!connected || !canImages || uploading}
          title={canImages ? strings.composer.attachImage : strings.composer.attachUnavailable}
          aria-label={strings.composer.attachImage}
        >
          <Paperclip size={15} />
        </button>
        <span className="composer-hint">
          {uploading
            ? strings.composer.uploading
            : busy
              ? strings.composer.busy
              : connected
                ? strings.chat.composerHint
                : strings.chat.waitingForGateway}
        </span>
        <span className="composer-bar-spacer" />
        {uploading ? (
          <button
            type="button"
            className="composer-stop"
            onClick={cancelUpload}
          >
            {strings.composer.cancelUpload}
          </button>
        ) : null}
        {busy ? (
          <button className="composer-stop" onClick={() => controller.interrupt()}>
            <Square size={12} fill="currentColor" /> {strings.composer.stop}
          </button>
        ) : null}
        <button
          className="composer-send"
          onClick={() => void send()}
          disabled={(!text.trim() && images.length === 0) || !connected || uploading}
          title={strings.composer.send}
          aria-label={strings.composer.send}
        >
          <Send size={16} />
        </button>
      </div>
    </div>
  );
}
