"""Two PostgreSQL executors sharing one disposable database."""

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
import pytest_asyncio

from sagents.v2.contracts.common import utc_now
from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.runtime.execution.scheduler import LeaseReleaseReason, WorkItem
from sagents.v2.runtime.execution.scheduler.plugins.postgres import PostgresScheduler
from pathlib import Path
from sagents.v2.runtime.session.plugins.postgres import PostgresSessionStore


@pytest_asyncio.fixture
async def postgres_namespace():
    import os
    import psycopg
    from psycopg import sql

    dsn = os.getenv("SAGE_V2_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("set SAGE_V2_TEST_POSTGRES_DSN to a disposable PostgreSQL database")
    prefix = "fleet_" + uuid4().hex[:12]
    fixture = PostgresSessionStore(dsn, table_prefix=prefix)
    try:
        await fixture._ensure_ready()
    finally:
        await fixture.close()
    schema = Path(__file__).with_name("postgres_scheduler_schema.sql").read_text()
    async with await psycopg.AsyncConnection.connect(dsn) as connection:
        await connection.execute(schema.replace("test_session_", prefix + "_"))
    try:
        yield dsn, prefix
    finally:
        async with await psycopg.AsyncConnection.connect(dsn) as connection:
            for suffix in ("scheduler_work", "attachments", "derived_state", "start_idempotency", "locations",
                           "run_events", "session_mutations", "sessions"):
                await connection.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(prefix + "_" + suffix)))


async def test_claim_once_and_expired_worker_cannot_mutate(postgres_namespace):
    dsn, prefix = postgres_namespace
    first = PostgresScheduler(dsn=dsn, table_prefix=prefix)
    second = PostgresScheduler(dsn=dsn, table_prefix=prefix)
    work = WorkItem(work_id="work-1", run_id="run-1", tenant_id="user", available_at=utc_now(), idempotency_key="one")
    try:
        assert await first.submit(work)
        assert not await second.submit(work)
        old, other = await asyncio.gather(
            first.claim("first", lease_duration=timedelta(seconds=2), wait_timeout=0),
            second.claim("second", lease_duration=timedelta(seconds=2), wait_timeout=0),
        )
        assert (old is None) != (other is None)
        owner, contender, lease = (first, second, old) if old else (second, first, other)
        async with owner._pool.connection() as connection:
            await connection.execute(f'UPDATE "{prefix}_scheduler_work" SET expires_at = clock_timestamp() - interval \'1 second\'')
        successor = await contender.claim("replacement", lease_duration=timedelta(seconds=5), wait_timeout=0)
        assert successor and successor.fencing_token > lease.fencing_token and successor.work.attempt == 2
        with pytest.raises(SageV2Error, match="lease"):
            await owner.execute_fenced(lease, lambda: pytest.fail("old worker executed"))
        await contender.release(successor, LeaseReleaseReason.COMPLETED)
        assert await first.pending_count() == 0
    finally:
        await first.close()
        await second.close()


async def test_claim_wakes_other_node_and_enforces_shared_tenant_quota(postgres_namespace):
    dsn, prefix = postgres_namespace
    first = PostgresScheduler(dsn=dsn, table_prefix=prefix, poll_seconds=30, max_concurrent_runs_per_tenant=1)
    second = PostgresScheduler(dsn=dsn, table_prefix=prefix, poll_seconds=30, max_concurrent_runs_per_tenant=1)
    managed = PostgresScheduler(dsn=dsn, table_prefix=prefix, queue_id="managed",
                                max_concurrent_runs_per_tenant=1)
    pending = asyncio.create_task(second.claim("other", lease_duration=timedelta(seconds=15)))
    try:
        await wait_for_listener(dsn, prefix + "_scheduler_ready")
        for work_id, tenant in (("a", "shared"), ("b", "shared"), ("c", "separate")):
            await first.submit(WorkItem(
                work_id=work_id, run_id=work_id, tenant_id=tenant,
                available_at=utc_now(), idempotency_key=work_id,
            ))
        owned = await asyncio.wait_for(pending, 2)
        assert owned.work.work_id == "a"
        free = await first.claim("first", lease_duration=timedelta(seconds=15), wait_timeout=0)
        assert free.work.work_id == "c"
        assert await second.claim("other", lease_duration=timedelta(seconds=15), wait_timeout=0) is None
        managed_work = WorkItem(work_id="d", run_id="d", tenant_id="shared",
                                available_at=utc_now(), idempotency_key="d")
        assert await managed.submit(managed_work)
        assert await managed.claim("managed", lease_duration=timedelta(seconds=15), wait_timeout=0) is None
        await second.release(owned, LeaseReleaseReason.COMPLETED)
        assert await managed.cancel(managed_work.work_id)
        assert not await managed.restore_queued(managed_work)
        next_lease = await first.claim("first", lease_duration=timedelta(seconds=15), wait_timeout=0)
        assert next_lease.work.work_id == "b"
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await asyncio.gather(first.close(), second.close(), managed.close())


async def wait_for_listener(dsn, channel):
    import psycopg

    async with asyncio.timeout(3), await psycopg.AsyncConnection.connect(dsn, autocommit=True) as connection:
        while True:
            result = await connection.execute(
                "SELECT 1 FROM pg_stat_activity WHERE query=%s AND pid<>pg_backend_pid()",
                (f'LISTEN "{channel}"',),
            )
            if await result.fetchone():
                return
            await asyncio.sleep(0.01)


