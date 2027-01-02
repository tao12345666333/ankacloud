"""Image attachments on chat messages: decoding, prompt notes, vision bridge.

ankaloop 0.21's prompt transport is text-only: ``PromptRequest.content`` is a
string, the HTTP/embedded clients send that string, and ``TurnService`` builds
``{"role": "user", "content": user_input}`` for the model. An image block
cannot reach the LLM yet. Until ankaloop carries multimodal content blocks, the
control plane does two things for every attached image:

1. persists the bytes in SQLite (``attachments``) so the Web UI can show them
   on replay, and writes the file into the thread's sandbox so the agent can
   process it with its own tools;
2. asks the thread's own OpenAI-compatible provider (when it is a vision
   model) for a detailed description and puts that description into the prompt
   text, so the model can actually answer questions about the image.

The second step is a bridge, not the final design: once ankaloop accepts
multimodal prompt content, attachments should travel as image blocks and this
module only keeps decoding and the file-path note.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from .providers import merge_model, resolve_provider

if TYPE_CHECKING:
    from .config import Config
    from .store import Store

logger = logging.getLogger(__name__)

#: Per-message limits; the Web UI applies the same numbers before sending.
MAX_ATTACHMENTS = 4
MAX_IMAGE_BYTES = 8 * 1024 * 1024
ALLOWED_IMAGE_MIMES = ("image/png", "image/jpeg", "image/webp", "image/gif")

_MIME_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}

#: Where a sandbox thread finds the attached files (never inside a repo
#: checkout, so an attachment cannot dirty the working tree).
SANDBOX_ATTACHMENT_DIR = "/home/user/.ankacloud/attachments"

DESCRIBE_TIMEOUT_SECONDS = 60.0
DESCRIBE_MAX_CHARS = 8000
DESCRIBE_PROMPT = (
    "Describe this image in detail for an assistant that receives your answer as text "
    "and cannot see the image itself. Transcribe all visible text verbatim first, then "
    "describe the layout, UI elements, objects, data and numbers. Be factual and concise."
)


class AttachmentError(ValueError):
    """A message's image list is invalid; the API returns it as a 400."""


class DescriptionError(RuntimeError):
    """The vision call failed; the prompt note degrades to no description."""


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


# -- provider resolution -----------------------------------------------------


def thread_llm_provider(store: Store, config: Config, thread: dict) -> dict:
    """The LLM provider + model a thread runs on (mirrors AgentRunner's rule).

    Project default -> global default -> env fallback, with a thread's explicit
    model row and effort override applied on top.
    """
    project = store.get_project(thread["project_id"]) if thread.get("project_id") else None
    provider = resolve_provider(store, project)
    selected = (thread.get("llm_model_id") or "").strip()
    if selected:
        found = store.get_provider_model(selected)
        if found is not None:
            provider = merge_model(*found)
        else:
            logger.warning("thread %s: selected model %s is gone; using the resolved default",
                           thread.get("id"), selected)
    if provider is None:
        provider = config.env_provider()
    effort = (thread.get("llm_effort") or "").strip()
    return {**provider, "reasoning_effort": effort} if effort else provider


def home_llm_provider(store: Store | None, config: Config) -> dict:
    """The LLM provider the home agent uses: global default, else env."""
    provider = resolve_provider(store, None) if store is not None else None
    return provider or config.env_provider()


def vision_provider_problem(provider: dict | None) -> str | None:
    """Why ``provider`` cannot describe images, or None when it can."""
    if not provider:
        return "no LLM provider is configured"
    api_type = (provider.get("api_type") or "openai").strip()
    if api_type != "openai":
        return f"provider api_type {api_type!r} does not speak the OpenAI chat API"
    if not provider.get("api_key"):
        return "the LLM provider has no API key"
    if not provider.get("model"):
        return "the LLM provider has no model"
    return None


def _chat_completions_url(provider: dict) -> str:
    base = (provider.get("base_url") or "https://api.openai.com/v1").rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    return f"{base}/chat/completions"


def _response_text(data: Any) -> str:
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return ""
    if isinstance(content, list):
        content = "".join(
            block.get("text", "") for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        )
    return content.strip() if isinstance(content, str) else ""


async def describe_image(provider: dict, image: dict, *,
                         transport: httpx.AsyncBaseTransport | None = None) -> str:
    """Ask the provider's vision model for a description of one image.

    ``image`` carries ``mime`` and ``data`` (bytes). Raises DescriptionError on
    any provider or HTTP failure; the caller degrades to a note without the
    description instead of failing the user's turn. The API key only appears
    in the Authorization header and never in logs or error text.
    """
    data_url = (
        f"data:{image['mime']};base64,"
        f"{base64.b64encode(image['data']).decode('ascii')}"
    )
    body = {
        "model": provider["model"],
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": DESCRIBE_PROMPT},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        }],
    }
    headers = {
        "Authorization": f"Bearer {provider['api_key']}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=DESCRIBE_TIMEOUT_SECONDS,
                                     transport=transport) as client:
            resp = await client.post(_chat_completions_url(provider), json=body, headers=headers)
    except httpx.HTTPError as exc:
        raise DescriptionError(f"vision request failed: {type(exc).__name__}") from None
    if resp.status_code != 200:
        detail = resp.text.strip().replace("\n", " ")[:200]
        raise DescriptionError(f"provider returned HTTP {resp.status_code}: {detail}")
    try:
        payload = resp.json()
    except ValueError:
        raise DescriptionError("provider returned a non-JSON response") from None
    text = _response_text(payload)
    if not text:
        raise DescriptionError("provider returned no description")
    return text[:DESCRIBE_MAX_CHARS]


async def build_image_note(images: list[dict], *, provider: dict | None,
                           paths: dict[str, str] | None = None) -> str:
    """Build the prompt block that carries attached images to the agent.

    ``images``: dicts with ``id``, ``name``, ``mime``, ``size`` and ``data``
    (bytes). ``paths`` maps attachment id to the file's path inside the
    sandbox (absent for the in-process home agent, which has no sandbox).
    """
    problem = vision_provider_problem(provider)
    descriptions: list[str | None] = [None] * len(images)
    errors: list[str | None] = [None] * len(images)
    if problem is None and provider is not None:
        results = await asyncio.gather(
            *(describe_image(provider, image) for image in images),
            return_exceptions=True,
        )
        for i, res in enumerate(results):
            if isinstance(res, DescriptionError):
                errors[i] = str(res)
            elif isinstance(res, BaseException):
                logger.warning("image description failed: %s", res)
                errors[i] = type(res).__name__
            else:
                descriptions[i] = res
    else:
        errors = [problem] * len(images)

    blocks: list[str] = []
    for i, image in enumerate(images):
        lines = [
            f"[attached image {i + 1}/{len(images)}: {image['name']} "
            f"({image['mime']}, {image['size']} bytes)]"
        ]
        path = (paths or {}).get(image.get("id"))
        if path:
            lines.append(f"path: {path}")
        if descriptions[i]:
            lines.append("description:")
            lines.append(descriptions[i])
        else:
            lines.append(f"description unavailable: {errors[i] or 'unknown error'}")
        lines.append("[/attached image]")
        blocks.append("\n".join(lines))
    return "\n".join(blocks)
