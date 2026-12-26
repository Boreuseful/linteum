"""Bounded image format / header inspection (Phase 1, no third-party deps).

Only the file signature and the dimensions needed by the admission limits are
read.  The full pixel payload is never decoded here.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Optional

SUPPORTED_MIMES: frozenset[str] = frozenset({
    "image/png", "image/jpeg", "image/webp", "image/gif",
})

_EXTENSION_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

#: JPEG Start-Of-Frame markers that carry the image dimensions.
_JPEG_SOF = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
})


class ImageFormatError(ValueError):
    """The bytes do not carry a supported, parseable image header."""

    def __init__(self, message: str, *, unsupported: bool = False) -> None:
        super().__init__(message)
        self.unsupported = unsupported


@dataclass(frozen=True, slots=True)
class ImageInfo:
    """Detected media type and header dimensions."""

    mime: str
    width: int
    height: int
    size: int


def extension_of(filename_hint: Optional[str]) -> Optional[str]:
    """Return the lower-case extension of the display name, or ``None``."""
    if not isinstance(filename_hint, str) or not filename_hint:
        return None
    name = PurePosixPath(filename_hint.replace("\\", "/")).name
    suffix = PurePosixPath(name).suffix.lower()
    return suffix or None


def mime_for_extension(extension: Optional[str]) -> Optional[str]:
    if not extension:
        return None
    return _EXTENSION_MIMES.get(extension.lower())


def sniff_mime(data: bytes) -> Optional[str]:
    """Identify a supported image format from its signature."""
    if not isinstance(data, (bytes, bytearray)):
        return None
    raw = bytes(data)
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"GIF87a") or raw.startswith(b"GIF89a"):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _png_size(data: bytes) -> Optional[tuple[int, int]]:
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    if data[12:16] != b"IHDR":
        return None
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    return width, height


def _gif_size(data: bytes) -> Optional[tuple[int, int]]:
    if len(data) < 10 or not data.startswith((b"GIF87a", b"GIF89a")):
        return None
    width = int.from_bytes(data[6:8], "little")
    height = int.from_bytes(data[8:10], "little")
    return width, height


def _jpeg_size(data: bytes) -> Optional[tuple[int, int]]:
    if len(data) < 4 or data[:3] != b"\xff\xd8\xff":
        return None
    index = 2
    size = len(data)
    while index < size:
        if data[index] != 0xFF:
            return None
        while index < size and data[index] == 0xFF:
            index += 1
        if index >= size:
            return None
        marker = data[index]
        index += 1
        if marker == 0xD9:  # end of image before any frame header
            return None
        if marker in (0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
            continue
        if marker == 0xDA:  # start of scan before any frame header
            return None
        if index + 2 > size:
            return None
        length = int.from_bytes(data[index:index + 2], "big")
        if length < 2 or index + length > size:
            return None
        if marker in _JPEG_SOF:
            if length < 7 or index + 7 > size:
                return None
            height = int.from_bytes(data[index + 3:index + 5], "big")
            width = int.from_bytes(data[index + 5:index + 7], "big")
            return width, height
        index += length
    return None


def _webp_size(data: bytes) -> Optional[tuple[int, int]]:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    position = 12
    size = len(data)
    while position + 8 <= size:
        fourcc = data[position:position + 4]
        chunk_size = int.from_bytes(data[position + 4:position + 8], "little")
        payload_start = position + 8
        payload_end = payload_start + chunk_size
        if chunk_size < 0 or payload_end > size:
            return None
        payload = data[payload_start:payload_end]
        if fourcc == b"VP8X":
            if chunk_size < 10:
                return None
            width = int.from_bytes(payload[4:7], "little") + 1
            height = int.from_bytes(payload[7:10], "little") + 1
            return width, height
        if fourcc == b"VP8L":
            if chunk_size < 5 or payload[0] != 0x2F:
                return None
            bits = int.from_bytes(payload[1:5], "little")
            width = (bits & 0x3FFF) + 1
            height = ((bits >> 14) & 0x3FFF) + 1
            return width, height
        if fourcc == b"VP8 ":
            if chunk_size < 10 or payload[3:6] != b"\x9d\x01\x2a":
                return None
            width = int.from_bytes(payload[6:8], "little") & 0x3FFF
            height = int.from_bytes(payload[8:10], "little") & 0x3FFF
            return width, height
        position = payload_end + (chunk_size & 1)
    return None


def parse_image(data: bytes) -> ImageInfo:
    """Detect a supported image and parse its dimensions from the header."""
    raw = bytes(data)
    mime = sniff_mime(raw)
    if mime is None:
        raise ImageFormatError("unsupported or unrecognized image format",
                               unsupported=True)
    if mime == "image/png":
        dimensions = _png_size(raw)
    elif mime == "image/jpeg":
        dimensions = _jpeg_size(raw)
    elif mime == "image/gif":
        dimensions = _gif_size(raw)
    else:
        dimensions = _webp_size(raw)
    if dimensions is None:
        raise ImageFormatError("malformed image header")
    width, height = dimensions
    if width <= 0 or height <= 0:
        raise ImageFormatError("image dimensions must be positive")
    return ImageInfo(mime=mime, width=width, height=height, size=len(raw))


__all__ = [
    "ImageFormatError",
    "ImageInfo",
    "SUPPORTED_MIMES",
    "extension_of",
    "mime_for_extension",
    "parse_image",
    "sniff_mime",
]
