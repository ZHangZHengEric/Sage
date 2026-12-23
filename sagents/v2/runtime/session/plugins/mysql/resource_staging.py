"""Offline scratch space for a single online, revision-fenced Session conversion."""

import asyncio
from collections.abc import MutableMapping
from contextlib import asynccontextmanager
import json
import zlib

from .._shared.aggregate import SessionJournalReplay, _json
from .resources import ResourceStore


class ScratchRows(MutableMapping):
    """Expose the aggregate index interface, retaining only offsets in RAM."""

    def __init__(self, file):
        self.file = file
        self.index = {}
        self.pending = None

    def __getitem__(self, key):
        if self.pending and key == self.pending[0]:
            return self.pending[1]
        offset, size = self.index[key]
        self.file.seek(offset)
        return json.loads(zlib.decompress(self.file.read(size)))

    def __setitem__(self, key, value):
        # Hundreds of patches can update one Run without touching its large
        # command. Spill it once when the next Run arrives.
        if self.pending and key != self.pending[0]:
            self._flush(*self.pending)
        self.pending = (key, value)
        self.index[key] = None

    def _flush(self, key, value):
        encoded = zlib.compress(_json(value).encode(), 1)
        offset = self.file.seek(0, 2)
        self.file.write(encoded)
        self.index[key] = offset, len(encoded)

    def __delitem__(self, key):
        if self.pending and key == self.pending[0]:
            self.pending = None
        del self.index[key]

    def __len__(self):
        return len(self.index)

    def __iter__(self):
        return iter(self.index)


def start_replay(base, file):
    replay = SessionJournalReplay(base)
    for collection in (
        "checkpoints",
        "command_results",
        "runs",
        "execution_resource_command_results",
    ):
        rows = ScratchRows(file)
        rows.update(replay.replay._index(collection))
        replay.replay.indexes[collection] = rows
    return replay


def finish_replay(replay, revision, last):
    # Every stored row has already passed the aggregate's typed row validation.
    # Do not rebuild a second Pydantic copy of all checkpoint bodies at finish.
    lazy = {
        k: v.values()
        for k, v in replay.replay.indexes.items()
        if isinstance(v, ScratchRows)
    }
    for k in lazy:
        del replay.replay.indexes[k]
    snapshot = replay.finish(revision, last)
    snapshot.update(lazy)
    return snapshot


async def read_source(store, cursor, sid, base, rev, last, file):
    replay = await asyncio.to_thread(start_replay, base, file)
    async for page in store._journal_pages(cursor, sid, replay, rev):
        await asyncio.to_thread(replay.apply_rows, page)
    return await asyncio.to_thread(finish_replay, replay, rev, last)


class Stage(ResourceStore):
    """Prepare and check the shadow on one socket before locking the live row."""

    def __init__(self, store, name):
        self.store = store
        self.name = name

    def _table(self, name):
        return self.name if name == "session_resources" else self.store._table(name)


@asynccontextmanager
async def staging(store, connection, cursor, name):
    await cursor.execute(
        f"CREATE TEMPORARY TABLE {name} LIKE {store._table('session_resources')}"
    )
    try:
        yield Stage(store, name)
    finally:
        if not connection.closed:
            try:
                await cursor.execute(f"DROP TEMPORARY TABLE IF EXISTS {name}")
            except BaseException:
                connection.close()
                raise
