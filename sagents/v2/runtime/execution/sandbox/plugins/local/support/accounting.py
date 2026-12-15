"""Serialize file mutations and track shell activity per local workspace."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from pathlib import Path
from weakref import WeakValueDictionary


class WorkspaceAccounting:
    def __init__(self):
        self.lock = asyncio.Lock()
        self._shell_generation = 0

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
