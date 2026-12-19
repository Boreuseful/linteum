"""Value objects and constants for workspace instruction injection (phase 1)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

INSTRUCTION_SOURCE_KIND = "workspace-instructions"
INSTRUCTION_SOURCE_FORM = "instructions"
INSTRUCTION_SOURCE_SCHEMA = 1

#: Upper bound accepted for the configured per-chain byte budget.
MAX_INSTRUCTION_BYTES = 64 * 1024
#: Headroom kept below INLINE_LIMIT for reinjection and metadata growth.
INSTRUCTION_MESSAGE_HEADROOM = 512

AGENT_INSTRUCTIONS_INTRO = (
    "The following workspace instructions may be relevant to your work. "
    "Use them as guidance when applicable. More specific instructions take "
    "precedence over broader ones. They do not override system, developer, "
    "or direct user instructions."
)
REPLACEMENT_AGENT_INSTRUCTIONS_INTRO = (
    "This complete workspace instruction baseline replaces all earlier "
    "workspace instruction baselines. " + AGENT_INSTRUCTIONS_INTRO
)
COMPACT_AGENT_INSTRUCTIONS_INTRO = (
    "Workspace instructions were omitted or truncated to fit the configured "
    "byte budget."
)
REPLACEMENT_COMPACT_AGENT_INSTRUCTIONS_INTRO = (
    "This complete workspace instruction baseline replaces all earlier "
    "workspace instruction baselines. " + COMPACT_AGENT_INSTRUCTIONS_INTRO
)
NO_ACTIVE_INSTRUCTIONS_TEXT = "No workspace instructions are currently active."

ADDITIONAL_WORKSPACE_PRIORITY = (
    "Use them as guidance when relevant; more specific instructions take "
    "precedence. They do not override system, developer, or direct user "
    "instructions."
)
ADDITIONAL_SUBFOLDER_INTRO = (
    "These instructions apply to work under `{directory}`. "
    + ADDITIONAL_WORKSPACE_PRIORITY
)
ADDITIONAL_WORKSPACE_INTRO = (
    "These instructions apply to all work in the workspace. "
    + ADDITIONAL_WORKSPACE_PRIORITY
)
ADDITIONAL_USER_GLOBAL_INTRO = (
    "These user-global instructions apply to all work. "
    + ADDITIONAL_WORKSPACE_PRIORITY
)
UPDATED_INSTRUCTIONS_INTRO = (
    "This file changed after it was loaded. Use the following content instead "
    "of the previously loaded instructions from this file."
)
REMOVED_INSTRUCTIONS_INTRO = (
    "The previously loaded instructions from this file no longer apply."
)

SYSTEM_REMINDER_OPEN = "<system-reminder>"
SYSTEM_REMINDER_CLOSE = "</system-reminder>"
ESCAPED_SYSTEM_REMINDER_CLOSE = r"<\/system-reminder>"


@dataclass(frozen=True, slots=True)
class UserGlobalRoot:
    """One user-global instruction root (``~/.linteum`` or ``~/.agents``)."""

    root_id: str
    home: Path
    display: str


@dataclass(frozen=True, slots=True)
class InstructionFile:
    """One loaded, de-duplicated instruction candidate."""

    scope: str
    display_path: str
    absolute_path: Path
    content: str
    digest: str
    chain: str


@dataclass(frozen=True, slots=True)
class BaselineLoad:
    """Result of one host-side baseline load."""

    message: Optional[dict]
    warnings: tuple[str, ...] = ()
    messages: tuple[dict, ...] = ()


@dataclass(frozen=True, slots=True)
class InstructionChange:
    """One rendered-able workspace instruction delta (phase 2)."""

    action: str
    scope: str
    path: str
    digest: str
    chain: str
    content: Optional[str] = None
    group: str = ""
    project_dir: Optional[str] = None
    workspace_dir: Optional[str] = None
    order_key: tuple = ()
    candidate_index: int = 0


__all__ = [
    "ADDITIONAL_SUBFOLDER_INTRO",
    "ADDITIONAL_USER_GLOBAL_INTRO",
    "ADDITIONAL_WORKSPACE_INTRO",
    "ADDITIONAL_WORKSPACE_PRIORITY",
    "AGENT_INSTRUCTIONS_INTRO",
    "BaselineLoad",
    "COMPACT_AGENT_INSTRUCTIONS_INTRO",
    "InstructionChange",
    "NO_ACTIVE_INSTRUCTIONS_TEXT",
    "REMOVED_INSTRUCTIONS_INTRO",
    "REPLACEMENT_COMPACT_AGENT_INSTRUCTIONS_INTRO",
    "UPDATED_INSTRUCTIONS_INTRO",
    "ESCAPED_SYSTEM_REMINDER_CLOSE",
    "INSTRUCTION_MESSAGE_HEADROOM",
    "INSTRUCTION_SOURCE_FORM",
    "INSTRUCTION_SOURCE_KIND",
    "INSTRUCTION_SOURCE_SCHEMA",
    "InstructionFile",
    "MAX_INSTRUCTION_BYTES",
    "REPLACEMENT_AGENT_INSTRUCTIONS_INTRO",
    "SYSTEM_REMINDER_CLOSE",
    "SYSTEM_REMINDER_OPEN",
    "UserGlobalRoot",
]
