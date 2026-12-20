"""Async host-facing baseline loader (filesystem work off the event loop)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Sequence

from .discovery import load_baseline_sync
from .model import BaselineLoad, UserGlobalRoot

if TYPE_CHECKING:  # pragma: no cover
    from ...config.schema import InstructionSettings


async def load_baseline_message(
    workspace_root: Path,
    settings: "InstructionSettings",
    *,
    user_global_roots: Optional[Sequence[UserGlobalRoot]] = None,
) -> BaselineLoad:
    return await asyncio.to_thread(
        load_baseline_sync,
        workspace_root,
        settings,
        user_global_roots=user_global_roots,
    )


__all__ = ["load_baseline_message"]
