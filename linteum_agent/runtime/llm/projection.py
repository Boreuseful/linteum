"""Request-local image projection by exact route capability (Phase 1)."""

from __future__ import annotations

from dataclasses import replace
from typing import Optional

from .canonical import (
    Capabilities,
    DocPart,
    ImagePart,
    LlmMessage,
    LlmRequest,
    TextPart,
)
from .errors import LLMError

IMAGE_OMITTED_TEMPLATE = (
    "[image omitted because this model accepts text only; attachment {ref}]"
)


class ImageProjectionError(LLMError):
    """The request contains an image the selected route cannot safely carry."""


def image_omitted_placeholder(ref: str) -> str:
    return IMAGE_OMITTED_TEMPLATE.format(ref=ref)


def has_image_parts(req: LlmRequest) -> bool:
    return any(
        isinstance(part, ImagePart)
        for message in req.messages
        for part in message.parts
    )


def collect_image_parts(req: LlmRequest) -> list[ImagePart]:
    """Return unique image parts in request order (first occurrence wins)."""
    seen: set[str] = set()
    parts: list[ImagePart] = []
    for message in req.messages:
        for part in message.parts:
            if not isinstance(part, ImagePart) or part.ref in seen:
                continue
            seen.add(part.ref)
            parts.append(part)
    return parts


def _placeholder_parts(message: LlmMessage) -> tuple:
    rebuilt: list = []
    for part in message.parts:
        if isinstance(part, TextPart):
            rebuilt.append(part)
        elif isinstance(part, ImagePart):
            placeholder = image_omitted_placeholder(part.ref)
            if rebuilt and isinstance(rebuilt[-1], TextPart):
                previous = rebuilt[-1].text
                if previous and not previous.endswith("\n"):
                    placeholder = "\n" + placeholder
            rebuilt.append(TextPart(placeholder))
        elif isinstance(part, DocPart):
            raise ImageProjectionError(
                "document content blocks are not supported in the image phase"
            )
        else:
            rebuilt.append(part)
    return tuple(rebuilt)


def project_images(req: LlmRequest, capability: Capabilities) -> LlmRequest:
    """Return a request-local copy projected for ``capability``.

    Never mutates ``req``.  Explicit text-only routes replace image blocks with
    a stable placeholder; visual routes keep them; undeclared capability and
    image blocks outside ``tool`` messages fail with ``ImageProjectionError``.
    """
    if not has_image_parts(req):
        return req
    for message in req.messages:
        if any(isinstance(part, ImagePart) for part in message.parts) \
                and message.role not in ("user", "tool"):
            raise ImageProjectionError(
                "image content is only supported in user or tool messages"
            )
    modalities: Optional[frozenset] = capability.input_modalities
    if modalities is None:
        raise ImageProjectionError(
            "model route does not declare image input capability"
        )
    if "image" not in modalities:
        return req.replace(messages=tuple(
            replace(message, parts=_placeholder_parts(message))
            if any(isinstance(part, ImagePart) for part in message.parts)
            else message
            for message in req.messages
        ))
    return req


__all__ = [
    "IMAGE_OMITTED_TEMPLATE",
    "ImageProjectionError",
    "collect_image_parts",
    "has_image_parts",
    "image_omitted_placeholder",
    "project_images",
]
