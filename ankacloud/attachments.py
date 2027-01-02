"""Image attachments on chat messages: validation, storage metadata, decoding.

The control plane owns the upload path and replay: images are validated,
stored in SQLite (``attachments``) and served back to the Web UI, while the
event log carries only metadata. The image bytes themselves travel to the
agent as multimodal content blocks on the ankaloop prompt (``images``), where
ankaloop's model capability gate decides whether the model receives the image or a
placeholder — the control plane never describes or interprets the image.
"""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass
from typing import Any

#: Per-message limits; the Web UI applies the same numbers before sending.
MAX_ATTACHMENTS = 4
MAX_IMAGE_BYTES = 8 * 1024 * 1024
ALLOWED_IMAGE_MIMES = ("image/png", "image/jpeg", "image/webp", "image/gif")

_MIME_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}


class AttachmentError(ValueError):
    """A message's image list is invalid; the API returns it as a 400."""


@dataclass(frozen=True)
class DecodedImage:
    """One validated image from a request, ready to be stored."""

    name: str
    mime: str
    size: int
    data: bytes


def _sniff_image_mime(data: bytes) -> str | None:
    """The real MIME type by magic bytes, ignoring any declared type."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def sanitize_filename(name: Any, mime: str) -> str:
    """A safe display/path file name: basename only, no control characters."""
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r"[\x00-\x1f\x7f\"]", "", base).strip().strip(".")
    ext = _MIME_EXT.get(mime, "img")
    if not base:
        return f"image.{ext}"
    stem, dot, suffix = base.rpartition(".")
    if not dot:
        return f"{base[:100]}.{ext}"
    return f"{(stem or 'image')[:100]}.{suffix[:10]}"


def _b64decode(payload: str) -> bytes:
    cleaned = re.sub(r"\s+", "", payload)
    try:
        return base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AttachmentError(f"invalid base64 image data: {exc}") from None


def _decode_data_url(data: str) -> tuple[bytes, str | None]:
    header, sep, payload = data.partition(",")
    if not sep or not header.startswith("data:") or ";base64" not in header:
        raise AttachmentError("image data must be a base64 data URL")
    declared = header[len("data:"):].split(";", 1)[0].strip().lower() or None
    return _b64decode(payload), declared


def decode_images(raw: Any) -> list[DecodedImage]:
    """Validate a request's ``images`` list and decode the bytes.

    Each item is ``{"name"?: str, "data": "data:image/png;base64,..."}``. The
    declared MIME type is discarded in favor of the sniffed one, so a
    mislabelled payload cannot be served as HTML or forwarded as a non-image.
    """
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise AttachmentError("images must be a list")
    if len(raw) > MAX_ATTACHMENTS:
        raise AttachmentError(f"at most {MAX_ATTACHMENTS} images per message")
    images: list[DecodedImage] = []
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise AttachmentError(f"image {index} must be an object")
        data = item.get("data")
        if not isinstance(data, str) or not data.strip():
            raise AttachmentError(f"image {index} is missing data")
        payload, _declared = _decode_data_url(data.strip())
        if not payload:
            raise AttachmentError(f"image {index} is empty")
        if len(payload) > MAX_IMAGE_BYTES:
            raise AttachmentError(
                f"image {index} is {len(payload)} bytes; the limit is {MAX_IMAGE_BYTES}"
            )
        mime = _sniff_image_mime(payload)
        if mime is None:
            raise AttachmentError(
                f"image {index} is not a supported image ({', '.join(ALLOWED_IMAGE_MIMES)})"
            )
        images.append(DecodedImage(
            name=sanitize_filename(item.get("name"), mime),
            mime=mime,
            size=len(payload),
            data=payload,
        ))
    return images


def attachment_meta(attachment: dict) -> dict:
    """The public metadata stored in ``user.message`` events and API replies."""
    return {key: attachment[key] for key in ("id", "name", "mime", "size")}
