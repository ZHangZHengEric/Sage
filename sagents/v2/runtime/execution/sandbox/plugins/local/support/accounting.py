"""Reserve concurrent file mutations and track shell activity per local workspace."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from time import monotonic
from unicodedata import normalize
from weakref import WeakValueDictionary


class WorkspaceAccounting:
    def __init__(self):
        self.lock = asyncio.Lock()
        self._monitor_scan: asyncio.Future[int] | None = None
        self._shell_generation = 0
        self._pending: dict[str, tuple[int, asyncio.Event]] = {}
        self._headroom = 0

    async def monitor_usage(self, measure: Callable[[], Awaitable[int]]) -> int:
        """Join only a live background scan of this physical workspace.

        A monitor may disappear when its process exits. Keep the scan alive for
        other monitors. Admission, writes and final checks always measure afresh.
        """
        task = self._monitor_scan
        if task is None or task.done():
            task = asyncio.ensure_future(measure())
            self._monitor_scan = task
            task.add_done_callback(self._finish_monitor_scan)
        return await asyncio.shield(task)

    def _finish_monitor_scan(self, task: asyncio.Future[int]) -> None:
        if self._monitor_scan is task:
            self._monitor_scan = None
        if not task.cancelled():
            task.exception()  # The last observer may have left before a failure.

    @staticmethod
    def path_key(relative):
        # Conservatively serialize spelling aliases on case-insensitive volumes.
        return normalize("NFC", str(relative)).casefold()

    async def wait_for_writer(self, key):
        while pending := self._pending.get(key):
            await pending[1].wait()

    async def drain(self):
        # Only called with the admission lock. Finishing a worker never
        # requires that lock, even during cancellation.
        for _, done in tuple(self._pending.values()):
            await done.wait()

    @asynccontextmanager
    async def reserve(self, key, size, limit, measure, *, file_limit):
        """Serialize quota decisions, but overlap independent file I/O."""
        async with self.lock:
            acquired = monotonic()
            await self.wait_for_writer(key)
            # Near quota, leave room for a full file of untracked host
            # edits. Wait for preceding writes before taking a fresh scan.
            if self._pending and (
                min(limit, self._headroom) < size + file_limit or len(self._pending) >= 4
            ):
                await self.drain()
            # A scan may see none, part or all of an in-flight write.
            # Charge the full reservation, including if it finishes mid-scan.
            reserved = sum(amount for amount, _ in self._pending.values())
            used = await self.usage(measure)
            if reserved and used + reserved + size > limit:
                await self.drain()
                used = await self.usage(measure)
                reserved = 0
            if used + reserved + size > limit:
                raise ValueError("workspace exceeds max_total_bytes")
            self._headroom = limit - used - reserved - size
            done = asyncio.Event()
            self._pending[key] = (size, done)
        try:
            yield acquired
        finally:
            del self._pending[key]
            done.set()

    @contextmanager
    def process(self):
        self._shell_generation += 1
        try:
            yield
        finally:
            self._shell_generation += 1

    async def usage(self, measure: Callable[[], Awaitable[int]]) -> int:
        """Measure under the lock for each write, including queued writes.

        Host edits can change a nested file's size without changing directory
        timestamps or notifying the provider. Never reuse another write's scan.
        """
        generation = self._shell_generation
        used = await measure()
        if self._shell_generation != generation:
            # A local process started or finished during the scan. Recheck
            # once without blocking indefinitely on continuous shell activity.
            return await measure()
        return used


# Separate providers may own different Run leases on the same physical root.
# Only accounting is shared. Policies, grants and limits remain lease-specific.
_workspaces: WeakValueDictionary = WeakValueDictionary()


def workspace_accounting(root: Path) -> WorkspaceAccounting:
    info = root.stat()
    key = (asyncio.get_running_loop(), info.st_dev, info.st_ino)
    return _workspaces.setdefault(key, WorkspaceAccounting())
