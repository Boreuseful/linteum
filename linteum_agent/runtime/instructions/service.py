"""Host-side instruction reconcile service for Phase 2 file-touch refresh."""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional, Sequence

from ...bus.event import Event
from .discovery import (
    CandidateGroup,
    build_baseline_groups,
    build_project_group,
    probe_groups,
    resolve_discovery_context,
)
from .model import InstructionChange, UserGlobalRoot
from .reconcile import (
    baseline_active_records,
    baseline_removals,
    build_group_for_scope,
    changes_from_probes,
    partition_changes,
    removal_change,
)
from .render import (
    render_baseline_messages,
    render_change_messages,
    render_empty_baseline_message,
)
from .visible import (
    VisibleChange,
    VisibleInstructions,
    has_any_baseline_record,
    pending_inbox_instructions,
    visible_instruction_changes,
)

TOUCH_TOOLS = frozenset({"read_file", "write_file", "edit_file"})


@dataclass(frozen=True, slots=True)
class PendingInstruction:
    seq: int
    changes: tuple[dict, ...]
    baseline: bool = False
    baseline_identity: Optional[str] = None


@dataclass
class SessionBinding:
    session_id: str
    workspace: object
    workspace_root: Path
    settings: object
    agent: object
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    overlay: list[PendingInstruction] = field(default_factory=list)


