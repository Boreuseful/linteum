"""Built-in ``read_image`` tool (Phase 1 tools-loading layer)."""

from __future__ import annotations

import asyncio
import inspect
import stat
from typing import Callable

from ..images import (
    ImageTooLargeError,
    ImageUnsupportedError,
    describe_image_block,
)
from ..images.format import parse_image
from ..images.model import DEFAULT_MAX_BYTES, DEFAULT_MAX_PIXELS, DEFAULT_MAX_SIDE
from .decorator import tool
from .errors import WorkspaceViolation
from .results import ToolContent
from .workspace import Workspace, _PATH_PATTERN

_PATH_SCHEMA = {"type": "string", "pattern": _PATH_PATTERN}


def make_image_tools(
    workspace: Workspace,
    images,
    settings,
    route_gate: Callable[[str], bool],
) -> list:
    """Build the workspace-bound ``read_image`` spec when image loading is on.

    The tool table stays static for a session; whether the current route accepts
    images is checked at call time through ``route_gate(session_id)``.
    """
    if not bool(getattr(settings, "enabled", False)):
        return []
    if not bool(getattr(images, "available", False)):
        return []
    max_bytes = int(getattr(settings, "max_bytes", DEFAULT_MAX_BYTES))
    max_pixels = int(getattr(settings, "max_pixels", DEFAULT_MAX_PIXELS))
    max_side = int(getattr(settings, "max_side", DEFAULT_MAX_SIDE))

    @tool(
        "Read an image file from the workspace and return the image itself for viewing. "
        "Use this tool instead of trying to inspect images with code or commands, "
        "installing image libraries, or creating thumbnails. "
        "Supported formats: PNG, JPEG, WebP, GIF. "
        "The tool returns the image itself rather than a text description; "
        "large images are automatically downscaled.",
        {"path": _PATH_SCHEMA},
        required=["path"], side_effect="read", idempotent=True,
        timeout=10, backend="inproc", name="read_image",
    )
    async def read_image(path: str) -> ToolContent:
        try:
            allowed = route_gate(workspace.session_id)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - gate failures are unsupported routes
            allowed = False
        if inspect.isawaitable(allowed):
            allowed = await allowed
        if not allowed:
            raise ImageUnsupportedError(
                "current model route does not declare image input support; "
                "set input_modalities: [text, image] on the selected profile"
            )

        resolved = workspace.resolve(path, mode="read")
        try:
            info = resolved.stat()
        except FileNotFoundError:
            raise WorkspaceViolation(
                "file not found", path=path, kind="not_found",
            ) from None
        except OSError:
            raise WorkspaceViolation(
                "failed to read file", path=path, kind="io_error",
            ) from None
        if not stat.S_ISREG(info.st_mode):
            raise WorkspaceViolation(
                "target is not a regular file", path=path, kind="not_regular_file",
            )
        if info.st_size > max_bytes:
            raise ImageTooLargeError(
                f"image is {info.st_size} bytes; limit is {max_bytes}"
            )
        try:
            with open(resolved, "rb") as handle:
                data = handle.read(max_bytes + 1)
        except OSError:
            raise WorkspaceViolation(
                "failed to read file", path=path, kind="io_error",
            ) from None
        if len(data) > max_bytes:
            raise ImageTooLargeError(
                f"image exceeds {max_bytes} bytes"
            )
        if max_side <= 0 or max_pixels <= 0:
            raise ImageUnsupportedError("invalid image limit configuration")
        try:
            parsed = parse_image(data)
        except Exception:  # noqa: BLE001 - the service owns format errors
            parsed = None
        if parsed is not None:
            if parsed.width > max_side or parsed.height > max_side:
                raise ImageTooLargeError(
                    f"image side {parsed.width}x{parsed.height} exceeds {max_side}"
                )
            if parsed.width * parsed.height > max_pixels:
                raise ImageTooLargeError(
                    f"image has {parsed.width * parsed.height} pixels; "
                    f"limit is {max_pixels}"
                )
        image = await images.admit_bytes(
            data,
            filename_hint=resolved.name,
            session_id=workspace.session_id,
        )
        text_part = {"type": "text", "text": describe_image_block(image)}
        return ToolContent(parts=(text_part, image))

    return [read_image.__tool_spec__]


__all__ = ["make_image_tools"]
