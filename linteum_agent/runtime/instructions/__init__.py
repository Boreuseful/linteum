"""Workspace instruction injection (phase 1 baseline)."""

from .digest import baseline_identity, content_digest, trimmed_digest
from .discovery import load_baseline_sync, resolve_project_root
from .loader import load_baseline_message
from .model import (
    AGENT_INSTRUCTIONS_INTRO,
    BaselineLoad,
    COMPACT_AGENT_INSTRUCTIONS_INTRO,
    INSTRUCTION_MESSAGE_HEADROOM,
    INSTRUCTION_SOURCE_FORM,
    INSTRUCTION_SOURCE_KIND,
    INSTRUCTION_SOURCE_SCHEMA,
    InstructionChange,
    InstructionFile,
    MAX_INSTRUCTION_BYTES,
    REPLACEMENT_AGENT_INSTRUCTIONS_INTRO,
    UserGlobalRoot,
)
from .payload import (
    has_baseline_instructions,
    instruction_message_inline_size,
    is_instruction_message,
    validate_instruction_message,
    validate_instruction_payload,
    validate_instruction_source,
)
from .render import (
    as_replacement_baseline,
    render_baseline_message,
    render_baseline_messages,
    render_change_messages,
    render_empty_baseline_message,
)
from .reinject import reinject_compacted_instructions
from .service import InstructionService
from .visible import visible_instruction_changes

__all__ = [
    "AGENT_INSTRUCTIONS_INTRO",
    "BaselineLoad",
    "COMPACT_AGENT_INSTRUCTIONS_INTRO",
    "INSTRUCTION_MESSAGE_HEADROOM",
    "INSTRUCTION_SOURCE_FORM",
    "INSTRUCTION_SOURCE_KIND",
    "INSTRUCTION_SOURCE_SCHEMA",
    "InstructionChange",
    "InstructionFile",
    "InstructionService",
    "MAX_INSTRUCTION_BYTES",
    "REPLACEMENT_AGENT_INSTRUCTIONS_INTRO",
    "UserGlobalRoot",
    "as_replacement_baseline",
    "baseline_identity",
    "content_digest",
    "has_baseline_instructions",
    "instruction_message_inline_size",
    "is_instruction_message",
    "load_baseline_message",
    "load_baseline_sync",
    "reinject_compacted_instructions",
    "render_baseline_message",
    "render_baseline_messages",
    "render_change_messages",
    "render_empty_baseline_message",
    "resolve_project_root",
    "trimmed_digest",
    "validate_instruction_message",
    "validate_instruction_payload",
    "validate_instruction_source",
    "visible_instruction_changes",
]
