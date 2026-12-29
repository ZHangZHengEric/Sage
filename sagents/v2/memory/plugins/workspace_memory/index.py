"""Run-scoped, signed access to a workspace-scoped document index."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import sqlite3
import tempfile

from sagents.v2.concurrency import bounded_to_thread
from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.runtime.execution.sandbox import FileOperation
from sagents.v2.tool import ToolCall, ToolInvocation
from sagents.v2.tool.official.runtime import sandbox_denials_not_applied

from .documents import EXCLUDED_DIRS
from .store import Store
from .worker import Worker, text_name, watch


async def scan_workspace(runtime, path, invocation, *, max_entries, excluded_dirs):
    path = runtime.virtual_path(path)
    intent = runtime._intent(invocation, FileOperation.LIST.value, path=path)
    fs = runtime.sandbox.filesystem
    options = {"filenames": text_name} if hasattr(fs, "watch_root") else {}
    with sandbox_denials_not_applied():
        return await fs.scan_paths(
            path, intent=intent, grant=runtime._grant(intent),
            max_entries=max_entries, excluded_dirs=excluded_dirs, **options,
        )


class SandboxSource:
    def __init__(self, runtime, config, root):
        self.runtime, self.config, self.root = runtime, config, root
        ref = runtime.sandbox.ref
        self.invocation = ToolInvocation(
            ToolCall(tool_name="search_memory", tool_call_id="workspace_index", arguments={},
                     operation_id="workspace_index", idempotency_key="workspace_index",
                     owner_run_id=ref.owner_run_id),
            RequestContext(actor=ActorRef(principal_id="workspace_index", principal_type=PrincipalType.SERVICE,
                                          tenant_id=ref.tenant_id)),
        )

    async def scan(self, path="."):
        entries = await scan_workspace(self.runtime, str(PurePosixPath(self.root) / path), self.invocation,
                                       max_entries=self.config.max_entries, excluded_dirs=EXCLUDED_DIRS)
        return [e.model_copy(update={"path": str(PurePosixPath(e.path).relative_to(self.root))}) for e in entries]

    async def entry(self, path):
        wire = self.runtime.virtual_path(str(PurePosixPath(self.root) / path))
        intent = self.runtime._intent(self.invocation, FileOperation.READ.value, path=wire)
        return await self.runtime.sandbox.filesystem.index_entry(
            wire, intent=intent, grant=self.runtime._grant(intent))

    async def read(self, path):
        # Indexing uses the plugin's sandbox authorization, independent of file tools.
        wire = self.runtime.virtual_path(str(PurePosixPath(self.root) / path))
        intent = self.runtime._intent(self.invocation, FileOperation.READ.value, path=wire)
        with sandbox_denials_not_applied():
            return await self.runtime.sandbox.filesystem.read_bytes(
                wire, intent=intent, grant=self.runtime._grant(intent))


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


class WorkspaceIndex:
    def __init__(self, runtime, config):
        self.runtime = runtime
        self._closed = False
        self._watcher = self._temporary = self.worker = None
        sandbox = runtime.sandbox
        fs = sandbox.filesystem
        self.manager = getattr(sandbox, "workspace_indexes", None)
        limit = getattr(fs, "index_file_limit", None)
        if limit and limit < config.max_file_bytes:
            config = config.model_copy(update={"max_file_bytes": limit})
        try:
            self.root = runtime.virtual_path(None)
            source = SandboxSource(runtime, config, self.root)
            self._authorize_root(source.invocation)
        except (SageV2Error, OSError):
            return  # The current invocation is independently checked on every search.

        identity = sandbox.workspace_identity
        key = digest(sandbox.ref.tenant_id, identity, config.model_dump())
        try:
            self._connect(identity, key, fs, source, config)
        except OSError:
            logging.getLogger(__name__).warning("Document index storage unavailable", exc_info=True)

    def _connect(self, identity, key, fs, source, config):
        sandbox = self.runtime.sandbox
        if self.manager is not None:
            if identity.startswith("cube:"):
                self.worker = self.manager.acquire(key, sandbox.index_root, config, volume=identity[5:])
            else:
                self.worker = self.manager.acquire(key, fs.watch_root, config)
        else:
            if identity.startswith("memory:"):
                self._temporary = tempfile.TemporaryDirectory()
                directory = Path(self._temporary.name)
            else:
                uid = os.getuid() if hasattr(os, "getuid") else None
                directory = Path(os.environ.get("SAGE_WORKSPACE_INDEX_ROOT") or
                                 Path(tempfile.gettempdir()) / f"sage-workspace-index-{uid}").absolute()
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                if directory.is_symlink() or (uid is not None and (
                    directory.stat().st_uid != uid or directory.stat().st_mode & 0o077
                )):
                    raise PermissionError("workspace index requires a private host directory")
            self.worker = Worker(Store(directory / (key + ".sqlite3")), source, config)
            if hasattr(fs, "watch_root"):
                self._watcher = asyncio.create_task(watch(fs.watch_root, self.worker.changed))
        fs.on_workspace_change = self._changed

    def _changed(self, path=None):
        if path and not PurePosixPath(path).is_relative_to(self.root):
            return
        self.worker.changed(PurePosixPath(path).relative_to(self.root) if path else None)

    def _authorize(self, invocation, path, operation, **kwargs):
        intent = self.runtime._intent(invocation, operation.value, path=path)
        with sandbox_denials_not_applied():
            return self.runtime.sandbox.filesystem.authorize_index(
                path, operation, intent=intent, grant=self.runtime._grant(intent), **kwargs)

    def _authorize_root(self, invocation):
        ref = self.runtime.sandbox.ref
        with sandbox_denials_not_applied():
            if (invocation.call.owner_run_id != ref.owner_run_id
                    or invocation.request_context.actor.tenant_id != ref.tenant_id):
                raise PermissionError("workspace index belongs to another tenant or Run")
        root = self.runtime.virtual_path(None)
        for op in (FileOperation.READ, FileOperation.LIST):
            if not self._authorize(invocation, root, op):
                raise PermissionError("workspace memory access denied")

    async def search(self, query, limit, invocation):
        if self._closed:
            raise RuntimeError("workspace memory index is closed")
        self._authorize_root(invocation)
        if not self.worker:
            return [], {"status": "unavailable", "indexed_files": 0, "skipped_files": 0}
        try:
            rows, scan = await bounded_to_thread("memory-io", lambda: self.worker.store.search(query, limit))
        except sqlite3.Error:
            logging.getLogger(__name__).warning("Document index unavailable", exc_info=True)
            return [], {"status": "unavailable", "indexed_files": 0, "skipped_files": 0}
        hits = []
        for hit, version, size in rows:
            try:
                path = self.runtime.virtual_path(str(PurePosixPath(self.root) / hit["path"]))
                if self._authorize(invocation, path, FileOperation.READ, version=version, size=size):
                    hits.append({**hit, "path": path})
            except (OSError, SageV2Error):
                continue
        return hits, scan

    async def close(self):
        if self._closed:
            return
        self._closed = True
        fs = self.runtime.sandbox.filesystem
        if getattr(fs, "on_workspace_change", None) == self._changed:
            fs.on_workspace_change = None
        if self._watcher:
            self._watcher.cancel()
            await asyncio.gather(self._watcher, return_exceptions=True)
        if self.worker and self.manager is None:
            await self.worker.close()
        if self._temporary:
            self._temporary.cleanup()