class InstructionService:
    """Serialize per-session instruction reconcile and publishing."""

    def __init__(
        self,
        bus,
        *,
        log: Optional[Callable[[dict], None]] = None,
        user_global_roots: Optional[Sequence[UserGlobalRoot]] = None,
    ) -> None:
        self.bus = bus
        self.log = log
        self.user_global_roots = (
            None if user_global_roots is None else tuple(user_global_roots)
        )
        self._bindings: dict[str, SessionBinding] = {}

    # -- bindings -----------------------------------------------------------
    def bind_session(
        self,
        *,
        session_id: str,
        workspace,
        agent,
        settings,
    ) -> None:
        self._bindings[session_id] = SessionBinding(
            session_id=session_id,
            workspace=workspace,
            workspace_root=Path(workspace.root),
            settings=settings,
            agent=agent,
        )

    def unbind_session(self, session_id: str) -> None:
        self._bindings.pop(session_id, None)

    def _binding(self, session_id: str) -> Optional[SessionBinding]:
        return self._bindings.get(session_id)

    def _warn(self, session_id: str, message: str) -> None:
        if self.log is None:
            return
        try:
            self.log({
                "kind": "instructions",
                "level": "warning",
                "msg": message,
                "ts": time.time(),
                "session_id": session_id,
            })
        except Exception:  # noqa: BLE001 - observability must not break
            pass

    # -- hooks --------------------------------------------------------------
    async def on_session_activated(self, session_id: str) -> None:
        binding = self._binding(session_id)
        if binding is None or not binding.settings.enabled:
            return
        try:
            async with binding.lock:
                await self._reconcile_locked(
                    binding, touched_ws_dirs=(), recovery=True,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - opening must not fail
            self._warn(
                session_id,
                f"failed to reconcile workspace instructions: {exc}",
            )

    async def after_tool_success(
        self,
        *,
        session_id: str,
        call_id: str,
        tool_name: str,
        args: dict,
    ) -> None:
        del call_id
        binding = self._binding(session_id)
        if binding is None or not binding.settings.enabled:
            return
        if tool_name not in TOUCH_TOOLS:
            return
        if not isinstance(args, dict):
            return
        path = args.get("path")
        if not isinstance(path, str) or not path:
            return
        try:
            target = binding.workspace.resolve(path, mode="read")
        except Exception:  # noqa: BLE001 - invalid/out-of-workspace path ignored
            return
        try:
            relative = target.relative_to(binding.workspace.root)
        except ValueError:
            return
        touched: list[str] = []
        acc: list[str] = []
        for part in relative.parts[:-1]:
            acc.append(part)
            touched.append("/".join(acc))
        try:
            async with binding.lock:
                await self._reconcile_locked(
                    binding,
                    touched_ws_dirs=tuple(touched),
                    recovery=False,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - refresh must not break tool
            self._warn(
                session_id,
                f"failed to refresh workspace instructions: {exc}",
            )

    # -- effective views ----------------------------------------------------
    def _prune_overlay(
        self, binding: SessionBinding, view: VisibleInstructions,
    ) -> None:
        kept: list[PendingInstruction] = []
        for entry in binding.overlay:
            if entry.changes:
                reflected = True
                for change in entry.changes:
                    current = view.changes.get(change["scope"])
                    if current is None or (
                        current.action != change["action"]
                        or current.path != change["path"]
                        or current.digest != change["digest"]
                    ):
                        reflected = False
                        break
                if reflected:
                    continue
            elif entry.baseline:
                active_baseline = any(
                    change.action in ("set", "replace")
                    and (
                        change.from_baseline
                        or scope in view.baseline_scopes
                    )
                    for scope, change in view.changes.items()
                )
                if (
                    view.has_visible_baseline
                    and view.latest_baseline_identity
                    == entry.baseline_identity
                    and not active_baseline
                ):
                    continue
            kept.append(entry)
        binding.overlay = kept

    def _effective_view(
        self,
        binding: SessionBinding,
        state,
        base: VisibleInstructions,
        *,
        include_inbox: bool,
    ) -> VisibleInstructions:
        changes = dict(base.changes)
        baseline_scopes = set(base.baseline_scopes)
        has_baseline = base.has_visible_baseline
        identity = base.latest_baseline_identity

        def apply_changes(
            items: Sequence[dict],
            *,
            index: int,
            is_baseline: bool,
        ) -> None:
            for item in items:
                scope = item["scope"]
                previous = changes.get(scope)
                changes[scope] = VisibleChange(
                    scope=scope,
                    path=item["path"],
                    digest=item["digest"],
                    action=item["action"],
                    source_index=index,
                    from_baseline=(
                        previous.from_baseline
                        if previous is not None
                        else (is_baseline or scope in baseline_scopes)
                    ),
                )

        if include_inbox:
            for pos, message in enumerate(pending_inbox_instructions(state)):
                source = message["source"]
                is_baseline = source.get("baseline") is True
                if is_baseline:
                    has_baseline = True
                    identity = source.get("baseline_identity")
                    for item in source.get("changes") or ():
                        baseline_scopes.add(item["scope"])
                apply_changes(
                    source.get("changes") or (),
                    index=-2 - pos,
                    is_baseline=is_baseline,
                )
        for entry in binding.overlay:
            if entry.baseline:
                has_baseline = True
                if entry.baseline_identity is not None:
                    identity = entry.baseline_identity
                for item in entry.changes:
                    baseline_scopes.add(item["scope"])
            apply_changes(
                entry.changes,
                index=-1,
                is_baseline=entry.baseline,
            )
        return VisibleInstructions(
            changes=changes,
            latest_baseline_identity=identity,
            has_visible_baseline=has_baseline,
            baseline_scopes=frozenset(baseline_scopes),
        )

    # -- reconcile ----------------------------------------------------------
    async def _reconcile_locked(
        self,
        binding: SessionBinding,
        *,
        touched_ws_dirs: tuple[str, ...],
        recovery: bool,
    ) -> None:
        settings = binding.settings
        context = await asyncio.to_thread(
            resolve_discovery_context,
            binding.workspace_root,
            settings,
            user_global_roots=self.user_global_roots,
        )
        for warning in context.warnings:
            self._warn(binding.session_id, warning)
        if context.project_root is None or context.identity is None:
            return
        identity = context.identity

        state = binding.agent.state
        base_view = visible_instruction_changes(state)
        self._prune_overlay(binding, base_view)
        effective = self._effective_view(
            binding, state, base_view, include_inbox=recovery,
        )
        has_history = (
            has_any_baseline_record(state)
            or any(entry.baseline for entry in binding.overlay)
        )

        baseline_groups = list(build_baseline_groups(context, settings))
        groups_by_id: dict[str, CandidateGroup] = {
            group.group: group for group in baseline_groups
        }
        # touched workspace directories -> project-relative groups
        workspace_project_rel = ""
        if context.project_root != context.workspace_root:
            workspace_project_rel = Path(os.path.relpath(
                context.workspace_root, context.project_root,
            )).as_posix()
        for ws_dir in touched_ws_dirs:
            project_dir = (
                ws_dir
                if workspace_project_rel in ("", ".")
                else f"{workspace_project_rel}/{ws_dir}"
            )
            group = build_project_group(context, settings, project_dir)
            if group is not None and group.group not in groups_by_id:
                groups_by_id[group.group] = group

        # visible active scopes add their groups; outside groups become removes
        outside_removals: list[InstructionChange] = []
        for scope, record in effective.active_changes().items():
            group = build_group_for_scope(scope, context, settings)
            if group is None:
                outside_removals.append(
                    removal_change(scope, record, context, settings)
                )
                continue
            if group.group not in groups_by_id:
                groups_by_id[group.group] = group

        all_groups = [
            *baseline_groups,
            *(
                group for key, group in groups_by_id.items()
                if key not in {item.group for item in baseline_groups}
            ),
        ]
        probes = await asyncio.to_thread(probe_groups, all_groups, settings)
        probes_by_group = {probe.group: probe for probe in probes}
        baseline_probes = [
            probes_by_group[group.group]
            for group in baseline_groups
            if group.group in probes_by_group
        ]
        for probe in probes:
            for warning in probe.warnings:
                self._warn(binding.session_id, warning)

        baseline_files = []
        for probe in baseline_probes:
            if not probe.failed:
                baseline_files.extend(probe.loaded)
        baseline_failed = any(probe.failed for probe in baseline_probes)

        doc_messages: list[dict] = []
        desired_scopes: set[str] = set()

        def desired_records(messages: list[dict]) -> dict[str, tuple[str, str]]:
            if not messages:
                return {}
            source = messages[0]["source"]
            return {
                item["scope"]: (item["path"], item["digest"])
                for item in source.get("changes") or ()
                if item.get("action") in ("set", "replace")
            }

        def active_map(view: VisibleInstructions) -> dict[str, tuple[str, str]]:
            records = baseline_active_records(view, context, settings)
            return {
                scope: (record.path, record.digest)
                for scope, record in records.items()
            }

        if recovery:
            if effective.has_visible_baseline:
                if baseline_failed:
                    doc_messages = []
                else:
                    candidate = (
                        render_baseline_messages(
                            baseline_files,
                            max_bytes=settings.max_bytes,
                            baseline_identity=identity,
                            replacement=True,
                        )
                        if baseline_files else []
                    )
                    matches = (
                        effective.latest_baseline_identity == identity
                        and active_map(effective) == desired_records(candidate)
                    )
                    if not matches:
                        if baseline_files:
                            doc_messages = candidate
                            desired_scopes = set(desired_records(candidate))
                        else:
                            doc_messages = [
                                render_empty_baseline_message(identity)
                            ]
                            desired_scopes = set()
            elif has_history:
                if baseline_files:
                    doc_messages = render_baseline_messages(
                        baseline_files,
                        max_bytes=settings.max_bytes,
                        baseline_identity=identity,
                        replacement=True,
                    )
                    desired_scopes = set(desired_records(doc_messages))
            else:
                if baseline_files:
                    doc_messages = render_baseline_messages(
                        baseline_files,
                        max_bytes=settings.max_bytes,
                        baseline_identity=identity,
                        replacement=False,
                    )
                    desired_scopes = set(desired_records(doc_messages))
        else:
            if effective.has_visible_baseline:
                if (
                    effective.latest_baseline_identity != identity
                    and not baseline_failed
                ):
                    if baseline_files:
                        doc_messages = render_baseline_messages(
                            baseline_files,
                            max_bytes=settings.max_bytes,
                            baseline_identity=identity,
                            replacement=True,
                        )
                        desired_scopes = set(desired_records(doc_messages))
                    else:
                        doc_messages = [
                            render_empty_baseline_message(identity)
                        ]
                        desired_scopes = set()
            elif has_history:
                if baseline_files:
                    doc_messages = render_baseline_messages(
                        baseline_files,
                        max_bytes=settings.max_bytes,
                        baseline_identity=identity,
                        replacement=True,
                    )
                    desired_scopes = set(desired_records(doc_messages))
            elif baseline_files:
                doc_messages = render_baseline_messages(
                    baseline_files,
                    max_bytes=settings.max_bytes,
                    baseline_identity=identity,
                    replacement=False,
                )
                desired_scopes = set(desired_records(doc_messages))

        raw_changes = changes_from_probes(
            probes, effective.changes, context, settings,
        )
        raw_changes.extend(outside_removals)

        if doc_messages:
            baseline_candidate_scopes = {
                candidate.scope
                for group in baseline_groups
                for candidate in group.candidates
            }
            filtered: list[InstructionChange] = []
            for change in raw_changes:
                if change.scope in baseline_candidate_scopes:
                    continue
                filtered.append(change)
            removals = baseline_removals(
                effective, desired_scopes, context, settings,
            )
            # Drop removals for scopes the baseline document now represents.
            removals = [
                item for item in removals if item.scope not in desired_scopes
            ]
            combined: dict[str, InstructionChange] = {
                item.scope: item for item in filtered
            }
            for item in removals:
                combined.setdefault(item.scope, item)
            raw_changes = list(combined.values())
            raw_changes.sort(
                key=lambda item: (item.order_key, item.scope),
            )

        baseline_changes, subfolder_changes = partition_changes(
            raw_changes, context, settings,
        )

        # Publish in deterministic order: baseline doc, baseline range, subfolder.
        if doc_messages:
            source = doc_messages[0]["source"]
            await self._publish_messages(
                binding,
                doc_messages,
                baseline=bool(source.get("baseline")),
                baseline_identity=source.get("baseline_identity"),
            )
        for batch in (baseline_changes, subfolder_changes):
            if not batch:
                continue
            messages = render_change_messages(
                batch,
                max_bytes=settings.max_bytes,
                baseline_identity=identity,
            )
            if not messages:
                continue
            await self._publish_messages(
                binding,
                messages,
                baseline=False,
                baseline_identity=identity,
            )

        # Trim overlay entries already reflected in State.
        self._prune_overlay(
            binding, visible_instruction_changes(binding.agent.state),
        )

    async def _publish_messages(
        self,
        binding: SessionBinding,
        messages: list[dict],
        *,
        baseline: bool,
        baseline_identity: Optional[str],
    ) -> bool:
        if not messages:
            return False
        payload = (
            {"message": messages[0]}
            if len(messages) == 1
            else {"messages": list(messages)}
        )
        ev = Event.create(
            "context.instructions.injected",
            payload,
            session_id=binding.session_id,
            trace_id=binding.agent.state.trace_id,
        )
        try:
            committed = await self.bus.publish(ev)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - degradation only logs
            self._warn(
                binding.session_id,
                f"failed to publish workspace instructions: {exc}",
            )
            return False
        if committed is None:
            self._warn(
                binding.session_id,
                "workspace instruction injection was not committed",
            )
            return False
        source = messages[0]["source"]
        binding.overlay.append(PendingInstruction(
            seq=int(getattr(committed, "seq", 0) or 0),
            changes=tuple(dict(item) for item in source.get("changes") or ()),
            baseline=bool(source.get("baseline", baseline)),
            baseline_identity=source.get("baseline_identity", baseline_identity),
        ))
        return True


__all__ = [
    "InstructionService",
    "PendingInstruction",
    "TOUCH_TOOLS",
]
