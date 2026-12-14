"""Run-owned workspace video references. Only the sandbox opens the source."""

from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass

from sagents.v2.runtime.artifact.workspace_images import active_media_workspace
from sagents.v2.runtime.execution.sandbox.contracts import OperationIntent

PREFIX = "sage-workspace-video:"
_TYPE = "application/vnd.sage.workspace-video+json"
_MAX_DESCRIPTOR = 16384


class WorkspaceVideoChanged(ValueError):
    """A previous binding no longer matches the open file."""


def _identity(stream):
    st = os.fstat(stream.fileno())
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


@dataclass(frozen=True)
class WorkspaceVideo:
    run_id: str
    tool_call_id: str
    path: str
    mime: str
    identity: tuple[int, ...]

    @contextmanager
    def open(self, runtime=None):
        if runtime is None:
            runtime = active_media_workspace()
        if runtime is None or runtime.sandbox.ref.owner_run_id != self.run_id:
            raise ValueError("Workspace video belongs to another Run.")
        sandbox = runtime.sandbox
        intent = OperationIntent(
            operation="read",
            run_id=self.run_id,
            tool_call_id=self.tool_call_id,
            sandbox_id=sandbox.ref.sandbox_id,
            path=self.path,
        )
        grant = runtime.grant_issuer.issue(
            ref=sandbox.ref,
            intent=intent,
            allowed_operations=frozenset({"read"}),
        )
        with sandbox.filesystem.open_media(
            self.path, intent=intent, grant=grant
        ) as stream:
            before = _identity(stream)
            if self.identity and self.identity != before:
                raise WorkspaceVideoChanged("Workspace video changed.")
            yield stream
            if _identity(stream) != before:
                raise WorkspaceVideoChanged("Workspace video changed during decoding.")


async def bind_workspace_video(runtime, invocation, path, mime):
    """Persist only a small, immutable descriptor in the owning artifact store."""
    call = invocation.call
    ref = WorkspaceVideo(
        call.owner_run_id, call.tool_call_id, runtime.virtual_path(path), mime, ()
    )
    with ref.open(runtime) as stream:
        identity = _identity(stream)
    payload = json.dumps(
        [ref.run_id, ref.tool_call_id, ref.path, mime, identity], separators=(",", ":")
    ).encode()
    if len(payload) > _MAX_DESCRIPTOR:
        raise ValueError("Workspace video descriptor too large.")
    key = "video-ref-" + hashlib.sha256(payload).hexdigest()

    async def content():
        yield payload

    await runtime.artifact_store.put(
        artifact_id=key, media_type=_TYPE, content=content()
    )
    return PREFIX + key, identity[2]


async def resolve_workspace_video(uri: str, run_id: str) -> WorkspaceVideo:
    runtime = active_media_workspace()
    key = uri.removeprefix(PREFIX)
    if (
        runtime is None
        or runtime.sandbox.ref.owner_run_id != run_id
        or not re.fullmatch(r"video-ref-[0-9a-f]{64}", key)
    ):
        raise ValueError("Invalid workspace video reference.")
    info, stream = await runtime.artifact_store.get(key)
    data = bytearray()
    try:
        if info.media_type != _TYPE or not 0 < info.size_bytes <= _MAX_DESCRIPTOR:
            raise ValueError("Invalid video descriptor.")
        async for chunk in stream:
            if len(data) + len(chunk) > info.size_bytes:
                raise ValueError("Invalid video descriptor size.")
            data.extend(chunk)
    finally:
        if hasattr(stream, "aclose"):
            await stream.aclose()
    if (
        len(data) != info.size_bytes
        or key != "video-ref-" + hashlib.sha256(data).hexdigest()
    ):
        raise ValueError("Invalid video descriptor digest.")
    owner, tool_id, path, mime, identity = json.loads(data)
    if owner != run_id or len(identity) != 5 or not mime.startswith("video/"):
        raise ValueError("Invalid workspace video binding.")
    return WorkspaceVideo(owner, tool_id, path, mime, tuple(identity))
