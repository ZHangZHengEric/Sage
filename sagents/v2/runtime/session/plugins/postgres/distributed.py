"""Authoritative SQL writes and cross-process Run event streaming."""

from contextlib import asynccontextmanager

from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.contracts.events import RuntimeEvent
from sagents.v2.runtime.distributed.postgres import (
    PostgresWakeups, active_postgres_fence, lock_worker_lease, postgres_lease_lost,
    wait_for_postgres_wakeup,
)
from sagents.v2.runtime.session.state import SessionStoreCoordinator
from . import PostgresSessionStore
from .state import _PREFIX, _PostgresSessionState


class _DistributedPostgresState(_PostgresSessionState):
    def __init__(
        self, dsn, *, scheduler_table_prefix=None, scheduler_queue_id="default",
        event_poll_seconds=0.5, **kwargs,
    ):
        super().__init__(dsn, provision_schema=False, **kwargs)
        scheduler_prefix = self.table_prefix if scheduler_table_prefix is None else scheduler_table_prefix
        if (not self.table_prefix or not _PREFIX.fullmatch(scheduler_prefix)
                or not scheduler_queue_id or event_poll_seconds <= 0):
            raise ValueError("invalid distributed PostgreSQL SessionStore configuration")
        self.postgres_fence_identity = (self.dsn, scheduler_prefix, scheduler_queue_id)
        self._scheduler_table = f'"{scheduler_prefix}_scheduler_work"'
        self._event_poll_seconds = event_poll_seconds
        self._run_wakeups = PostgresWakeups(self.dsn, f"{self.table_prefix}_session_events")

    @property
    def capabilities(self):
        return {**super().capabilities, "multi_process_writes": True,
                "cross_process_subscribe": True, "atomic_worker_fence": True}

    @asynccontextmanager
    async def _writer_connection(self):
        from psycopg.errors import SerializationFailure

        async with super()._writer_connection() as connection:
            fence = active_postgres_fence.get()
            if fence is not None:
                identity, queue, lease = fence
                if identity != self.postgres_fence_identity:
                    raise postgres_lease_lost()
                try:
                    await lock_worker_lease(connection, self._scheduler_table, queue, lease)
                except SerializationFailure:
                    # A concurrent heartbeat updated the lease before we acquired its row.
                    await connection.rollback()
                    await lock_worker_lease(connection, self._scheduler_table, queue, lease)
            yield connection

    async def create_run(self, command, context):
        try:
            return await super().create_run(command, context)
        except SageV2Error as exc:
            if exc.info.code != "session.revision_conflict":
                raise
            # Another ingress may have committed the same idempotency key.
            return await super().create_run(command, context)

    async def read_dispatch_run(self, run_id):
        # A remote observer needs only the durable Run header. Leave the
        # resident Session and its revision baseline to execution callers.
        return await self._query_get_run(run_id)

    async def _prepare_session_access(self, session_id):
        async with self._reader_connection() as connection:
            cursor = await connection.execute(
                f"SELECT revision FROM {self._table('sessions')} WHERE session_id=%s", (session_id,))
            head = await cursor.fetchone()
        if (head[0] if head else None) != self._persisted_session_revisions.get(session_id):
            self._stale_session_ids.add(session_id)
        await super()._prepare_session_access(session_id)

    async def _notify_session_commit(self, connection, session_id):
        await self._run_wakeups.notify(connection, session_id)

    async def commit_model_stream_batch(self, **kwargs):
        # Persist replay-buffered deltas in the Run log with the usual Run cursor.
        # They have no Session sequence and do not enter canonical model history.
        return await SessionStoreCoordinator.commit_model_stream_batch(self, **kwargs)

    def _interrupted_item_drafts_locked(self, row, new_state, *, preview_events=None):
        pending = []
        completed = set()
        for event in reversed(self._run_events[row.run_id]):
            if event.type in {"message.completed", "reasoning.completed", "item.completed"}:
                completed.add(event.item_id)
            elif event.type in {"message.delta", "reasoning.delta"} and event.item_id not in completed:
                pending.append(event)
        return super()._interrupted_item_drafts_locked(row, new_state, preview_events=reversed(pending))

    async def subscribe_events(self, cursor):
        await self._ensure_ready()
        run_id, sequence = cursor.run_id, cursor.run_sequence
        session_id = await self._locate_session("run_id", run_id)
        if session_id is None:
            raise self._not_found("run.not_found", run_id)
        with self._run_wakeups.subscribe(session_id) as wake:
            while not self._closed:
                wake.clear()
                async with self._reader_connection() as connection:
                    rows = await connection.execute(f"""SELECT event
                        FROM {self._table('run_events')} WHERE run_id=%s AND run_sequence>%s
                        ORDER BY run_sequence LIMIT %s""", (run_id, sequence, self._subscriber_queue_size))
                    page = await rows.fetchall()
                    if not page:
                        head = await connection.execute(f"SELECT 1 FROM {self._table('sessions')} WHERE session_id=%s",
                                                        (session_id,))
                        if await head.fetchone() is None:
                            raise self._not_found("run.not_found", run_id)
                for row in page:
                    event = RuntimeEvent.model_validate(row[0])
                    sequence = event.run_sequence
                    yield event
                if len(page) < self._subscriber_queue_size:
                    await wait_for_postgres_wakeup(wake, self._event_poll_seconds)

    async def list_dispatchable_runs(self):
        if not self._dispatch_recovered:
            return await super().list_dispatchable_runs()

        # Refresh remote admissions and discard stale active cache entries
        # when another worker completed their last dispatchable Run.
        resident = await SessionStoreCoordinator.list_dispatchable_runs(self)
        stale = {intent.run.session_id for intent in resident}

        async def refresh(session_id, *, missing_ok):
            stale.discard(session_id)
            async with self._session_read(session_id):
                await self._ensure_session_loaded(session_id, missing_ok=missing_ok)

        async with self._session_cache.operation():
            await self._scan_dispatchable_sessions(refresh)
            for session_id in tuple(stale):
                await refresh(session_id, missing_ok=True)
        return await SessionStoreCoordinator.list_dispatchable_runs(self)

    async def close(self):
        await self._run_wakeups.close()
        await super().close()


class DistributedPostgresSessionStore(PostgresSessionStore):
    plugin_id = "sage.session.postgres-distributed"
    name = "Distributed PostgreSQL SessionStore"
    description = "PostgreSQL Session CAS, fenced writes and cross-process event replay."

    def __init__(self, dsn, **kwargs):
        object.__setattr__(self, "_coordinator", _DistributedPostgresState(dsn, **kwargs))
