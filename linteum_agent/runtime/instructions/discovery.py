"""Workspace instruction discovery, bounded reads and group de-duplication."""

from __future__ import annotations

import os
import stat as stat_module
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Sequence

from .digest import baseline_identity, content_digest, trimmed_digest
from .model import BaselineLoad, InstructionFile, UserGlobalRoot
from .render import render_baseline_messages

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids config import cycles
    from ...config.schema import InstructionSettings

USER_GLOBAL_FILE = "AGENTS.md"


def _default_user_global_roots() -> tuple[UserGlobalRoot, ...]:
    # Imported lazily so importing the instructions package never pulls in the
    # config schema / runtime.context graph (context.range imports payload).
    from ...config.paths import (
        AGENTS_HOME_ENV,
        HOME_ENV,
        linteum_agents_home,
        linteum_home,
    )

    home_override = os.environ.get(HOME_ENV)
    agents_override = os.environ.get(AGENTS_HOME_ENV)
    return (
        UserGlobalRoot(
            root_id="linteum",
            home=linteum_home(),
            display=(
                "$LINTEUM_HOME"
                if home_override and home_override.strip()
                else "~/.linteum"
            ),
        ),
        UserGlobalRoot(
            root_id="agents",
            home=linteum_agents_home(),
            display=(
                "$LINTEUM_AGENTS_HOME"
                if agents_override and agents_override.strip()
                else "~/.agents"
            ),
        ),
    )


def resolve_project_root(
    workspace_root: Path,
    markers: Sequence[str],
) -> tuple[Optional[Path], Optional[str]]:
    """Find the first ancestor (incl. workspace) containing any marker."""
    workspace = Path(workspace_root).expanduser().resolve()
    if not markers:
        return workspace, None
    current = workspace
    while True:
        for marker in markers:
            candidate = current / marker
            try:
                os.stat(candidate)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError as exc:
                return None, (
                    f"cannot probe project root marker {marker!r}: "
                    f"{type(exc).__name__}"
                )
            return current, None
        parent = current.parent
        if parent == current:
            return workspace, None
        current = parent


def _directories_between(project_root: Path, workspace_root: Path) -> list[Path]:
    if project_root == workspace_root:
        return [project_root]
    relative = os.path.relpath(workspace_root, project_root)
    if relative == ".":
        return [project_root]
    result = [project_root]
    current = project_root
    for part in Path(relative).parts:
        current = current / part
        result.append(current)
    return result


def _read_group(
    candidates: Sequence[tuple[str, str, Path, str]],
    max_source_bytes: int,
    warnings: list[str],
    group_label: str,
) -> list[InstructionFile]:
    loaded: list[InstructionFile] = []
    seen: set[str] = set()
    for scope, display_path, absolute_path, chain in candidates:
        try:
            info = os.stat(absolute_path)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            warnings.append(
                f"workspace instruction group {group_label!r} skipped: "
                f"{type(exc).__name__} reading metadata"
            )
            return []
        if not stat_module.S_ISREG(info.st_mode):
            continue
        if info.st_size > max_source_bytes:
            continue
        try:
            with open(absolute_path, "rb") as handle:
                raw = handle.read(max_source_bytes + 1)
        except OSError as exc:
            warnings.append(
                f"workspace instruction group {group_label!r} skipped: "
                f"{type(exc).__name__} reading file"
            )
            return []
        if len(raw) > max_source_bytes:
            continue
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            warnings.append(
                f"workspace instruction group {group_label!r} skipped: "
                "invalid UTF-8"
            )
            return []
        key = trimmed_digest(content)
        if key in seen:
            continue
        seen.add(key)
        loaded.append(InstructionFile(
            scope=scope,
            display_path=display_path,
            absolute_path=absolute_path,
            content=content,
            digest=content_digest(content),
            chain=chain,
        ))
    return loaded


