import { useStrings } from "../../hooks/useStrings";
import { store } from "../../hooks/useStore";
import { Dialog } from "../common/Dialog";

/**
 * Confirmation for `session.compaction.delete_last`.
 *
 * The copy is deliberately explicit about the two things undo cannot do:
 * restore trimmed tool output, or rewrite replies already produced from the
 * summary (phase-3 design §8.2).
 */
export function CompactionUndoDialog({
  requestId,
  onClose,
}: {
  requestId: string;
  onClose: () => void;
}) {
  const strings = useStrings();

  return (
    <Dialog title={strings.chat.compactionUndoTitle} onClose={onClose}>
      <p>{strings.chat.compactionUndoBody}</p>
      <div className="compaction-actions">
        <button
          type="button"
          className="btn btn-sm"
          onClick={() => {
            store.dispatch({ type: "intent/undoCompaction", requestId });
            onClose();
          }}
        >
          {strings.chat.compactionUndoConfirm}
        </button>
        <button type="button" className="btn btn-sm" onClick={onClose}>
          {strings.chat.compactionUndoCancel}
        </button>
      </div>
    </Dialog>
  );
}
