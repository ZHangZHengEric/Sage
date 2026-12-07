"""Image snapshots referenced by the ledger and expanded only for inference."""

from __future__ import annotations

import base64
import os
import stat
from pathlib import Path
import hashlib
import re
from urllib.parse import parse_qs, urlparse

from sagents.v2.concurrency import bounded_to_thread
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.contracts.items import ImageBlock, TextBlock
from sagents.v2.model.contracts import ModelMessage
from sagents.v2.runtime.artifact.contracts import ArtifactStore

IMAGE_URI_PREFIX = "sage-image:"
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_INLINE_IMAGE_REQUEST_BYTES = 32_000_000
_IMAGE_OMITTED = TextBlock(text="[Image omitted from this model request because of the image byte limit.]")


def _inline_bytes(raw_size: int, mime_type: str) -> int:
    return len(mime_type) + len("data:;base64,") + 4 * ((raw_size + 2) // 3)


def _remaining_bytes(messages, limit: int) -> int:
    return limit - sum(
        len(block.uri)
        for message in messages
        for block in message.content
        if isinstance(block, ImageBlock) and block.uri.startswith("data:")
    )


def image_error(code: str, message: str) -> SageV2Error:
    return SageV2Error(
        RuntimeErrorInfo(
            code=code,
            category=ErrorCategory.VALIDATION,
            message=message,
            safe_to_resume=True,
        )
    )


async def snapshot_image(store: ArtifactStore, payload: bytes) -> str:
    if len(payload) > MAX_IMAGE_BYTES:
        raise image_error(
            "image.invalid_attachment", "Image attachment exceeds its size limit."
        )
    digest = hashlib.sha256(payload).hexdigest()

    async def stream():
        yield payload

    await store.put(
        artifact_id=digest,
        media_type="image/jpeg",
        content=stream(),
    )
    return IMAGE_URI_PREFIX + digest


async def hydrate_image_blocks(
    messages: tuple[ModelMessage, ...],
    store: ArtifactStore | None,
    *,
    max_inline_bytes: int = MAX_INLINE_IMAGE_REQUEST_BYTES,
) -> tuple[ModelMessage, ...]:
    hydrated = []
    cache: dict[str, str] = {}
    remaining = _remaining_bytes(messages, max_inline_bytes)
    for message in reversed(messages):
        blocks = []
        changed = False
        for block in reversed(message.content):
            if not isinstance(block, ImageBlock):
                blocks.append(block)
                continue
            if not block.uri.startswith(IMAGE_URI_PREFIX):
                # Inline legacy images and remote URLs never trigger host I/O.
                if urlparse(block.uri).scheme not in {"data", "http", "https"}:
                    raise image_error(
                        "image.local_path_unsupported",
                        "Local image paths must be attached through analyze_image.",
                    )
                blocks.append(block)
                continue
            digest = block.uri[len(IMAGE_URI_PREFIX) :]
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise image_error(
                    "image.invalid_reference", "Invalid image attachment reference."
                )
            if store is None:
                raise image_error(
                    "image.store_unavailable",
                    "Image attachment storage is unavailable.",
                )
            if remaining < _inline_bytes(1, "image/jpeg"):
                blocks.append(_IMAGE_OMITTED)
                changed = True
                continue
            if digest not in cache:
                reference, content = await store.get(digest)
                if (
                    reference.media_type != "image/jpeg"
                    or reference.size_bytes > MAX_IMAGE_BYTES
                ):
                    raise image_error(
                        "image.invalid_attachment",
                        "Invalid image attachment type or size.",
                    )
                if _inline_bytes(reference.size_bytes, "image/jpeg") > remaining:
                    close = getattr(content, "aclose", None)
                    if close is not None:
                        await close()
                    blocks.append(_IMAGE_OMITTED)
                    changed = True
                    continue
                payload: bytes | bytearray = b""
                async for chunk in content:
                    if len(payload) + len(chunk) > reference.size_bytes:
                        raise image_error(
                            "image.invalid_attachment",
                            "Image attachment exceeds its size limit.",
                        )
                    if not payload:
                        payload = chunk
                    else:
                        if isinstance(payload, bytes):
                            payload = bytearray(payload)
                        payload.extend(chunk)
                if (
                    len(payload) != reference.size_bytes
                    or hashlib.sha256(payload).hexdigest() != digest
                    or reference.digest != "sha256:" + digest
                ):
                    raise image_error(
                        "image.integrity_failed",
                        "Image attachment checksum does not match.",
                    )
                cache[digest] = "data:image/jpeg;base64," + base64.b64encode(
                    payload
                ).decode("ascii")
                del payload
            if len(cache[digest]) > remaining:
                blocks.append(_IMAGE_OMITTED)
                changed = True
                continue
            remaining -= len(cache[digest])
            blocks.append(
                block.model_copy(
                    update={"uri": cache[digest], "mime_type": "image/jpeg"}
                )
            )
            changed = True
        hydrated.append(
            message.model_copy(update={"content": tuple(reversed(blocks))})
            if changed
            else message
        )
    return tuple(reversed(hydrated))


# Compatibility for WishSeen messages admitted before inline image inputs.
# Signed URLs are identified, never downloaded or renewed.
WISHSEEN_FEEDBACK_ROOT = "server_v2.wishseen_feedback_root"
_WISHSEEN_IMAGES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_MAX_FEEDBACK_BYTES = 10 << 20


def wishseen_history_image_id(uri: str, tenant: str) -> str | None:
    if not re.fullmatch(r"[0-9]+", tenant) or not uri.startswith("https://"):
        return None
    try:
        parsed = urlparse(uri)
    except ValueError:
        return None
    if (parsed.netloc != "storage.withling.top"
            or not parse_qs(parsed.query).get("X-Amz-Signature")):
        return None
    match = re.fullmatch(r"/wishseen/media/" + tenant + r"/(m_[A-Za-z0-9_-]{1,38})", parsed.path)
    return match.group(1) if match else None


def read_wishseen_feedback(
    root: str, media_id: str, *, read_data: bool = True, max_inline_bytes: int | None = None,
):
    if not re.fullmatch(r"m_[A-Za-z0-9_-]{1,38}", media_id):
        return None
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = None
    try:
        # Open each component, including the project and uploads directories,
        # without following workspace-controlled symlinks.
        path = Path(root)
        if not path.is_absolute() or ".." in path.parts:
            return None
        parent = os.open(path.anchor, directory_flags)
        for part in path.parts[1:]:
            child = os.open(part, directory_flags, dir_fd=parent)
            os.close(parent)
            parent = child
        name = hashlib.sha256(media_id.encode()).hexdigest()[:24]
        for extension, mime in _WISHSEEN_IMAGES.items():
            try:
                fd = os.open(name + extension, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            except OSError:
                continue
            with os.fdopen(fd, "rb") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= _MAX_FEEDBACK_BYTES:
                    continue
                if not read_data:
                    return True
                if max_inline_bytes is not None and _inline_bytes(info.st_size, mime) > max_inline_bytes:
                    return _IMAGE_OMITTED
                data = source.read(info.st_size + 1)
                after = os.fstat(source.fileno())
                if (len(data) == info.st_size == after.st_size
                        and info.st_mtime_ns == after.st_mtime_ns
                        and info.st_ctime_ns == after.st_ctime_ns):
                    return mime, data
    except OSError:
        return None
    finally:
        if parent is not None:
            os.close(parent)
    return None


async def hydrate_wishseen_history(messages, metadata, *, max_inline_bytes=MAX_INLINE_IMAGE_REQUEST_BYTES):
    root = metadata.get(WISHSEEN_FEEDBACK_ROOT)
    tenant = metadata.get("server_v2.workspace_user_id")
    if not isinstance(root, str) or not isinstance(tenant, str):
        return messages

    def hydrate():
        cache = {}
        result = []
        remaining = _remaining_bytes(messages, max_inline_bytes)
        for message in reversed(messages):
            if message.role != "user":
                result.append(message)
                continue
            blocks = []
            for block in reversed(message.content):
                media_id = wishseen_history_image_id(block.uri, tenant) if isinstance(block, ImageBlock) else None
                if media_id is None:
                    blocks.append(block)
                    continue
                if media_id not in cache:
                    found = read_wishseen_feedback(root, media_id, max_inline_bytes=remaining)
                    if found is None:
                        cache[media_id] = TextBlock(text="[Earlier feedback image is unavailable.]")
                    elif isinstance(found, TextBlock):
                        cache[media_id] = found
                    else:
                        mime, data = found
                        uri = "data:" + mime + ";base64," + base64.b64encode(data).decode("ascii")
                        cache[media_id] = (mime, uri)
                        del data, found
                replacement = cache[media_id]
                if isinstance(replacement, TextBlock):
                    blocks.append(replacement)
                else:
                    mime, uri = replacement
                    if len(uri) > remaining:
                        blocks.append(_IMAGE_OMITTED)
                        continue
                    remaining -= len(uri)
                    blocks.append(block.model_copy(update={"mime_type": mime, "uri": uri}))
            content = tuple(reversed(blocks))
            result.append(message if content == message.content else message.model_copy(update={"content": content}))
        return tuple(reversed(result))

    return await bounded_to_thread("model-media", hydrate)
