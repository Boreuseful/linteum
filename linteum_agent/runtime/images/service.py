"""Image attachment admission and resolution over the existing ArtifactStore."""

from __future__ import annotations

import asyncio
import hashlib
from typing import Optional

from .errors import (
    ImageInvalidError,
    ImageTooLargeError,
    ImageUnavailableError,
    ImageUnsupportedError,
)
from .format import (
    ImageFormatError,
    extension_of,
    mime_for_extension,
    parse_image,
)
from .model import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_IMAGES_PER_TOOL_RESULT,
    DEFAULT_MAX_PIXELS,
    DEFAULT_MAX_SIDE,
    ImageAttachmentRef,
    image_part_to_dict,
    make_image_block,
    sanitize_image_name,
    validate_image_block,
)


class ImageAttachmentService:
    """Validate image bytes and store/read them via ``ArtifactStore``.

    The store's ``art:<sha256>`` namespace is reused as the attachment reference
    space; metadata lives in the image block, never in provider-specific fields.
    """

    def __init__(
        self,
        artifacts,
        settings=None,
        *,
        max_bytes: Optional[int] = None,
        max_pixels: Optional[int] = None,
        max_side: Optional[int] = None,
        max_images_per_tool_result: Optional[int] = None,
    ) -> None:
        self.artifacts = artifacts
        if settings is not None:
            max_bytes = getattr(settings, "max_bytes", max_bytes)
            max_pixels = getattr(settings, "max_pixels", max_pixels)
            max_side = getattr(settings, "max_side", max_side)
            max_images_per_tool_result = getattr(
                settings, "max_images_per_tool_result",
                max_images_per_tool_result,
            )
        self.max_bytes = int(max_bytes if max_bytes is not None else DEFAULT_MAX_BYTES)
        self.max_pixels = int(
            max_pixels if max_pixels is not None else DEFAULT_MAX_PIXELS
        )
        self.max_side = int(max_side if max_side is not None else DEFAULT_MAX_SIDE)
        self.max_images_per_tool_result = int(
            max_images_per_tool_result
            if max_images_per_tool_result is not None
            else DEFAULT_MAX_IMAGES_PER_TOOL_RESULT
        )

    @property
    def available(self) -> bool:
        return bool(getattr(self.artifacts, "available", False))

    async def admit_bytes(
        self,
        data: bytes,
        *,
        filename_hint: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> dict:
        """Validate bytes, persist them, and return the image-block dict."""
        if not self.available:
            raise ImageUnsupportedError("image attachment store is unavailable")
        if not isinstance(data, (bytes, bytearray)):
            raise ImageInvalidError("image data must be bytes")
        raw = bytes(data)
        if len(raw) > self.max_bytes:
            raise ImageTooLargeError(
                f"image is {len(raw)} bytes; limit is {self.max_bytes}"
            )
        try:
            info = parse_image(raw)
        except ImageFormatError as exc:
            if exc.unsupported:
                raise ImageUnsupportedError(str(exc)) from exc
            raise ImageInvalidError(str(exc)) from exc

        extension = extension_of(filename_hint)
        if extension is not None:
            expected = mime_for_extension(extension)
            if expected is None or expected != info.mime:
                raise ImageInvalidError(
                    f"file extension {extension!r} does not match {info.mime}"
                )
        if info.width > self.max_side or info.height > self.max_side:
            raise ImageTooLargeError(
                f"image side {info.width}x{info.height} exceeds {self.max_side}"
            )
        if info.width * info.height > self.max_pixels:
            raise ImageTooLargeError(
                f"image has {info.width * info.height} pixels; "
                f"limit is {self.max_pixels}"
            )

        digest = hashlib.sha256(raw).hexdigest()
        try:
            artifact = await self.artifacts.put(
                raw, mime=info.mime, session_id=session_id,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - store failures are data
            raise ImageUnavailableError(
                "failed to persist image attachment", cause=exc,
            ) from exc
        artifact_hash = getattr(artifact, "hash", None)
        artifact_size = getattr(artifact, "size", None)
        artifact_ref = getattr(artifact, "ref", None)
        if (
            artifact_hash != digest
            or artifact_size != len(raw)
            or not isinstance(artifact_ref, str)
            or not artifact_ref.startswith("art:")
        ):
            raise ImageUnavailableError(
                "attachment store returned mismatched hash or size"
            )
        return make_image_block(
            artifact_ref,
            mime=info.mime,
            size=len(raw),
            width=info.width,
            height=info.height,
            name=sanitize_image_name(filename_hint),
        )

    async def resolve(self, image_part: dict) -> tuple[bytes, dict]:
        """Read an attachment and verify hash, format, size and dimensions."""
        part = image_part_to_dict(image_part)
        problem = validate_image_block(
            part, require_metadata=False, strict_ref=True,
        )
        if problem is not None:
            raise ImageInvalidError(problem)
        if not self.available:
            raise ImageUnavailableError("image attachment store is unavailable")
        ref = ImageAttachmentRef.parse(part["ref"])
        try:
            raw = await self.artifacts.get(ref.hash)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - missing/corrupt is data
            raise ImageUnavailableError(
                f"image attachment {part['ref']} is unavailable", cause=exc,
            ) from exc
        if not isinstance(raw, (bytes, bytearray)):
            raise ImageInvalidError("attachment store returned non-bytes data")
        data = bytes(raw)
        if hashlib.sha256(data).hexdigest() != ref.hash:
            raise ImageInvalidError("attachment bytes do not match its hash")
        try:
            info = parse_image(data)
        except ImageFormatError as exc:
            raise ImageInvalidError(str(exc)) from exc
        if info.mime != part.get("mime"):
            raise ImageInvalidError("attachment media type does not match its block")
        if "bytes" in part and part["bytes"] != len(data):
            raise ImageInvalidError("attachment byte count does not match its block")
        if "width" in part and part["width"] != info.width:
            raise ImageInvalidError("attachment width does not match its block")
        if "height" in part and part["height"] != info.height:
            raise ImageInvalidError("attachment height does not match its block")
        normalized = make_image_block(
            ref.ref,
            mime=info.mime,
            size=len(data),
            width=info.width,
            height=info.height,
            name=part.get("name"),
        )
        for key in ("original_dimensions", "offloaded"):
            if key in part:
                normalized[key] = part[key]
        return data, normalized

    async def verify_exists(self, image_part: dict) -> None:
        """Verify the referenced attachment exists without reading its bytes."""
        part = image_part_to_dict(image_part)
        problem = validate_image_block(
            part, require_metadata=False, strict_ref=True,
        )
        if problem is not None:
            raise ImageInvalidError(problem)
        if not self.available:
            raise ImageUnavailableError("image attachment store is unavailable")
        ref = ImageAttachmentRef.parse(part["ref"])
        try:
            exists = await self.artifacts.exists(ref.hash)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - store errors are data
            raise ImageUnavailableError(
                f"image attachment {part['ref']} is unavailable", cause=exc,
            ) from exc
        if not exists:
            raise ImageUnavailableError(
                f"image attachment {part['ref']} is missing"
            )


__all__ = ["ImageAttachmentService"]
