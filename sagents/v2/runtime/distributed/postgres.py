"""PostgreSQL notification wakeups and transaction-local worker fencing."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar

from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error


# Topic identifiers are supplied exclusively by validated, internal table prefixes.
class PostgresWakeups:
    def __init__(self, dsn, channel):
        self.dsn, self.channel = dsn, channel
        self._subscribers = defaultdict(set)
        self._task = None

    @contextmanager
    def subscribe(self, key):
        if self._task is None:
            self._task = asyncio.create_task(self._listen())
        wake = asyncio.Event()
        self._subscribers[key].add(wake)
        try:
            yield wake
        finally:
            observers = self._subscribers[key]
            observers.remove(wake)
            if not observers:
                del self._subscribers[key]

    async def notify(self, connection, key=""):
        await connection.execute("SELECT pg_notify(%s, %s)", (self.channel, key))

    async def _listen(self):
        from psycopg import AsyncConnection, Error, sql

        while True:
            try:
                async with await AsyncConnection.connect(self.dsn, autocommit=True) as connection:
                    await connection.execute(sql.SQL("LISTEN {}").format(sql.Identifier(self.channel)))
                    # A read after registration bridges the connection startup/reconnect window.
                    self._signal()
                    async for notice in connection.notifies():
                        self._signal(notice.payload)
            except (Error, OSError):
                await asyncio.sleep(0.5)

    def _signal(self, key=""):
        groups = (self._subscribers.get(key, ()),) if key else self._subscribers.values()
        for observers in groups:
            for wake in observers:
                wake.set()

    async def close(self):
        self._signal()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)


async def wait_for_postgres_wakeup(event, seconds):
    try:
        await asyncio.wait_for(event.wait(), seconds)
    except TimeoutError:
        pass


active_postgres_fence: ContextVar = ContextVar("active_postgres_worker_fence", default=None)


def postgres_lease_lost():
    return SageV2Error(RuntimeErrorInfo(
        code="scheduler.fence_rejected", category=ErrorCategory.CONFLICT,
        message="PostgreSQL worker lease expired or was replaced", safe_to_resume=True,
    ))


async def lock_worker_lease(connection, table, queue_id, lease, *, lock=True):
    clause = "FOR UPDATE" if lock else ""
    cursor = await connection.execute(
        f"""SELECT 1 FROM {table}
        WHERE queue_id=%s AND idempotency_key=%s AND lease_id=%s AND fence=%s
          AND terminal_at IS NULL AND expires_at > clock_timestamp() {clause}""",
        (queue_id, lease.work.idempotency_key, lease.lease_id, lease.fencing_token),
    )
    if await cursor.fetchone() is None:
        raise postgres_lease_lost()
