"""Content digests and baseline identity for workspace instructions."""

from __future__ import annotations

import hashlib
import json
from typing import Sequence


def canonical_json(value) -> str:
    """Canonical JSON encoding matching ``runtime.context.messages``."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def content_digest(content: str) -> str:
    """Exact content identity: ``sha256:<hex>`` of the UTF-8 text."""
    return "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


def trimmed_digest(content: str) -> str:
    """Same-group duplicate key: SHA-256 hex of stripped content (no prefix)."""
    return hashlib.sha256(content.strip().encode("utf-8")).hexdigest()


def baseline_identity(
    *,
    project_root_relative: str,
    project_root_markers: Sequence[str],
    max_bytes: int,
    max_source_bytes: int,
    instruction_file_candidates: Sequence[str],
    local_instruction_file_candidates: Sequence[str],
    user_global_roots: Sequence[str],
) -> str:
    """Stable identity of the discovery/precedence/budget configuration."""
    payload = {
        "schema": 1,
        "project_root": project_root_relative,
        "project_root_markers": list(project_root_markers),
        "max_bytes": max_bytes,
        "max_source_bytes": max_source_bytes,
        "instruction_file_candidates": list(instruction_file_candidates),
        "local_instruction_file_candidates": list(local_instruction_file_candidates),
        "user_global_roots": [f"user-global:{root}" for root in user_global_roots],
    }
    blob = canonical_json(payload).encode("utf-8")
    return "sha256:" + hashlib.sha256(blob).hexdigest()


__all__ = [
    "baseline_identity",
    "canonical_json",
    "content_digest",
    "trimmed_digest",
]
