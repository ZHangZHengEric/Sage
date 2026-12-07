"""Image snapshots referenced by the ledger and expanded only for inference."""

from __future__ import annotations

import base64
from contextlib import contextmanager
import os
import stat
from pathlib import Path
from itertools import groupby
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
_FEEDBACK_UNAVAILABLE = TextBlock(text="[Earlier feedback image is unavailable.]")
_MAX_IMAGE_CACHE_ENTRIES = 128


def _inline_bytes(raw_size: int, mime_type: str) -> int:
    return len(mime_type) + len("data:;base64,") + 4 * ((raw_size + 2) // 3)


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


async def _read_image_attachment(store: ArtifactStore, digest: str, remaining: int) -> str | None:
    reference, content = await store.get(digest)
    try:
        if reference.media_type != "image/jpeg" or reference.size_bytes > MAX_IMAGE_BYTES:
            raise image_error("image.invalid_attachment", "Invalid image attachment type or size.")
        if _inline_bytes(reference.size_bytes, "image/jpeg") > remaining:
            return None
        payload: bytes | bytearray = b""
        async for chunk in content:
            if len(payload) + len(chunk) > reference.size_bytes:
                raise image_error("image.invalid_attachment", "Image attachment exceeds its size limit.")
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
            raise image_error("image.integrity_failed", "Image attachment checksum does not match.")
        return "data:image/jpeg;base64," + base64.b64encode(payload).decode("ascii")
    finally:
        close = getattr(content, "aclose", None)
        if close is not None:
            await close()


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


@contextmanager
def _open_feedback_root(root: str):
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = None
    try:
        path = Path(root)
        if not path.is_absolute() or ".." in path.parts:
            raise FileNotFoundError("Invalid feedback root")
        parent = os.open(path.anchor, directory_flags)
        for part in path.parts[1:]:
            child = os.open(part, directory_flags, dir_fd=parent)
            os.close(parent)
            parent = child
        yield parent
    finally:
        if parent is not None:
            os.close(parent)


def _read_feedback_file(parent, media_id, *, read_data, max_inline_bytes):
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
    return None


def read_wishseen_feedback(
    root: str, media_id: str, *, read_data: bool = True, max_inline_bytes: int | None = None,
    _root_fd: int | None = None,
):
    if not re.fullmatch(r"m_[A-Za-z0-9_-]{1,38}", media_id):
        return None
    try:
        if _root_fd is not None:
            return _read_feedback_file(_root_fd, media_id, read_data=read_data, max_inline_bytes=max_inline_bytes)
        with _open_feedback_root(root) as parent:
            return _read_feedback_file(parent, media_id, read_data=read_data, max_inline_bytes=max_inline_bytes)
    except OSError:
        return None


def _read_feedback_image(root: str, media_id: str, remaining: int, parent: int) -> TextBlock | tuple[str, str]:
    found = read_wishseen_feedback(root, media_id, max_inline_bytes=remaining, _root_fd=parent)
    if found is None:
        return _FEEDBACK_UNAVAILABLE
    if isinstance(found, TextBlock):
        return found
    mime, data = found
    return mime, f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


class _ImageBudget:
    def __init__(self, limit: int):
        self.remaining = limit
        self.admitted = False

    @property
    def available(self) -> int:
        # The provider can downsize the newest image if its own request
        # budget is tight. Allow that one image within the hard local cap.
        return self.remaining if self.admitted else max(self.remaining, MAX_INLINE_IMAGE_REQUEST_BYTES)

    def include(self, block: ImageBlock, uri: str, mime: str) -> ImageBlock | TextBlock:
        # An already-inline newest image uses no hydration allocation. Keep
        # it for the provider's existing resize/reference policy.
        if len(uri) > self.available and (self.admitted or uri != block.uri):
            return _IMAGE_OMITTED
        self.admitted = True
        self.remaining -= len(uri)
        if uri == block.uri:
            return block
        return block.model_copy(update={"uri": uri, "mime_type": mime})


async def hydrate_image_blocks(
    messages: tuple[ModelMessage, ...],
    store: ArtifactStore | None,
    *,
    max_inline_bytes: int = MAX_INLINE_IMAGE_REQUEST_BYTES,
    wishseen_metadata: dict | None = None,
    _feedback_only: bool = False,
) -> tuple[ModelMessage, ...]:
    """Spend one request budget newest-first across all inline image sources."""
    metadata = wishseen_metadata or {}
    root, tenant = metadata.get(WISHSEEN_FEEDBACK_ROOT), metadata.get("server_v2.workspace_user_id")
    feedback_enabled = isinstance(root, str) and isinstance(tenant, str)
    def image_candidates():
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            for position in range(len(message.content) - 1, -1, -1):
                block = message.content[position]
                if isinstance(block, ImageBlock):
                    media_id = (
                        wishseen_history_image_id(block.uri, tenant)
                        if feedback_enabled and message.role == "user" else None
                    )
                    yield index, position, block, media_id

    budget = _ImageBudget(max_inline_bytes)
    artifacts: dict[str, str | None] = {}
    feedback: dict[str, TextBlock | tuple[str, str]] = {}
    hydrated = None
    changed_index = None
    changed_content = None

    def flush_changes():
        if changed_index is not None:
            hydrated[changed_index] = messages[changed_index].model_copy(
                update={"content": tuple(changed_content)},
            )

    def replace(index, position, result):
        nonlocal hydrated, changed_index, changed_content
        if hydrated is None:
            hydrated = list(messages)
        if changed_index != index:
            flush_changes()
            changed_index = index
            changed_content = list(messages[index].content)
        changed_content[position] = result

    def hydrate_feedback(entries):
        try:
            with _open_feedback_root(root) as parent:
                for index, position, block, media_id in entries:
                    if budget.available <= 0:
                        result = _IMAGE_OMITTED
                    else:
                        cached = feedback.get(media_id)
                        if cached is None:
                            cached = _read_feedback_image(root, media_id, budget.available, parent)
                            if len(feedback) < _MAX_IMAGE_CACHE_ENTRIES:
                                feedback[media_id] = cached
                        if isinstance(cached, TextBlock):
                            result = cached
                        else:
                            mime, uri = cached
                            result = budget.include(block, uri, mime)
                    replace(index, position, result)
        except OSError:
            for index, position, _, _ in entries:
                replace(index, position, _FEEDBACK_UNAVAILABLE)

    for is_feedback, group in groupby(image_candidates(), key=lambda entry: entry[3] is not None):
        if is_feedback:
            if budget.available <= 0:
                for index, position, _, _ in group:
                    replace(index, position, _IMAGE_OMITTED)
                continue
            # Only the disk worker consumes this group. The caller cannot
            # advance the generator until the worker completes.
            await bounded_to_thread("model-media", lambda: hydrate_feedback(group))
            continue
        for index, position, block, _ in group:
            uri = block.uri
            if uri[:5].lower() == "data:":
                result = budget.include(block, uri, block.mime_type)
            elif _feedback_only:
                continue
            elif uri.startswith(IMAGE_URI_PREFIX):
                digest = uri[len(IMAGE_URI_PREFIX):]
                if not re.fullmatch(r"[0-9a-f]{64}", digest):
                    raise image_error("image.invalid_reference", "Invalid image attachment reference.")
                if store is None:
                    raise image_error("image.store_unavailable", "Image attachment storage is unavailable.")
                if budget.available < _inline_bytes(1, "image/jpeg"):
                    result = _IMAGE_OMITTED
                else:
                    if digest in artifacts:
                        attachment = artifacts[digest]
                    else:
                        attachment = await _read_image_attachment(store, digest, budget.available)
                        if len(artifacts) < _MAX_IMAGE_CACHE_ENTRIES:
                            artifacts[digest] = attachment
                    result = _IMAGE_OMITTED if attachment is None else budget.include(block, attachment, "image/jpeg")
            elif urlparse(uri).scheme not in {"http", "https"}:
                raise image_error(
                    "image.local_path_unsupported",
                    "Local image paths must be attached through analyze_image.",
                )
            else:
                continue
            if result is not block:
                replace(index, position, result)
    flush_changes()
    return messages if hydrated is None else tuple(hydrated)


async def hydrate_wishseen_history(messages, metadata, *, max_inline_bytes=MAX_INLINE_IMAGE_REQUEST_BYTES):
    if not isinstance(metadata.get(WISHSEEN_FEEDBACK_ROOT), str) or not isinstance(
        metadata.get("server_v2.workspace_user_id"), str
    ):
        return messages
    return await hydrate_image_blocks(
        messages, None, max_inline_bytes=max_inline_bytes, wishseen_metadata=metadata, _feedback_only=True,
    )
