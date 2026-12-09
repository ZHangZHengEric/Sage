"""PostgreSQL queue with durable admission, expiring leases and shared quotas."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4
from weakref import WeakValueDictionary

from sagents.v2.contracts.errors import ErrorCategory
from sagents.v2.runtime.distributed.postgres import (
    PostgresWakeups, active_postgres_fence, lock_worker_lease, postgres_lease_lost,
    wait_for_postgres_wakeup,
)
from sagents.v2.runtime.execution.scheduler.contracts import SchedulerCapabilities, WorkItem, WorkerLease
from sagents.v2.runtime.session.plugins.postgres.state import _PREFIX, parse_postgres_dsn
from ._shared.queue import SchedulerQueue


class PostgresScheduler:
    plugin_id = "sage.scheduler.postgres"
    name = "PostgreSQL scheduler"
    description = "Durable work queue with atomic claims and worker leases."
    default_lease_seconds = 30

    def __init__(self, *, dsn, table_prefix="sagent", queue_id="default", max_pending_items=1024,
                 max_retained_terminal_items=4096, max_concurrent_runs=8,
                 max_concurrent_runs_per_tenant=2, max_connections=8, poll_seconds=0.25):
        if (not _PREFIX.fullmatch(table_prefix) or not queue_id or max_retained_terminal_items < 0
                or min(max_pending_items, max_concurrent_runs, max_concurrent_runs_per_tenant, max_connections, poll_seconds) <= 0):
            raise ValueError("invalid PostgreSQL scheduler configuration")
        self.dsn, self.table_prefix = parse_postgres_dsn(dsn), table_prefix
        self.postgres_fence_identity = (self.dsn, self.table_prefix, queue_id)
        self.queue_id = queue_id
        self._table = f'"{table_prefix}_scheduler_work"'
        self._quota_lock = f"{table_prefix}:scheduler"
        self._wakeups = PostgresWakeups(self.dsn, f"{table_prefix}_scheduler_ready")
        self._pool = None
        self._open_lock = asyncio.Lock()
        self._fence_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._closed = False
        self._max_pending = max_pending_items
        self._max_retained = max_retained_terminal_items
        self._max_active = max_concurrent_runs
        self._max_tenant = max_concurrent_runs_per_tenant
        self._poll = poll_seconds
        self._max_connections = max_connections

    async def capabilities(self):
        return SchedulerCapabilities(durable_across_process_restart=True, supports_priority=True,
            supports_delayed_work=True, supports_leases=True, supports_fencing=True,
            supports_distributed_claims=True, supports_atomic_tenant_quota=True,
            supports_atomic_fenced_mutations=True, max_pending_items=self._max_pending,
            max_retained_terminal_items=self._max_retained)

    async def _ready_pool(self):
        if self._closed:
            raise SchedulerQueue._error("scheduler.closed", ErrorCategory.CANCELLED, "Scheduler is closed")
        if self._pool is None:
            from psycopg_pool import AsyncConnectionPool

            async with self._open_lock:
                if self._closed:
                    raise SchedulerQueue._error("scheduler.closed", ErrorCategory.CANCELLED, "Scheduler is closed")
                if self._pool is None:
                    pool = AsyncConnectionPool(self.dsn, min_size=0, max_size=self._max_connections, open=False)
                    try:
                        await pool.open()
                        async with pool.connection() as connection:
                            await connection.execute(f"SELECT 1 FROM {self._table} LIMIT 0")
                    except BaseException:
                        await pool.close()
                        raise
                    self._pool = pool
        return self._pool

    @asynccontextmanager
    async def _connection(self):
        from psycopg import OperationalError
        from psycopg_pool import PoolTimeout, TooManyRequests

        try:
            pool = await self._ready_pool()
            async with pool.connection() as connection:
                yield connection
        except (OperationalError, PoolTimeout, TooManyRequests) as exc:
            raise SchedulerQueue._error(
                "scheduler.postgres_unavailable", ErrorCategory.RESOURCE_LOST,
                "PostgreSQL scheduler connection is temporarily unavailable", retryable=True,
            ) from exc

    async def start(self, context, dependencies):
        async with self._connection():
            pass
        return {"execution.scheduler": self}

    async def _lock_quota(self, connection):
        await connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (self._quota_lock,))

    async def submit(self, work):
        return await self._submit(work, restore=False)

    async def restore_queued(self, work):
        return await self._submit(work, restore=True)

    async def _submit(self, work, *, restore):
        async with self._connection() as connection:
            await self._lock_quota(connection)
            rows = await connection.execute(f"""SELECT idempotency_key, terminal_at, cancelled FROM {self._table}
                WHERE queue_id=%s AND (idempotency_key=%s
                    OR (work_id=%s AND (terminal_at IS NULL OR cancelled)))""",
                (self.queue_id, work.idempotency_key, work.work_id))
            for key, terminal, cancelled in await rows.fetchall():
                if restore and cancelled:
                    return False
                if key == work.idempotency_key and (terminal is None or not restore):
                    return False
                if terminal is None:
                    if restore:
                        return False
                    raise SchedulerQueue._error("scheduler.work_id_conflict", ErrorCategory.CONFLICT,
                                                 "work_id already exists with another idempotency key")
            pending = await connection.execute(f"""SELECT count(*) FROM {self._table}
                WHERE terminal_at IS NULL AND (expires_at IS NULL OR expires_at <= statement_timestamp())""")
            if (await pending.fetchone())[0] >= self._max_pending:
                raise SchedulerQueue._error("scheduler.queue_full", ErrorCategory.RATE_LIMITED,
                                             "scheduler pending queue is full", retryable=True)
            await connection.execute(f"""INSERT INTO {self._table}
                (queue_id, idempotency_key, work_id, run_id, tenant_id, dispatch_priority, available_at, attempt, payload)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
                ON CONFLICT (queue_id,idempotency_key) DO UPDATE SET
                    work_id=EXCLUDED.work_id, run_id=EXCLUDED.run_id, tenant_id=EXCLUDED.tenant_id,
                    dispatch_priority=EXCLUDED.dispatch_priority, available_at=EXCLUDED.available_at,
                    attempt=EXCLUDED.attempt,
                    payload=EXCLUDED.payload, terminal_at=NULL, cancelled=FALSE""",
                (self.queue_id, work.idempotency_key, work.work_id, work.run_id, work.tenant_id, work.priority,
                 work.available_at, work.attempt, work.model_dump_json()))
            await self._wakeups.notify(connection, self.queue_id)
            return True

    @staticmethod
    def _lease(row):
        payload, available_at, attempt, lease_id, worker_id, fence, acquired_at, expires_at = row
        work = WorkItem.model_validate({**payload, "available_at": available_at, "attempt": attempt})
        return WorkerLease(work=work, lease_id=lease_id, worker_id=worker_id, fencing_token=fence,
                           acquired_at=acquired_at, expires_at=expires_at)

    async def _claim(self, worker_id, duration, max_tenant):
        async with self._connection() as connection:
            await self._lock_quota(connection)
            rows = await connection.execute(f"""WITH active AS MATERIALIZED (
                SELECT queue_id, tenant_id, run_id FROM {self._table}
                WHERE terminal_at IS NULL AND expires_at > statement_timestamp()
            ), candidate AS (
                SELECT work.idempotency_key FROM {self._table} work
                WHERE work.queue_id=%s AND terminal_at IS NULL
                  AND available_at <= statement_timestamp()
                  AND (expires_at IS NULL OR expires_at <= statement_timestamp())
                  AND (SELECT count(*) FROM active) < %s
                  AND (SELECT count(*) FROM active WHERE tenant_id IS NOT DISTINCT FROM work.tenant_id) < %s
                  AND NOT EXISTS (SELECT 1 FROM active WHERE queue_id=work.queue_id AND run_id=work.run_id)
                ORDER BY work.dispatch_priority DESC, work.available_at, work.work_id
                LIMIT 1 FOR UPDATE OF work SKIP LOCKED
            ) UPDATE {self._table} work SET
                lease_id=%s, worker_id=%s, acquired_at=clock_timestamp(),
                expires_at=clock_timestamp() + %s,
                fence=GREATEST(work.fence + 1, (extract(epoch FROM clock_timestamp()) * 1000000)::bigint),
                attempt=work.attempt + (work.lease_id IS NOT NULL)::int
            FROM candidate WHERE work.queue_id=%s AND work.idempotency_key=candidate.idempotency_key
            RETURNING work.payload, work.available_at, work.attempt, work.lease_id, work.worker_id,
                work.fence, work.acquired_at, work.expires_at""",
                (self.queue_id, self._max_active, max_tenant, uuid4().hex, str(worker_id),
                 duration, self.queue_id))
            row = await rows.fetchone()
            return self._lease(row) if row else None

    async def claim(self, worker_id, *, lease_duration, policy=None, wait_timeout=None):
        if lease_duration.total_seconds() <= 0:
            raise ValueError("lease_duration must be positive")
        if wait_timeout is not None and wait_timeout < 0:
            raise ValueError("wait_timeout must be nonnegative")
        max_tenant = min(self._max_tenant, getattr(policy, "max_active_per_tenant", None) or self._max_tenant)
        clock = asyncio.get_running_loop().time
        deadline = clock() + wait_timeout if wait_timeout is not None else None
        with self._wakeups.subscribe(self.queue_id) as wake:
            while True:
                wake.clear()
                if lease := await self._claim(worker_id, lease_duration, max_tenant):
                    return lease
                remaining = self._poll if deadline is None else deadline - clock()
                if remaining <= 0:
                    return None
                await wait_for_postgres_wakeup(wake, min(remaining, self._poll))

    def _fenced_key(self, lease):
        return self.queue_id, lease.work.idempotency_key, lease.lease_id, lease.fencing_token

    async def assert_fence(self, lease):
        async with self._connection() as connection:
            await lock_worker_lease(connection, self._table, self.queue_id, lease, lock=False)

    async def execute_fenced(self, lease, operation):
        # Keep local operation ordering consistent with the SQL-only path,
        # including callbacks that acquire a Session lock before returning.
        lock = self._fence_locks.setdefault(lease.lease_id, asyncio.Lock())
        async with lock, self._connection() as connection:
            await lock_worker_lease(connection, self._table, self.queue_id, lease)
            return await operation()

    async def execute_storage_fenced(self, lease, operation):
        # The matching SessionStore validates and locks this row in each write transaction.
        lock = self._fence_locks.setdefault(lease.lease_id, asyncio.Lock())
        async with lock:
            token = active_postgres_fence.set((self.postgres_fence_identity, self.queue_id, lease))
            try:
                return await operation()
            finally:
                active_postgres_fence.reset(token)

    async def renew(self, lease, *, lease_duration):
        if lease_duration.total_seconds() <= 0:
            raise ValueError("lease_duration must be positive")
        async with self._connection() as connection:
            # A heartbeat near expiration must be visible before a claim uses
            # the freed capacity to admit a different Run.
            await self._lock_quota(connection)
            rows = await connection.execute(f"""UPDATE {self._table} SET expires_at=clock_timestamp() + %s
                WHERE queue_id=%s AND idempotency_key=%s AND lease_id=%s AND fence=%s
                  AND terminal_at IS NULL AND expires_at > clock_timestamp() RETURNING expires_at""",
                (lease_duration, *self._fenced_key(lease)))
            row = await rows.fetchone()
            if row is None:
                raise postgres_lease_lost()
            return lease.model_copy(update={"expires_at": row[0]})

    async def release(self, lease, reason, *, requeue=False, available_at=None):
        async with self._connection() as connection:
            row = await connection.execute(f"""UPDATE {self._table} SET
                    terminal_at=CASE WHEN %s THEN NULL ELSE clock_timestamp() END,
                    available_at=COALESCE(%s,available_at), attempt=attempt + %s,
                    lease_id=NULL, worker_id=NULL, acquired_at=NULL, expires_at=NULL
                WHERE queue_id=%s AND idempotency_key=%s AND lease_id=%s AND fence=%s
                  AND terminal_at IS NULL AND expires_at > clock_timestamp()""",
                (requeue, available_at, int(requeue), *self._fenced_key(lease)))
            if row.rowcount != 1:
                raise postgres_lease_lost()
            if not requeue:
                await self._trim_terminal(connection)
            await self._wakeups.notify(connection)

    async def _trim_terminal(self, connection):
        await connection.execute(f"""DELETE FROM {self._table} WHERE queue_id=%s AND terminal_at IS NOT NULL
            AND idempotency_key IN (SELECT idempotency_key FROM {self._table}
                WHERE queue_id=%s AND terminal_at IS NOT NULL ORDER BY terminal_at DESC,idempotency_key OFFSET %s)""",
            (self.queue_id, self.queue_id, self._max_retained))

    async def reschedule_pending(self, work_id, available_at):
        async with self._connection() as connection:
            row = await connection.execute(f"""UPDATE {self._table} SET available_at=%s
                WHERE queue_id=%s AND work_id=%s AND terminal_at IS NULL AND lease_id IS NULL""",
                (available_at, self.queue_id, work_id))
            if row.rowcount:
                await self._wakeups.notify(connection, self.queue_id)
            return bool(row.rowcount)

    async def cancel(self, work_id):
        async with self._connection() as connection:
            row = await connection.execute(f"""UPDATE {self._table} SET terminal_at=clock_timestamp(), cancelled=TRUE,
                    lease_id=NULL, worker_id=NULL, acquired_at=NULL, expires_at=NULL
                WHERE queue_id=%s AND work_id=%s AND terminal_at IS NULL""", (self.queue_id, work_id))
            if row.rowcount:
                await self._trim_terminal(connection)
                await self._wakeups.notify(connection)
            return bool(row.rowcount)

    async def reap_expired(self):
        async with self._connection() as connection:
            row = await connection.execute(f"""UPDATE {self._table} SET attempt=attempt+1,
                    lease_id=NULL, worker_id=NULL, acquired_at=NULL, expires_at=NULL
                WHERE queue_id=%s AND terminal_at IS NULL AND expires_at <= clock_timestamp()""", (self.queue_id,))
            if row.rowcount:
                await self._wakeups.notify(connection)
            return row.rowcount

    async def pending_count(self):
        async with self._connection() as connection:
            cursor = await connection.execute(f"""SELECT count(*) FROM {self._table} WHERE queue_id=%s
                AND terminal_at IS NULL AND (expires_at IS NULL OR expires_at <= clock_timestamp())""",
                (self.queue_id,))
            return (await cursor.fetchone())[0]

    async def existing_work_ids(self):
        async with self._connection() as connection:
            rows = await connection.execute(
                f"SELECT work_id FROM {self._table} WHERE queue_id=%s AND (terminal_at IS NULL OR cancelled)",
                (self.queue_id,),
            )
            return frozenset(row[0] for row in await rows.fetchall())

    async def close(self):
        self._closed = True
        await self._wakeups.close()
        async with self._open_lock:
            if self._pool is not None:
                await self._pool.close()
