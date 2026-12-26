"""Image-layer error classes and codes (Phase 1).

Image failures are ordinary :class:`~linteum_agent.runtime.tools.errors.ToolError`
instances so ``read_image`` failures flow through the existing
``tool.call.failed`` path.  The LLM executor also catches :class:`ImageError`
when a live request cannot hydrate an attachment and publishes the same code in
``llm.failed``.
"""

from __future__ import annotations

from ...bus.errors import ErrorCode
from ..tools.errors import ToolError

E_IMAGE_UNSUPPORTED = ErrorCode.E_IMAGE_UNSUPPORTED.value
E_IMAGE_INVALID = ErrorCode.E_IMAGE_INVALID.value
E_IMAGE_TOO_LARGE = ErrorCode.E_IMAGE_TOO_LARGE.value
E_IMAGE_UNAVAILABLE = ErrorCode.E_IMAGE_UNAVAILABLE.value
E_TOOL_RESULT_INVALID = ErrorCode.E_TOOL_RESULT_INVALID.value
E_TOOL_RESULT_TOO_LARGE = ErrorCode.E_TOOL_RESULT_TOO_LARGE.value


class ImageError(ToolError):
    """Base class for image admission / resolution failures."""

    code = E_IMAGE_INVALID
    retryable = False
    enters_history = True


class ImageUnsupportedError(ImageError):
    """Feature disabled, attachment store unavailable, route/format unsupported."""

    code = E_IMAGE_UNSUPPORTED


class ImageInvalidError(ImageError):
    """Malformed image, extension mismatch, bad header, or failed verification."""

    code = E_IMAGE_INVALID


class ImageTooLargeError(ImageError):
    """Byte, pixel, side or per-result image-count limit exceeded."""

    code = E_IMAGE_TOO_LARGE


class ImageUnavailableError(ImageError):
    """Attachment missing, unreadable, or its store write failed."""

    code = E_IMAGE_UNAVAILABLE


class ToolResultInvalidError(ToolError):
    """A tool returned a malformed structured result or a dangling image ref."""

    code = E_TOOL_RESULT_INVALID


class ToolResultTooLargeError(ToolError):
    """A structured tool result exceeds the inline event limit."""

    code = E_TOOL_RESULT_TOO_LARGE


# Short aliases used by callers/tests that omit the ``Error`` suffix.
ImageAttachmentError = ImageError
ImageUnsupported = ImageUnsupportedError
ImageInvalid = ImageInvalidError
ImageTooLarge = ImageTooLargeError
ImageUnavailable = ImageUnavailableError
ToolResultInvalid = ToolResultInvalidError
ToolResultTooLarge = ToolResultTooLargeError


__all__ = [
    "E_IMAGE_INVALID",
    "E_IMAGE_TOO_LARGE",
    "E_IMAGE_UNAVAILABLE",
    "E_IMAGE_UNSUPPORTED",
    "E_TOOL_RESULT_INVALID",
    "E_TOOL_RESULT_TOO_LARGE",
    "ImageAttachmentError",
    "ImageError",
    "ImageInvalid",
    "ImageInvalidError",
    "ImageTooLarge",
    "ImageTooLargeError",
    "ImageUnavailable",
    "ImageUnavailableError",
    "ImageUnsupported",
    "ImageUnsupportedError",
    "ToolResultInvalid",
    "ToolResultInvalidError",
    "ToolResultTooLarge",
    "ToolResultTooLargeError",
]