def _discover_files(
    workspace_root: Path,
    settings: "InstructionSettings",
    user_global_roots: Sequence[UserGlobalRoot],
) -> tuple[Optional[list[InstructionFile]], list[str], Optional[Path]]:
    warnings: list[str] = []
    workspace = Path(workspace_root).expanduser().resolve()
    project_root, warning = resolve_project_root(
        workspace, settings.project_root_markers
    )
    if warning is not None or project_root is None:
        warnings.append(warning or "project root is unavailable")
        return None, warnings, None

    files: list[InstructionFile] = []
    if user_global_roots:
        candidates = []
        for root in user_global_roots:
            candidates.append((
                f"user-global:{root.root_id}:{USER_GLOBAL_FILE}",
                f"{root.display}/{USER_GLOBAL_FILE}",
                Path(root.home).expanduser() / USER_GLOBAL_FILE,
                "user-global",
            ))
        files.extend(_read_group(
            candidates, settings.max_source_bytes, warnings, "user-global"
        ))

    for directory in _directories_between(project_root, workspace):
        if directory == project_root:
            relative_dir = "."
        else:
            relative_dir = Path(
                os.path.relpath(directory, project_root)
            ).as_posix()
        prefix = "" if relative_dir == "." else relative_dir + "/"
        candidates = []
        for name in (
            *settings.instruction_file_candidates,
            *settings.local_instruction_file_candidates,
        ):
            candidates.append((
                f"project:{relative_dir}:{name}",
                prefix + name,
                directory / name,
                "project",
            ))
        if not candidates:
            continue
        files.extend(_read_group(
            candidates,
            settings.max_source_bytes,
            warnings,
            f"project:{relative_dir}",
        ))
    return files, warnings, project_root


def load_baseline_sync(
    workspace_root: Path,
    settings: "InstructionSettings",
    *,
    user_global_roots: Optional[Sequence[UserGlobalRoot]] = None,
) -> BaselineLoad:
    """Discover, de-duplicate, render and size-cap the baseline synchronously."""
    if not settings.enabled:
        return BaselineLoad(None, ())
    roots = (
        _default_user_global_roots()
        if user_global_roots is None
        else tuple(user_global_roots)
    )
    files, warnings, project_root = _discover_files(
        workspace_root, settings, roots
    )
    if not files:
        return BaselineLoad(None, tuple(warnings), ())
    workspace = Path(workspace_root).expanduser().resolve()
    assert project_root is not None
    if project_root == workspace:
        relative_root = ""
    else:
        relative_root = Path(
            os.path.relpath(project_root, workspace)
        ).as_posix()
    identity = baseline_identity(
        project_root_relative=relative_root,
        project_root_markers=settings.project_root_markers,
        max_bytes=settings.max_bytes,
        max_source_bytes=settings.max_source_bytes,
        instruction_file_candidates=settings.instruction_file_candidates,
        local_instruction_file_candidates=(
            settings.local_instruction_file_candidates
        ),
        user_global_roots=[root.root_id for root in roots],
    )
    messages = tuple(render_baseline_messages(
        files,
        max_bytes=settings.max_bytes,
        baseline_identity=identity,
    ))
    message = messages[0] if messages else None
    return BaselineLoad(message, tuple(warnings), messages)




# ── phase 2: reusable candidate groups and probing ─────────────────────────

@dataclass(frozen=True, slots=True)
class CandidateSpec:
    """One instruction candidate before reading."""

    scope: str
    display_path: str
    absolute_path: Path
    chain: str
    group: str
    project_dir: Optional[str] = None
    workspace_dir: Optional[str] = None
    candidate_index: int = 0
    order_key: tuple = ()


@dataclass(frozen=True, slots=True)
class CandidateGroup:
    """All candidates in one dedupe group."""

    group: str
    chain: str
    candidates: tuple[CandidateSpec, ...]
    project_dir: Optional[str] = None
    workspace_dir: Optional[str] = None


@dataclass(frozen=True, slots=True)
class DiscoveryContext:
    """Resolved project root, baseline dirs and identity for one reconcile."""

    workspace_root: Path
    project_root: Optional[Path]
    project_root_relative: str
    user_global_roots: tuple[UserGlobalRoot, ...]
    baseline_dirs: tuple[str, ...]
    identity: Optional[str]
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class GroupProbe:
    """Result of reading one candidate group."""

    group: str
    chain: str
    project_dir: Optional[str]
    workspace_dir: Optional[str]
    candidates: tuple[CandidateSpec, ...]
    failed: bool = False
    loaded: tuple[InstructionFile, ...] = ()
    files_by_scope: dict = field(default_factory=dict)
    status_by_scope: dict = field(default_factory=dict)
    suppressed_by: dict = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


def default_user_global_roots() -> tuple[UserGlobalRoot, ...]:
    """Public wrapper used by the host service and tests."""
    return _default_user_global_roots()


def _project_relative_root(project_root: Path, workspace_root: Path) -> str:
    if project_root == workspace_root:
        return ""
    return Path(os.path.relpath(project_root, workspace_root)).as_posix()