async def test_other_node_replays_receipt_and_recovers_partial_answer(postgres_namespace):
    from contextlib import aclosing

    from sagents.v2.contracts.events import ItemEventData, RunEventData
    from sagents.v2.contracts.items import ItemSnapshot, ItemStatus, ToolResultItemData
    from sagents.v2.contracts.run_state import EventCursor, RunState
    from sagents.v2.runtime.session.contracts import EventDraft
    from sagents.v2.runtime.session.fencing import LeaseFencedSessionStore, validate_distributed_pair
    from sagents.v2.runtime.session.plugins.postgres.distributed import DistributedPostgresSessionStore
    from tests.sagents.v2.test_sql_session_store_contract import CONTEXT, command

    dsn, prefix = postgres_namespace
    leader = PostgresScheduler(dsn=dsn, table_prefix=prefix)
    follower = PostgresScheduler(dsn=dsn, table_prefix=prefix)
    submitter = DistributedPostgresSessionStore(dsn, table_prefix=prefix, event_poll_seconds=30)
    consumer = DistributedPostgresSessionStore(dsn, table_prefix=prefix, event_poll_seconds=30)
    first = LeaseFencedSessionStore(submitter, leader)
    second = LeaseFencedSessionStore(consumer, follower)

    async def change(store, run, new_state, key, *drafts):
        return await store.commit_run(
            run_id=run.run_id, expected_revision=run.revision, expected_states={run.state},
            new_state=new_state, drafts=drafts, context=CONTEXT, idempotency_key=key,
        )

    try:
        validate_distributed_pair(submitter, leader, await leader.capabilities())
        with pytest.raises(SageV2Error, match="same PostgreSQL"):
            mismatched = PostgresScheduler(dsn=dsn, table_prefix=prefix, queue_id="foreign")
            validate_distributed_pair(submitter, mismatched, await leader.capabilities())
        assert not await consumer.list_dispatchable_runs()
        created, duplicate = await asyncio.gather(
            first.create_run(command(), CONTEXT), second.create_run(command(), CONTEXT),
        )
        rid = created.handle.run_id
        assert duplicate.handle.run_id == rid
        run = await second.get_run(rid)
        assert rid in {item.run.run_id for item in await consumer.list_dispatchable_runs()}
        await leader.submit(WorkItem(work_id=rid, run_id=rid, available_at=utc_now(), idempotency_key=rid))
        lease = await leader.claim("original", lease_duration=timedelta(seconds=15), wait_timeout=0)
        assert lease is not None
        async with first.lease_scope(lease):
            async with aclosing(second.subscribe_events(EventCursor(run_id=rid, run_sequence=run.last_run_sequence))) as stream:
                pending = asyncio.create_task(anext(stream))
                try:
                    await wait_for_listener(dsn, prefix + "_session_events")
                    started = await change(first, run, RunState.RUNNING, "running",
                                           EventDraft(type="run.started", data=RunEventData(state="running")))
                    assert await asyncio.wait_for(pending, 2) == started.events[0]
                    assert await second.read_dispatch_run(rid) == started.run
                    assert consumer._coordinator._runs[rid].state == run.state
                finally:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
            now = utc_now()
            receipt = ItemSnapshot(
                item_id="receipt", run_id=rid, status=ItemStatus.COMPLETED,
                data=ToolResultItemData(tool_call_id="faq", metadata={"source": "faq-1"}), created_at=now, updated_at=now,
            )
            recorded = await change(first, started.run, RunState.RUNNING, "receipt",
                                    EventDraft(type="item.completed", item_id=receipt.item_id,
                                               data=ItemEventData(operation="completed", item=receipt)))
            partial = await first.commit_model_stream_batch(
                run=recorded.run, context=CONTEXT, idempotency_key="partial",
                drafts=(EventDraft(type="message.delta", item_id="answer",
                                   data=ItemEventData(operation="delta", delta="partial answer")),),
            )
            async with aclosing(second.subscribe_events(EventCursor(run_id=rid, run_sequence=started.run.last_run_sequence))) as replay:
                assert (await asyncio.wait_for(anext(replay), 2)).data.item == receipt
                assert (await asyncio.wait_for(anext(replay), 2)).data.delta == "partial answer"
            async with leader._pool.connection() as connection:
                await connection.execute(
                    f'UPDATE "{prefix}_scheduler_work" SET expires_at=clock_timestamp() - interval \'1 second\''
                )
            next_lease = await follower.claim("replacement", lease_duration=timedelta(seconds=15), wait_timeout=0)
            assert next_lease is not None
            with pytest.raises(SageV2Error) as rejected:
                await change(first, partial, RunState.CANCELLED, "stale")
            assert rejected.value.info.code == "scheduler.fence_rejected"
        current = await second.get_run(rid)
        assert current.revision == partial.revision
        async with second.lease_scope(next_lease):
            stopped = await change(second, current, RunState.CANCELLED, "recovered")
        final_items = [event.data.item for event in stopped.events if event.type == "message.completed"]
        assert [block.text for item in final_items for block in item.data.content] == ["partial answer"]
        assert any(getattr(event.data, "item", None) == receipt for event in await first.read_events(rid))
        await follower.release(next_lease, LeaseReleaseReason.CANCELLED)
    finally:
        await asyncio.gather(submitter.close(), consumer.close(), leader.close(), follower.close())



async def test_scheduler_connection_failure_is_retryable(monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    pytest.importorskip("psycopg_pool")
    scheduler = PostgresScheduler(dsn="postgresql://test@localhost/database")

    async def unavailable():
        raise psycopg.OperationalError("connection failed")

    monkeypatch.setattr(scheduler, "_ready_pool", unavailable)
    with pytest.raises(SageV2Error) as failure:
        await scheduler.pending_count()
    assert failure.value.info.code == "scheduler.postgres_unavailable"
    assert failure.value.info.retryable
