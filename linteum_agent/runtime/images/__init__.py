"""Phase-1 image attachments: admission, format checks and block helpers.

Pure helpers are imported eagerly; the attachment service and tool-error classes
are loaded lazily so importing the package from tools/state does not create an
import cycle through ``runtime.tools``.
"""

from __future__ import annotations

from .format import (
    ImageFormatError,
    ImageInfo,
    SUPPORTED_MIMES,
    parse_image,
    sniff_mime,
)
from .model import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_IMAGES_PER_TOOL_RESULT,
    DEFAULT_MAX_PIXELS,
    DEFAULT_MAX_SIDE,
    ImageAttachmentRef,
    describe_image_block,
    image_part_to_dict,
    is_image_block,
    make_image_block,
    sanitize_image_name,
    validate_image_block,
    validate_text_part,
)

_LAZY = {
    "E_IMAGE_INVALID": (".errors", "E_IMAGE_INVALID"),
    "E_IMAGE_TOO_LARGE": (".errors", "E_IMAGE_TOO_LARGE"),
    "E_IMAGE_UNAVAILABLE": (".errors", "E_IMAGE_UNAVAILABLE"),
    "E_IMAGE_UNSUPPORTED": (".errors", "E_IMAGE_UNSUPPORTED"),
    "E_TOOL_RESULT_INVALID": (".errors", "E_TOOL_RESULT_INVALID"),
    "E_TOOL_RESULT_TOO_LARGE": (".errors", "E_TOOL_RESULT_TOO_LARGE"),
    "ImageAttachmentError": (".errors", "ImageAttachmentError"),
    "ImageError": (".errors", "ImageError"),
    "ImageInvalid": (".errors", "ImageInvalid"),
    "ImageTooLarge": (".errors", "ImageTooLarge"),
    "ImageUnavailable": (".errors", "ImageUnavailable"),
    "ImageUnsupported": (".errors", "ImageUnsupported"),
    "ToolResultInvalid": (".errors", "ToolResultInvalid"),
    "ToolResultTooLarge": (".errors", "ToolResultTooLarge"),
    "ImageInvalidError": (".errors", "ImageInvalidError"),
    "ImageTooLargeError": (".errors", "ImageTooLargeError"),
    "ImageUnavailableError": (".errors", "ImageUnavailableError"),
    "ImageUnsupportedError": (".errors", "ImageUnsupportedError"),
    "ToolResultInvalidError": (".errors", "ToolResultInvalidError"),
    "ToolResultTooLargeError": (".errors", "ToolResultTooLargeError"),
    "ImageAttachmentService": (".service", "ImageAttachmentService"),
}


def __getattr__(name: str):
    target = _LAZY.get(name)
    if target is None:
        raise AttributeError(name)
    module_name, attribute = target
    from importlib import import_module

    module = import_module(module_name, __name__)
    value = getattr(module, attribute)
    globals()[name] = value
    return value


__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_IMAGES_PER_TOOL_RESULT",
    "DEFAULT_MAX_PIXELS",
    "DEFAULT_MAX_SIDE",
    "E_IMAGE_INVALID",
    "E_IMAGE_TOO_LARGE",
    "E_IMAGE_UNAVAILABLE",
    "E_IMAGE_UNSUPPORTED",
    "E_TOOL_RESULT_INVALID",
    "E_TOOL_RESULT_TOO_LARGE",
    "ImageAttachmentRef",
    "ImageAttachmentService",
    "ImageAttachmentError",
    "ImageError",
    "ImageInvalid",
    "ImageFormatError",
    "ImageInfo",
    "ImageInvalidError",
    "ImageTooLarge",
    "ImageTooLargeError",
    "ImageUnavailable",
    "ImageUnavailableError",
    "ImageUnsupported",
    "ImageUnsupportedError",
    "SUPPORTED_MIMES",
    "ToolResultInvalid",
    "ToolResultInvalidError",
    "ToolResultTooLarge",
    "ToolResultTooLargeError",
    "describe_image_block",
    "image_part_to_dict",
    "is_image_block",
    "make_image_block",
    "parse_image",
    "sanitize_image_name",
    "sniff_mime",
    "validate_image_block",
    "validate_text_part",
]