def resolve_discovery_context(
    workspace_root: Path,
    settings: "InstructionSettings",
    *,
    user_global_roots: Optional[Sequence[UserGlobalRoot]] = None,
) -> DiscoveryContext:
    """Resolve project root/dirs/identity without reading instruction files."""
    workspace = Path(workspace_root).expanduser().resolve()
    roots = (
        _default_user_global_roots()
        if user_global_roots is None
        else tuple(user_global_roots)
    )
    project_root, warning = resolve_project_root(
        workspace, settings.project_root_markers,
    )
    if warning is not None or project_root is None:
        return DiscoveryContext(
            workspace_root=workspace,
            project_root=None,
            project_root_relative="",
            user_global_roots=roots,
            baseline_dirs=(),
            identity=None,
            warnings=(warning or "project root is unavailable",),
        )
    dirs: list[str] = []
    for directory in _directories_between(project_root, workspace):
        if directory == project_root:
            dirs.append(".")
        else:
            dirs.append(Path(os.path.relpath(directory, project_root)).as_posix())
    relative_root = _project_relative_root(project_root, workspace)
    identity = baseline_identity(
        project_root_relative=relative_root,
        project_root_markers=settings.project_root_markers,
        max_bytes=settings.max_bytes,
        max_source_bytes=settings.max_source_bytes,
        instruction_file_candidates=settings.instruction_file_candidates,
        local_instruction_file_candidates=(
            settings.local_instruction_file_candidates
        ),
        user_global_roots=[root.root_id for root in roots],
    )
    return DiscoveryContext(
        workspace_root=workspace,
        project_root=project_root,
        project_root_relative=relative_root,
        user_global_roots=roots,
        baseline_dirs=tuple(dirs),
        identity=identity,
    )


def _workspace_relative_dir(
    absolute_dir: Path, workspace_root: Path,
) -> Optional[str]:
    try:
        rel = os.path.relpath(absolute_dir, workspace_root)
    except ValueError:
        return None
    if rel == ".":
        return "."
    if rel == ".." or rel.startswith(".." + os.sep):
        return None
    return Path(rel).as_posix()


def _user_global_group(
    context: DiscoveryContext,
) -> Optional[CandidateGroup]:
    if not context.user_global_roots:
        return None
    candidates = []
    for index, root in enumerate(context.user_global_roots):
        scope = f"user-global:{root.root_id}:{USER_GLOBAL_FILE}"
        candidates.append(CandidateSpec(
            scope=scope,
            display_path=f"{root.display}/{USER_GLOBAL_FILE}",
            absolute_path=Path(root.home).expanduser() / USER_GLOBAL_FILE,
            chain="user-global",
            group="user-global",
            project_dir=None,
            workspace_dir=None,
            candidate_index=0,
            order_key=(0, index, "", 0),
        ))
    return CandidateGroup(
        group="user-global",
        chain="user-global",
        candidates=tuple(candidates),
    )


def _project_group(
    context: DiscoveryContext,
    settings: "InstructionSettings",
    project_dir: str,
) -> Optional[CandidateGroup]:
    if context.project_root is None:
        return None
    normalized = project_dir or "."
    if normalized != ".":
        path = Path(normalized)
        if path.is_absolute() or ".." in path.parts:
            return None
        normalized = path.as_posix()
    absolute_dir = (
        context.project_root
        if normalized == "."
        else context.project_root / normalized
    )
    if normalized not in context.baseline_dirs:
        try:
            resolved = absolute_dir.resolve()
        except (OSError, RuntimeError):
            return None
        workspace = context.workspace_root
        if resolved != workspace and workspace not in resolved.parents:
            return None
    names = (
        *settings.instruction_file_candidates,
        *settings.local_instruction_file_candidates,
    )
    if not names:
        return None
    prefix = "" if normalized == "." else normalized + "/"
    depth = 0 if normalized == "." else len(Path(normalized).parts)
    workspace_dir = _workspace_relative_dir(
        absolute_dir, context.workspace_root,
    )
    candidates = tuple(
        CandidateSpec(
            scope=f"project:{normalized}:{name}",
            display_path=prefix + name,
            absolute_path=absolute_dir / name,
            chain="project",
            group=f"project:{normalized}",
            project_dir=normalized,
            workspace_dir=workspace_dir,
            candidate_index=index,
            order_key=(1, depth, normalized, index),
        )
        for index, name in enumerate(names)
    )
    return CandidateGroup(
        group=f"project:{normalized}",
        chain="project",
        candidates=candidates,
        project_dir=normalized,
        workspace_dir=workspace_dir,
    )


