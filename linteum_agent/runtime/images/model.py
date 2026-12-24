"""Image attachment reference / block shape helpers (Phase 1)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Optional

from .format import SUPPORTED_MIMES

#: Defaults shared by the service and config schema.
DEFAULT_MAX_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_PIXELS = 16_777_216
DEFAULT_MAX_SIDE = 8192
DEFAULT_MAX_IMAGES_PER_TOOL_RESULT = 8
DEFAULT_MAX_IMAGES_PER_USER_MESSAGE = 8
DEFAULT_MAX_USER_MESSAGE_IMAGE_BYTES = 16 * 1024 * 1024
MAX_DISPLAY_NAME_CHARS = 255

_STRICT_REF = re.compile(r"^art:([0-9a-f]{64})$")
_LEGACY_REF = re.compile(r"^art:([0-9a-f]+)$")

_ALLOWED_IMAGE_KEYS = frozenset({
    "type", "ref", "mime", "bytes", "width", "height", "name",
    "original_dimensions", "offloaded",
})


@dataclass(frozen=True, slots=True)
class ImageAttachmentRef:
    """Parsed ``art:<sha256>`` attachment reference."""

    hash: str

    @classmethod
    def parse(cls, ref: str, *, strict: bool = True) -> "ImageAttachmentRef":
        if not isinstance(ref, str):
            raise ValueError("image reference must be a string")
        pattern = _STRICT_REF if strict else _LEGACY_REF
        match = pattern.match(ref)
        if not match:
            raise ValueError(f"invalid image attachment reference: {ref!r}")
        return cls(match.group(1))

    @property
    def ref(self) -> str:
        return f"art:{self.hash}"


def is_image_block(part: Any) -> bool:
    return isinstance(part, dict) and part.get("type") == "image"


def sanitize_image_name(filename_hint: Optional[str]) -> str:
    """Keep only a display basename, strip control chars, cap at 255 chars."""
    if not isinstance(filename_hint, str) or not filename_hint:
        return ""
    name = filename_hint.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join(
        char for char in name
        if not (unicodedata.category(char) == "Cc" or ord(char) == 127)
    ).strip()
    return cleaned[:MAX_DISPLAY_NAME_CHARS]


def make_image_block(
    ref: str,
    *,
    mime: str,
    size: int,
    width: int,
    height: int,
    name: Optional[str] = None,
) -> dict:
    block: dict = {
        "type": "image",
        "ref": ref,
        "mime": mime,
        "bytes": int(size),
        "width": int(width),
        "height": int(height),
    }
    cleaned = sanitize_image_name(name) if name else ""
    if cleaned:
        block["name"] = cleaned
    return block


def validate_image_block(
    part: Any,
    *,
    require_metadata: bool = True,
    strict_ref: bool = True,
) -> Optional[str]:
    """Return a human-readable problem string, or ``None`` when valid.

    ``require_metadata=False`` keeps old minimal ``{type, ref, mime}`` blocks
    loadable in state/context.  Blocks that carry any of the new metadata are
    held to the strict sha256 reference and complete positive metadata.
    """
    if not isinstance(part, dict):
        return "image part must be an object"
    if part.get("type") != "image":
        return "image part type must be 'image'"
    extra = sorted(set(part) - _ALLOWED_IMAGE_KEYS)
    if extra:
        return f"image part has forbidden field(s): {', '.join(extra)}"
    ref = part.get("ref")
    if not isinstance(ref, str):
        return "image part ref must be a string"
    has_metadata = any(
        key in part for key in ("bytes", "width", "height")
    )
    strict = strict_ref or require_metadata or has_metadata
    pattern = _STRICT_REF if strict else _LEGACY_REF
    if not pattern.match(ref):
        return "image part ref must be art:<sha256>"
    mime = part.get("mime")
    if not isinstance(mime, str) or mime not in SUPPORTED_MIMES:
        return "image part mime is not a supported image type"
    for key in ("bytes", "width", "height"):
        if key not in part:
            if require_metadata or has_metadata:
                return f"image part {key} is required"
            continue
        value = part[key]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            return f"image part {key} must be a positive integer"
    if "name" in part:
        name = part["name"]
        if not isinstance(name, str) or not name or len(name) > MAX_DISPLAY_NAME_CHARS:
            return "image part name is invalid"
        if "/" in name or "\\" in name or any(
            unicodedata.category(char) == "Cc" or ord(char) == 127
            for char in name
        ):
            return "image part name must be a clean basename"
    if "original_dimensions" in part:
        original = part["original_dimensions"]
        if not isinstance(original, (list, tuple)) or len(original) != 2:
            return "image part original_dimensions is invalid"
        if any(
            isinstance(value, bool) or not isinstance(value, int) or value <= 0
            for value in original
        ):
            return "image part original_dimensions is invalid"
    if "offloaded" in part and not isinstance(part["offloaded"], bool):
        return "image part offloaded must be a boolean"
    return None


def validate_text_part(part: Any) -> Optional[str]:
    if not isinstance(part, dict):
        return "content part must be an object"
    if part.get("type") != "text":
        return "content part type must be 'text' or 'image'"
    if set(part) - {"type", "text"}:
        return "text part may only contain 'type' and 'text'"
    if not isinstance(part.get("text"), str):
        return "text part text must be a string"
    return None


def _field(part: Any, key: str, default: Any = None) -> Any:
    if isinstance(part, dict):
        return part.get(key, default)
    return getattr(part, key, default)


def describe_image_block(part: Any) -> str:
    """Deterministic description inserted before an image block."""
    ref = _field(part, "ref", "")
    name = _field(part, "name")
    width = _field(part, "width")
    height = _field(part, "height")
    mime = _field(part, "mime")
    size = _field(part, "bytes")
    label = f'Image "{name}"' if isinstance(name, str) and name else "Image"
    details: list[str] = []
    if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
        details.append(f"{width}x{height} px")
    if isinstance(mime, str) and mime:
        details.append(mime)
    if isinstance(size, int) and size > 0:
        details.append(f"{size} bytes")
    suffix = ("; " + "; ".join(details)) if details else ""
    return f"{label} ({ref}){suffix}."


def image_part_to_dict(part: Any) -> dict:
    """Convert a canonical ImagePart (or already-dict block) to a plain dict."""
    if isinstance(part, dict):
        return dict(part)
    data: dict = {"type": "image", "ref": getattr(part, "ref"), "mime": getattr(part, "mime")}
    for key in ("bytes", "width", "height", "name"):
        value = getattr(part, key, None)
        if value is not None:
            data[key] = value
    original = getattr(part, "original_dimensions", None)
    if original is not None:
        data["original_dimensions"] = list(original)
    offloaded = getattr(part, "offloaded", None)
    if offloaded is not None:
        data["offloaded"] = offloaded
    return data


__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_IMAGES_PER_TOOL_RESULT",
    "DEFAULT_MAX_IMAGES_PER_USER_MESSAGE",
    "DEFAULT_MAX_USER_MESSAGE_IMAGE_BYTES",
    "DEFAULT_MAX_PIXELS",
    "DEFAULT_MAX_SIDE",
    "ImageAttachmentRef",
    "describe_image_block",
    "image_part_to_dict",
    "is_image_block",
    "make_image_block",
    "sanitize_image_name",
    "validate_image_block",
    "validate_text_part",
]
