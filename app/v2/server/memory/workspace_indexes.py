"""Route changes for admitted workspaces. No resident index or per-tenant event loop."""

from __future__ import annotations

import asyncio
import json
import logging
from contextvars import Context
from pathlib import Path
from uuid import uuid4

from sagents.v2.memory.plugins.workspace_memory import WorkspaceMemoryConfig
from sagents.v2.memory.plugins.workspace_memory.documents import EXCLUDED_DIRS
from sagents.v2.memory.plugins.workspace_memory.store import Store
from sagents.v2.memory.plugins.workspace_memory.worker import RECONCILE_SECONDS, Worker, text_name, watch
from sagents.v2.runtime.execution.sandbox.contracts import FileScanEntry
from sagents.v2.runtime.execution.sandbox.plugins.local.support import files


class LocalSource:
    """Server-owned read-only view of an admitted root, never a Run handle."""

    def __init__(self, root, config):
        self.root, self.config = root, config

    async def scan(self, path="."):
        def collect():
            values = files.scan(self.root, Path(path), max_entries=self.config.max_entries,
                                excluded_dirs=EXCLUDED_DIRS, filenames=text_name)
            return [FileScanEntry(path=str(name), size=size, version=version)
                    for name, size, version in values]
        return await asyncio.to_thread(collect)

    async def entry(self, path):
        size, version = await asyncio.to_thread(files.metadata, self.root, Path(path))
        return FileScanEntry(path=path, size=size, version=version)

    async def read(self, path):
        return await asyncio.to_thread(files.read, self.root, Path(path), self.config.max_file_bytes)


class WorkspaceIndexes:
    def __init__(self, paths):
        self.paths = paths
        self.directory = paths.runtime_root / "workspace-memory"
        self.workers = {}
        self.by_root = {}
        self.capacity = asyncio.Semaphore(3)
        self.cube_client = None
        self.timer = None
        self.watcher = None
        self.restore = None

    async def _reconcile(self):
        while True:
            await asyncio.sleep(3600 if self.cube_client else RECONCILE_SECONDS)
            for worker in list(self.workers.values()):
                worker.changed()
                await asyncio.sleep(.05)

    def start(self, cube_client=None):
        self.cube_client = cube_client
        self.timer = asyncio.create_task(self._reconcile(), name="workspace-memory-reconcile")
        self.restore = asyncio.create_task(self._restore(), name="workspace-memory-recovery")

    async def _restore(self):
        for manifest in await asyncio.to_thread(lambda: list(self.directory.glob("*.json"))):
            try:
                data = json.loads(await asyncio.to_thread(manifest.read_text))
                root = self.paths.tenants_root / data["relative"]
                volume = data.get("volume")
                if bool(volume) != bool(self.cube_client):
                    continue
                if volume or (root.is_dir() and root.resolve() == root):
                    self.acquire(manifest.stem, root, WorkspaceMemoryConfig(**data["config"]),
                                 restore=True, volume=volume)
            except FileNotFoundError:
                continue
            except Exception:
                logging.getLogger(__name__).warning("Cannot restore document index", exc_info=True)

    def acquire(self, key, root, config, *, restore=False, volume=None):
        if key in self.workers:
            return self.workers[key]
        relative = root.relative_to(self.paths.tenants_root)
        parts = relative.parts
        if (".." in parts or not ((len(parts) == 3 and parts[2] == "workspace")
                or (len(parts) == 4 and parts[2] == ".sage-private-workspaces"))):
            raise PermissionError("invalid workspace index root")
        if not restore:
            self.directory.mkdir(parents=True, mode=0o700, exist_ok=True)
            tmp = self.directory / (uuid4().hex + ".tmp")
            tmp.write_text(json.dumps({"relative": str(relative), "config": config.model_dump(), "volume": volume}))
            tmp.replace(self.directory / (key + ".json"))
        if volume:
            from app.v2.server.storage.cube_workspaces import CubeIndexSource
            source = CubeIndexSource(root, config, volume, self.cube_client)
        else:
            source = LocalSource(root, config)
        worker = Worker(Store(self.directory / (key + ".sqlite3")), source, config, capacity=self.capacity)
        self.workers[key] = worker
        self.by_root.setdefault(root, set()).add(worker)
        if not volume and not self.watcher:
            self.watcher = asyncio.create_task(watch(self.paths.tenants_root, self._change, prefix_depth=3),
                                               name="workspace-memory-notifications", context=Context())
        return worker

    def _change(self, relative, change):
        parts = relative.parts
        depth = 4 if len(parts) >= 3 and parts[2] == ".sage-private-workspaces" else 3
        if len(parts) <= depth:
            return
        root = self.paths.tenants_root.joinpath(*parts[:depth])
        for worker in self.by_root.get(root, ()):
            worker.changed(Path(*parts[depth:]), change)

    def changed(self, user, agent, paths):
        for worker in self.by_root.get(self.paths.workspace_path(user, agent), ()):
            for path in paths:
                worker.changed(path)

    async def forget(self, user, agent):
        if self.restore:
            await self.restore
        parent = self.paths.workspace_path(user, agent).parent
        for key, worker in list(self.workers.items()):
            root = worker.source.root
            if parent not in root.parents:
                continue
            self.by_root[root].discard(worker)
            del self.workers[key]
            await worker.close()
            for suffix in (".json", ".sqlite3", ".sqlite3-wal", ".sqlite3-shm"):
                (self.directory / (key + suffix)).unlink(missing_ok=True)

    async def close(self):
        for task in (self.restore, self.watcher, self.timer):
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        await asyncio.gather(*(worker.close() for worker in self.workers.values()))
        self.workers.clear()
        self.by_root.clear()
        self.watcher = self.restore = self.timer = None