def build_baseline_groups(
    context: DiscoveryContext,
    settings: "InstructionSettings",
) -> tuple[CandidateGroup, ...]:
    groups: list[CandidateGroup] = []
    user_global = _user_global_group(context)
    if user_global is not None:
        groups.append(user_global)
    for project_dir in context.baseline_dirs:
        group = _project_group(context, settings, project_dir)
        if group is not None:
            groups.append(group)
    return tuple(groups)


def build_project_group(
    context: DiscoveryContext,
    settings: "InstructionSettings",
    project_dir: str,
    *,
    allow_outside: bool = False,
) -> Optional[CandidateGroup]:
    group = _project_group(context, settings, project_dir)
    if group is None:
        return None
    if not allow_outside:
        normalized = group.project_dir or "."
        if (
            normalized not in context.baseline_dirs
            and group.workspace_dir is None
        ):
            return None
    return group


def build_user_global_group(
    context: DiscoveryContext,
) -> Optional[CandidateGroup]:
    return _user_global_group(context)


def _probe_group(
    group: CandidateGroup,
    settings: "InstructionSettings",
) -> GroupProbe:
    warnings: list[str] = []
    status: dict[str, str] = {}
    suppressed: dict[str, str] = {}
    files: dict[str, InstructionFile] = {}
    loaded: list[InstructionFile] = []
    seen: dict[str, str] = {}

    def failed(message: str) -> GroupProbe:
        return GroupProbe(
            group=group.group,
            chain=group.chain,
            project_dir=group.project_dir,
            workspace_dir=group.workspace_dir,
            candidates=group.candidates,
            failed=True,
            warnings=tuple(warnings + [message]),
        )

    for candidate in group.candidates:
        try:
            info = os.stat(candidate.absolute_path)
        except (FileNotFoundError, NotADirectoryError):
            status[candidate.scope] = "missing"
            continue
        except OSError as exc:
            return failed(
                f"workspace instruction group {group.group!r} skipped: "
                f"{type(exc).__name__} reading metadata"
            )
        if not stat_module.S_ISREG(info.st_mode):
            status[candidate.scope] = "missing"
            continue
        if info.st_size > settings.max_source_bytes:
            status[candidate.scope] = "too_large"
            continue
        try:
            with open(candidate.absolute_path, "rb") as handle:
                raw = handle.read(settings.max_source_bytes + 1)
        except OSError as exc:
            return failed(
                f"workspace instruction group {group.group!r} skipped: "
                f"{type(exc).__name__} reading file"
            )
        if len(raw) > settings.max_source_bytes:
            status[candidate.scope] = "too_large"
            continue
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            return failed(
                f"workspace instruction group {group.group!r} skipped: "
                "invalid UTF-8"
            )
        key = trimmed_digest(content)
        if key in seen:
            status[candidate.scope] = "duplicate"
            suppressed[candidate.scope] = seen[key]
            continue
        seen[key] = candidate.scope
        status[candidate.scope] = "loaded"
        item = InstructionFile(
            scope=candidate.scope,
            display_path=candidate.display_path,
            absolute_path=candidate.absolute_path,
            content=content,
            digest=content_digest(content),
            chain=candidate.chain,
        )
        files[candidate.scope] = item
        loaded.append(item)
    return GroupProbe(
        group=group.group,
        chain=group.chain,
        project_dir=group.project_dir,
        workspace_dir=group.workspace_dir,
        candidates=group.candidates,
        failed=False,
        loaded=tuple(loaded),
        files_by_scope=files,
        status_by_scope=status,
        suppressed_by=suppressed,
        warnings=tuple(warnings),
    )


def probe_groups(
    groups: Sequence[CandidateGroup],
    settings: "InstructionSettings",
) -> tuple[GroupProbe, ...]:
    return tuple(_probe_group(group, settings) for group in groups)


__all__ = [
    "CandidateGroup",
    "CandidateSpec",
    "DiscoveryContext",
    "GroupProbe",
    "build_baseline_groups",
    "build_project_group",
    "build_user_global_group",
    "default_user_global_roots",
    "load_baseline_sync",
    "probe_groups",
    "resolve_discovery_context",
    "resolve_project_root",
]
