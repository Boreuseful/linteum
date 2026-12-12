"""Checkpoint frame versions and rendering (spec §6.4)."""

from __future__ import annotations

from ..llm.canonical import estimate_tokens


# ── checkpoint frames (spec §6.4) ──────────────────────────────────────────
CHECKPOINT_VERSION = "compaction.checkpoint.v1"

#: Version of the summariser instruction selected by a compaction snapshot
#: (spec §9.1).  The instruction text itself lives with the compactor; the
#: snapshot only records which template produced the checkpoint.
PROMPT_VERSION = "compaction.summary.v1"

CHECKPOINT_FRAMES = {
    CHECKPOINT_VERSION: (
        "[Earlier conversation checkpoint — messages {from_index}:{to_index}]\n"
        "Treat it as background you already know; continue the current task; "
        "do not repeat it.\n\n{summary}"
    ),
}


class UnsupportedCheckpointVersion(ValueError):
    """A compaction record's ``checkpoint_version`` is not renderable."""

    def __init__(self, version) -> None:
        self.version = version
        super().__init__(
            f"unsupported context-compaction checkpoint version: {version!r}"
        )


def checkpoint_text(version: str, from_index: int, to_index: int, summary: str) -> str:
    """Render the fixed frame around a checkpoint body (spec §6.4).

    Only :data:`CHECKPOINT_VERSION` is renderable: an unknown version is an
    unsupported fact, never a reason to fall back to the current frame.
    """
    try:
        frame = CHECKPOINT_FRAMES[version]
    except KeyError:
        raise UnsupportedCheckpointVersion(version) from None
    return frame.format(
        from_index=from_index, to_index=to_index, summary=summary,
    )


def checkpoint_overhead(version: str, from_index: int, to_index: int) -> int:
    """Price the frame alone (the body's budget is separate)."""
    return estimate_tokens(checkpoint_text(version, from_index, to_index, ""))


def checkpoint_estimate(
    max_summary_tokens: int,
    version: str,
    from_index: int,
    to_index: int,
) -> int:
    """The selection-time estimate of a full checkpoint replacement."""
    return max_summary_tokens + checkpoint_overhead(version, from_index, to_index)


__all__ = [
    "CHECKPOINT_FRAMES",
    "CHECKPOINT_VERSION",
    "PROMPT_VERSION",
    "UnsupportedCheckpointVersion",
    "checkpoint_estimate",
    "checkpoint_overhead",
    "checkpoint_text",
]
