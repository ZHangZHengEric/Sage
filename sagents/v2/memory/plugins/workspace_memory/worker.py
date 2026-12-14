"""Debounced change processing. Filesystem events are hints, never trusted versions."""

from __future__ import annotations

import asyncio
import logging
from contextlib import nullcontext
from contextvars import Context
from threading import Event, Thread
from pathlib import Path, PurePosixPath

from watchfiles import Change, watch as watch_files

from sagents.v2.concurrency import bounded_to_thread
from sagents.v2.contracts.errors import SageV2Error
from .documents import eligible, EXCLUDED_DIRS, TEXT_NAMES, TEXT_SUFFIXES
from .store import prepare

log = logging.getLogger(__name__)
RECONCILE_SECONDS = 300


def text_name(name):
    lower = name.lower()
    return lower in TEXT_NAMES or "." + lower.rsplit(".", 1)[-1] in TEXT_SUFFIXES


async def watch(root, changed, *, prefix_depth=0):
    # On Linux, installing recursive inotify watches walks directories. Keep
    # setup as well as event collection off the chat loop and its I/O pool.
    loop = asyncio.get_running_loop()
    stop = Event()
    stopped = asyncio.Event()

    def collect():
        try:
            for events in watch_files(root, debounce=100, step=30, stop_event=stop, watch_filter=None,
                                      force_polling=False, rust_timeout=500, ignore_permission_denied=True):
                for change, path in events:
                    relative = Path(path).relative_to(root)
                    if any(part.startswith(".") or part in EXCLUDED_DIRS for part in relative.parts[prefix_depth:]):
                        continue
                    loop.call_soon_threadsafe(changed, relative, change)
        except Exception:
            log.warning("Workspace notifications unavailable, using reconciliation", exc_info=True)
        finally:
            loop.call_soon_threadsafe(stopped.set)

    Thread(target=collect, name="workspace-memory-notifications", daemon=True).start()
    try:
        await stopped.wait()
    finally:
        stop.set()
        await stopped.wait()


class Worker:
    def __init__(self, store, source, config, *, capacity=None):
        self.store, self.source, self.config = store, source, config
        self.ready = asyncio.Event()
        self.wake = asyncio.Event()
        self.paths = set()
        self.full = True
        self.scans = self.reads = 0
        self._lock = asyncio.Lock()
        self.capacity = capacity
        self._closed = self._initialized = False
        self.task = None
        self.changed()

    def changed(self, path=None, change=None):
        if self._closed:
            return
        if path is None:
            self.full = True
        else:
            path = PurePosixPath(path)
            if path.is_absolute() or any(p.startswith(".") or p in EXCLUDED_DIRS for p in path.parts):
                return
            # A directory move may only produce an event for its parent.
            if change == Change.modified and not eligible(path):
                return
            self.paths.add(path)
        self.wake.set()
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run(), name="workspace-memory-index", context=Context())

    async def io(self, func, *args, **kwargs):
        return await bounded_to_thread("memory-io", lambda: func(*args, **kwargs), lock=self._lock)

    async def refresh(self):
        full, paths = self.full, self.paths
        self.full, self.paths = False, set()
        self.wake.clear()
        epoch, status = await self.io(self.store.snapshot)
        full = full or status == "over_quota"
        try:
            if full:
                self.scans += 1
                changes = {e.path: e for e in await self.source.scan() if eligible(PurePosixPath(e.path))}
            else:
                changes = {}
                for path in sorted(paths):
                    if str(path) in changes:
                        continue
                    try:
                        entry = await self.source.entry(str(path))
                    except IsADirectoryError:
                        # Directory arrivals need a subtree scan, never a walk
                        # through unrelated siblings.
                        self.scans += 1
                        changes.update({e.path: e for e in await self.source.scan(str(path))
                                        if eligible(PurePosixPath(e.path))})
                        entry = None
                    except (OSError, SageV2Error):
                        entry = None
                    if entry is None or eligible(path):
                        changes[str(path)] = entry
            if not await self.io(self.store.plan, epoch, changes, self.config, full=full):
                self.changed()
        except OverflowError:
            await self.io(self.store.overflow, epoch)
            self.ready.set()
            return False
        return True

    async def drain(self):
        while not self.wake.is_set():
            jobs = await self.io(self.store.pending)
            if not jobs:
                self.ready.set()
                return
            batch = []
            buffered = 0
            for job, path, version, size in jobs:
                if buffered and buffered + size > 512 * 1024:
                    break
                buffered += size
                try:
                    self.reads += 1
                    raw = await self.source.read(path)
                    current = await self.source.entry(path)
                    if len(raw) != size or current.version != version:
                        self.changed(path)
                        continue
                except (OSError, SageV2Error, ValueError):
                    # Quarantine an unreadable version, allowing the rest of
                    # the queue to progress. A fresh event/reconciliation retries it.
                    batch.append((job, path, None))
                    continue
                batch.append((job, path, raw))
            if batch:
                await self.io(self._publish, batch)

    def _publish(self, batch):
        self.store.publish([(job, prepare(path, raw) if raw is not None else None) for job, path, raw in batch])

    async def run(self):
        # Server workers have a shared scheduler. No sleeping task, open
        # database or Run object survives a burst of changes.
        while True:
            try:
                if not self.full:
                    await asyncio.sleep(0.075)
                async with self.capacity or nullcontext():
                    if not self._initialized:
                        await self.io(self.store.initialize)
                        self._initialized = True
                    session = getattr(self.source, "session", nullcontext)
                    async with session():
                        if await self.refresh():
                            await self.drain()
            except Exception:
                log.warning("Workspace index refresh failed", exc_info=True)
                self.full = True
                if self.capacity is not None:
                    self.task = None
                    return
                await asyncio.sleep(2)
                continue
            if self.wake.is_set():
                continue
            if self.capacity is not None:
                self.task = None
                return
            try:
                async with asyncio.timeout(RECONCILE_SECONDS):
                    await self.wake.wait()
            except TimeoutError:
                self.full = True

    async def close(self):
        self._closed = True
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        async with self._lock:
            pass  # A cancelled thread may still be committing its transaction.
