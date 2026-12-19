"""Phase 2 reconcile: probe state transitions and batch partitioning."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional, Sequence

from .discovery import (
    CandidateGroup,
    CandidateSpec,
    DiscoveryContext,
    GroupProbe,
    build_project_group,
    build_user_global_group,
)
from .model import InstructionChange
from .visible import VisibleChange, VisibleInstructions


def parse_project_scope(
    scope: str,
    settings,
) -> Optional[str]:
    """Return the project-relative directory encoded in a project scope."""
    if not isinstance(scope, str) or not scope.startswith("project:"):
        return None
    rest = scope[len("project:"):]
    names = [
        *settings.instruction_file_candidates,
        *settings.local_instruction_file_candidates,
    ]
    for name in sorted(set(names), key=len, reverse=True):
        suffix = ":" + name
        if rest.endswith(suffix) and len(rest) > len(suffix):
            directory = rest[:-len(suffix)]
            return directory or "."
    if ":" not in rest:
        return None
    directory, _ = rest.rsplit(":", 1)
    return directory or "."


def _scope_metadata(
    scope: str,
    context: DiscoveryContext,
    settings,
) -> dict:
    if scope.startswith("user-global:"):
        return {
            "chain": "user-global",
            "group": "user-global",
            "project_dir": None,
            "workspace_dir": None,
            "order_key": (0, 999, "", 0),
            "candidate_index": 0,
        }
    project_dir = parse_project_scope(scope, settings) if (
        scope.startswith("project:")
    ) else None
    if project_dir is None:
        return {
            "chain": "project",
            "group": "unknown",
            "project_dir": None,
            "workspace_dir": None,
            "order_key": (1, 999, scope, 0),
            "candidate_index": 0,
        }
    normalized = project_dir or "."
    depth = 0 if normalized == "." else len(Path(normalized).parts)
    absolute_dir = (
        context.project_root / normalized
        if context.project_root is not None
        else Path(normalized)
    )
    workspace_dir = None
    try:
        rel = os.path.relpath(absolute_dir, context.workspace_root)
    except ValueError:
        rel = ".."
    if rel == ".":
        workspace_dir = "."
    elif rel != ".." and not rel.startswith(".." + os.sep):
        workspace_dir = Path(rel).as_posix()
    return {
        "chain": "project",
        "group": f"project:{normalized}",
        "project_dir": normalized,
        "workspace_dir": workspace_dir,
        "order_key": (1, depth, normalized, 0),
        "candidate_index": 0,
    }


def build_group_for_scope(
    scope: str,
    context: DiscoveryContext,
    settings,
) -> Optional[CandidateGroup]:
    """Build the candidate group containing ``scope`` when allowed."""
    if scope.startswith("user-global:"):
        return build_user_global_group(context)
    if not scope.startswith("project:"):
        return None
    project_dir = parse_project_scope(scope, settings)
    if project_dir is None:
        return None
    return build_project_group(context, settings, project_dir)


def removal_change(
    scope: str,
    record: VisibleChange,
    context: DiscoveryContext,
    settings,
) -> InstructionChange:
    meta = _scope_metadata(scope, context, settings)
    return InstructionChange(
        action="remove",
        scope=scope,
        path=record.path,
        digest=record.digest,
        chain=meta["chain"],
        content=None,
        group=meta["group"],
        project_dir=meta["project_dir"],
        workspace_dir=meta["workspace_dir"],
        order_key=meta["order_key"],
        candidate_index=meta["candidate_index"],
    )


def _change_from_candidate(
    candidate: CandidateSpec,
    *,
    action: str,
    path: str,
    digest: str,
    content: Optional[str],
) -> InstructionChange:
    return InstructionChange(
        action=action,
        scope=candidate.scope,
        path=path,
        digest=digest,
        chain=candidate.chain,
        content=content,
        group=candidate.group,
        project_dir=candidate.project_dir,
        workspace_dir=candidate.workspace_dir,
        order_key=candidate.order_key,
        candidate_index=candidate.candidate_index,
    )


def changes_from_probes(
    probes: Sequence[GroupProbe],
    visible_changes: dict[str, VisibleChange],
    context: DiscoveryContext,
    settings,
) -> list[InstructionChange]:
    """Translate probe results and visible state into ordered changes."""
    result: list[InstructionChange] = []
    for probe in probes:
        if probe.failed:
            continue
        for candidate in probe.candidates:
            status = probe.status_by_scope.get(candidate.scope, "missing")
            previous = visible_changes.get(candidate.scope)
            active = (
                previous is not None
                and previous.action in ("set", "replace")
            )
            if status == "loaded":
                file = probe.files_by_scope.get(candidate.scope)
                if file is None:
                    continue
                if active and previous.digest == file.digest:
                    continue
                action = "replace" if active else "set"
                result.append(_change_from_candidate(
                    candidate,
                    action=action,
                    path=file.display_path,
                    digest=file.digest,
                    content=file.content,
                ))
            elif status in ("missing", "duplicate"):
                if not active:
                    continue
                result.append(_change_from_candidate(
                    candidate,
                    action="remove",
                    path=previous.path,
                    digest=previous.digest,
                    content=None,
                ))
            # too_large keeps the previous visible state untouched
    result.sort(key=lambda item: (item.order_key, item.scope))
    return result


def partition_changes(
    changes: Sequence[InstructionChange],
    context: DiscoveryContext,
    settings,
) -> tuple[list[InstructionChange], list[InstructionChange]]:
    """Split changes into baseline-scope and workspace subfolder batches."""
    baseline: list[InstructionChange] = []
    subfolder: list[InstructionChange] = []
    baseline_dirs = set(context.baseline_dirs)
    for change in changes:
        if change.chain == "user-global":
            baseline.append(change)
            continue
        if change.project_dir in baseline_dirs:
            baseline.append(change)
            continue
        if (
            change.workspace_dir is not None
            and change.workspace_dir not in ("", ".")
        ):
            subfolder.append(change)
            continue
        if change.action == "remove":
            baseline.append(change)
        else:
            subfolder.append(change)
    return baseline, subfolder


def baseline_active_records(
    view: VisibleInstructions,
    context: DiscoveryContext,
    settings,
) -> dict[str, VisibleChange]:
    """Active visible records that belong to the baseline scope set."""
    result: dict[str, VisibleChange] = {}
    baseline_dirs = set(context.baseline_dirs)
    for scope, change in view.changes.items():
        if change.action not in ("set", "replace"):
            continue
        if change.from_baseline or scope in view.baseline_scopes:
            result[scope] = change
            continue
        meta = _scope_metadata(scope, context, settings)
        if meta["chain"] == "user-global":
            result[scope] = change
        elif meta["project_dir"] in baseline_dirs:
            result[scope] = change
    return result


def baseline_removals(
    view: VisibleInstructions,
    desired_scopes: set[str],
    context: DiscoveryContext,
    settings,
) -> list[InstructionChange]:
    """Removals for active baseline records no longer represented."""
    active = baseline_active_records(view, context, settings)
    removals = [
        removal_change(scope, record, context, settings)
        for scope, record in active.items()
        if scope not in desired_scopes
    ]
    removals.sort(key=lambda item: (item.order_key, item.scope))
    return removals


__all__ = [
    "baseline_active_records",
    "baseline_removals",
    "build_group_for_scope",
    "changes_from_probes",
    "parse_project_scope",
    "partition_changes",
    "removal_change",
]
