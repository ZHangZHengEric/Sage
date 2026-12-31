"""Exercise claim, recovery and lease boundaries without changing a live server."""

import asyncio
import errno
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fakeredis.aioredis import FakeRedis
from pymysql.err import OperationalError
from redis import exceptions as redis_errors
from sqlalchemy.exc import OperationalError as SqlError

from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.contracts.principals import ActorRef, PrincipalType, RequestContext
from sagents.v2.contracts.run_state import RunState
from sagents.v2.runtime.execution.dispatcher import LocalWorkerDispatcher
from sagents.v2.runtime.execution.scheduler import (
    InMemoryScheduler,
    RedisDistributedScheduler,
)
from sagents.v2.runtime.execution.scheduler.retry import (
    retry_delay,
    scheduler_retry_reason,
)


CONTEXT = RequestContext(
    actor=ActorRef(principal_id="test", principal_type=PrincipalType.SERVICE)
)
RUN = SimpleNamespace(run_id="outage", revision=0)


class Driver:
    def __init__(self):
        self.effects = []
        self.snapshots = {}
        self.runtime = SimpleNamespace(
            get_run=self.get_run,
            session_store=SimpleNamespace(
                get_latest_checkpoint=AsyncMock(return_value=SimpleNamespace(state={})),
            ),
        )

    async def get_run(self, run_id):
        return self.snapshots.setdefault(run_id, SimpleNamespace(state=RunState.QUEUED))

    def ensure_execution(self, run_id, context, *, resume):
        async def execute():
            self.effects.append(run_id)
            snapshot = await self.get_run(run_id)
            snapshot.state = RunState.COMPLETED
            return snapshot

        return asyncio.create_task(execute())


async def until(condition):
    async with asyncio.timeout(4):
        while not condition():
            await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_remote_run_read_failure_only_settles_its_local_waiter(monkeypatch):
    from sagents.v2.runtime.session.plugins.postgres.distributed import DistributedPostgresSessionStore

    scheduler = InMemoryScheduler()
    dispatcher = LocalWorkerDispatcher(scheduler, max_concurrent_runs=1, distributed_claims=True)
    claim = scheduler.claim
    remote_ready = asyncio.Event()
    driver = Driver()
    observer = Driver()
    store = DistributedPostgresSessionStore("postgresql://localhost/test")
    observer.runtime.session_store = store
    error = SageV2Error(RuntimeErrorInfo(
        code="session_store.corrupt_sequence", category=ErrorCategory.CORRUPT_STATE,
        message="event sequence is corrupt",
    ))

    async def local_claim(*args, **kwargs):
        await remote_ready.wait()
        monkeypatch.setattr(scheduler, "claim", claim)
        return None

    completed = SimpleNamespace(state=RunState.COMPLETED)
    driver.runtime.get_run = AsyncMock(side_effect=error)
    read = AsyncMock(return_value=completed)
    monkeypatch.setattr(store, "_query_get_run", read)
    monkeypatch.setattr(scheduler, "claim", local_claim)
    try:
        failed = await dispatcher.submit(driver, RUN, CONTEXT)
        lease = await claim("remote", lease_duration=dispatcher.lease_duration, wait_timeout=0)
        assert lease.work.run_id == RUN.run_id
        other = await dispatcher.submit(observer, SimpleNamespace(run_id="other"), CONTEXT)
        await claim("remote-2", lease_duration=dispatcher.lease_duration, wait_timeout=0)
        remote_ready.set()
        with pytest.raises(SageV2Error) as caught:
            await asyncio.wait_for(failed, 2)
        assert caught.value is error
        assert await asyncio.wait_for(other, 2) is completed
        read.assert_awaited_once_with("other")
        await scheduler.assert_fence(lease)
        assert dispatcher.ready and dispatcher.scheduler_health()["claim_failures"] == 0
        driver.runtime.get_run = driver.get_run
        next_run = await dispatcher.submit(driver, SimpleNamespace(run_id="next"), CONTEXT)
        assert (await asyncio.wait_for(next_run, 2)).state == RunState.COMPLETED
        assert driver.effects == ["next"]
    finally:
        await dispatcher.close()
        await scheduler.close()
        await store.close()


@pytest.mark.asyncio
async def test_redis_misconf_at_exec_then_read_only_then_writable(monkeypatch):
    scheduler = RedisDistributedScheduler(
        redis_url="redis://unused", max_concurrent_runs=1
    )
    redis = FakeRedis(decode_responses=True)
    scheduler._redis = redis
    dispatcher = LocalWorkerDispatcher(
        scheduler, max_concurrent_runs=1, distributed_claims=True
    )
    driver = Driver()
    blocked = True
    pipeline = type(redis.pipeline())
    execute = pipeline.execute
    write = redis.set
    probes = []

    async def fail_claim(pipe, *args, **kwargs):
        if blocked and any(
            command[0] == "SETRANGE" for command, _ in pipe.command_stack
        ):
            error = redis_errors.ResponseError(
                "MISCONF Redis is configured to save RDB snapshots, but it's currently unable to persist"
            )
            pipe.annotate_exception(error, 1, ("SETRANGE", "private"))
            raise error from redis_errors.ExecAbortError("Transaction discarded")
        return await execute(pipe, *args, **kwargs)

    async def probe(key, *args, **kwargs):
        if not key.endswith(":write-probe"):
            return await write(key, *args, **kwargs)
        probes.append(key)
        if blocked:
            raise redis_errors.ResponseError("MISCONF Redis cannot persist")
        return await write(key, *args, **kwargs)

    monkeypatch.setattr(pipeline, "execute", fail_claim)
    monkeypatch.setattr(redis, "set", probe)
    try:
        result = await dispatcher.submit(driver, RUN, CONTEXT)
        workers = tuple(dispatcher._workers)
        await until(lambda: dispatcher.scheduler_health()["claim_attempt"] == 2)
        assert await redis.time()
        assert len(probes) == 1
        assert dispatcher.scheduler_health()["claim_reason"] == "redis_write_rejected"
        assert dispatcher.scheduler_health()["retry_delay_seconds"] == 0.2
        assert not dispatcher.ready and not result.done() and not driver.effects
        blocked = False
        assert (await asyncio.wait_for(result, 4)).state == RunState.COMPLETED
        assert dispatcher.ready and tuple(dispatcher._workers) == workers
        assert dispatcher.scheduler_health()["claim_recoveries"] == 1
        assert driver.effects == [RUN.run_id]
        assert await scheduler.existing_work_ids() == frozenset()
        assert len(probes) == 2
    finally:
        await dispatcher.close()
        await scheduler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        SqlError("hidden query", {}, OperationalError(1114, "table full")),
        OperationalError(1021, "disk full"),
        OperationalError(1030, "Got error 28 from storage engine"),
        OperationalError(2013, "lost connection"),
        ConnectionResetError("peer reset"),
        OSError(errno.ENOSPC, "no space"),
        redis_errors.ReadOnlyError("replica"),
    ],
)
async def test_claim_retries_then_drains_once(monkeypatch, failure):
    scheduler = InMemoryScheduler()
    claim = scheduler.claim
    driver = Driver()
    dispatcher = LocalWorkerDispatcher(scheduler, max_concurrent_runs=1)
    failures = 0

    async def outage(*args, **kwargs):
        nonlocal failures
        if not failures:
            failures += 1
            raise failure
        return await claim(*args, **kwargs)

    monkeypatch.setattr(scheduler, "claim", outage)
    try:
        result = await dispatcher.submit(driver, RUN, CONTEXT)
        await until(lambda: not dispatcher.ready)
        assert dispatcher.scheduler_health()["state"] == "retrying"
        assert (await asyncio.wait_for(result, 2)).state == RunState.COMPLETED
        assert dispatcher.ready and driver.effects == [RUN.run_id]
    finally:
        await dispatcher.close()
        await scheduler.close()


def test_permanent_errors_and_backoff_bound():
    for error in (
        redis_errors.AuthenticationError("bad key"),
        redis_errors.ResponseError("WRONGTYPE bad data"),
        redis_errors.ResponseError("NOPERM SET"),
        OperationalError(1045, "access denied"),
        OperationalError(1030, "corrupt storage engine"),
        SageV2Error(
            RuntimeErrorInfo(
                code="scheduler.persistence_failed",
                message="reopen queue",
                category=ErrorCategory.RESOURCE_LOST,
                retryable=True,
            )
        ),
        OperationalError(1146, "missing table"),
        PermissionError("forbidden"),
        ValueError("configuration"),
    ):
        assert scheduler_retry_reason(error) is None
    assert [retry_delay(i) for i in range(1, 9)] == [0.1, 0.2, 0.4, 0.8, 1.6, 3.2, 5, 5]
    assert retry_delay(100000) == 5


@pytest.mark.asyncio
async def test_mysql_first_scan_recovers_without_restart():
    driver = Driver()
    scan = AsyncMock(side_effect=[OperationalError(2006, "server gone"), ()])
    driver.runtime.session_store.list_dispatchable_runs = scan
    scheduler = InMemoryScheduler()
    dispatcher = LocalWorkerDispatcher(scheduler, max_concurrent_runs=1)
    dispatcher.attach_recovery_agent(driver)
    try:
        await dispatcher.start()
        assert (
            not dispatcher.ready and dispatcher.scheduler_health()["recovery_retrying"]
        )
        await until(lambda: dispatcher.ready)
        assert scan.await_count == 2
        result = await dispatcher.submit(driver, RUN, CONTEXT)
        assert (await asyncio.wait_for(result, 2)).state == RunState.COMPLETED
        assert driver.effects == [RUN.run_id]
    finally:
        await dispatcher.close()
        await scheduler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "boundary", ["claim", "release", "before_release", "recovery_read"]
)
async def test_uncertain_ack_reconciles_durable_state_once(monkeypatch, boundary):
    scheduler = InMemoryScheduler()
    driver = Driver()
    dispatcher = LocalWorkerDispatcher(
        scheduler, max_concurrent_runs=1, lease_seconds=0.2, distributed_claims=True
    )
    original_claim = scheduler.claim
    original_release = scheduler.release
    injected = []

    async def claim(*args, **kwargs):
        lease = await original_claim(*args, **kwargs)
        if lease and not injected and boundary in {"claim", "recovery_read"}:
            injected.append(lease.lease_id)
            if boundary == "recovery_read":

                async def read_after_reconnect(run_id):
                    driver.runtime.get_run = driver.get_run
                    raise OperationalError(1205, "lock wait")

                driver.runtime.get_run = read_after_reconnect
            raise ConnectionResetError("lost EXEC reply")
        return lease

    async def release(*args, **kwargs):
        if not injected and boundary in {"release", "before_release"}:
            injected.append(args[0].lease_id)
            if boundary == "release":
                await original_release(*args, **kwargs)
            raise redis_errors.TimeoutError("lost release reply")
        await original_release(*args, **kwargs)

    monkeypatch.setattr(scheduler, "claim", claim)
    monkeypatch.setattr(scheduler, "release", release)
    try:
        result = await dispatcher.submit(driver, RUN, CONTEXT)
        assert (await asyncio.wait_for(result, 5)).state == RunState.COMPLETED
        assert injected and driver.effects == [RUN.run_id]
        assert dispatcher.ready
        assert await scheduler.pending_count() == 0
        assert not scheduler._leases
    finally:
        await dispatcher.close()
        await scheduler.close()


@pytest.mark.asyncio
async def test_transient_renewal_preserves_running_lease(monkeypatch):
    scheduler = InMemoryScheduler()
    dispatcher = LocalWorkerDispatcher(
        scheduler, max_concurrent_runs=1, lease_seconds=0.6
    )
    driver = Driver()
    resumed = asyncio.Event()
    renew = scheduler.renew
    calls = []

    async def renew_after_outage(lease, **kwargs):
        calls.append(lease.lease_id)
        if len(calls) == 1:
            raise redis_errors.ResponseError("MISCONF unable to persist")
        renewed = await renew(lease, **kwargs)
        resumed.set()
        return renewed

    async def execute():
        driver.effects.append(RUN.run_id)
        await resumed.wait()
        snapshot = await driver.get_run(RUN.run_id)
        snapshot.state = RunState.COMPLETED
        return snapshot

    monkeypatch.setattr(scheduler, "renew", renew_after_outage)
    monkeypatch.setattr(
        driver, "ensure_execution", lambda *a, **kw: asyncio.create_task(execute())
    )
    try:
        result = await dispatcher.submit(driver, RUN, CONTEXT)
        await until(lambda: dispatcher.scheduler_health()["renew_retrying"] == 1)
        assert not dispatcher.ready
        assert (await asyncio.wait_for(result, 2)).state == RunState.COMPLETED
        assert dispatcher.ready and len(calls) == 2 and calls[0] == calls[1]
        assert driver.effects == [RUN.run_id]
    finally:
        await dispatcher.close()
        await scheduler.close()


@pytest.mark.asyncio
async def test_shutdown_interrupts_backoff(monkeypatch):
    scheduler = InMemoryScheduler()
    dispatcher = LocalWorkerDispatcher(scheduler, max_concurrent_runs=1)
    claim = AsyncMock(side_effect=redis_errors.ConnectionError("offline"))
    monkeypatch.setattr(scheduler, "claim", claim)
    try:
        await dispatcher.start(recover=False)
        await until(lambda: dispatcher.scheduler_health()["claim_attempt"] == 3)
        await asyncio.wait_for(dispatcher.close(), 0.2)
        assert dispatcher.scheduler_health()["state"] == "closed"
        assert claim.await_count == 3
    finally:
        await dispatcher.close()
        await scheduler.close()


@pytest.mark.asyncio
async def test_real_rdb_failure_recovers_queued_work_without_restart(tmp_path):
    """Opt-in isolated Redis process. Never change the settings of a shared server."""
    import os
    import tempfile
    from pathlib import Path

    from redis.asyncio import Redis
    from redis.asyncio.retry import Retry
    from redis.backoff import NoBackoff

    binary = os.getenv("SAGE_TEST_REDIS_SERVER")
    if not binary:
        pytest.skip("set SAGE_TEST_REDIS_SERVER to an absolute redis-server path")
    assert Path(binary).is_absolute()
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        socket_path = Path(directory) / "redis.sock"
        process = await asyncio.create_subprocess_exec(
            binary,
            "--port",
            "0",
            "--unixsocket",
            str(socket_path),
            "--unixsocketperm",
            "700",
            "--dir",
            str(tmp_path),
            "--appendonly",
            "yes",
            "--save",
            "3600 1",
            "--stop-writes-on-bgsave-error",
            "yes",
            "--logfile",
            str(tmp_path / "server.log"),
        )
        scheduler = RedisDistributedScheduler(
            redis_url="redis://unused", max_concurrent_runs=1
        )
        redis = Redis(
            unix_socket_path=str(socket_path),
            decode_responses=True,
            retry=Retry(NoBackoff(), 0),
        )
        scheduler._redis = redis
        driver = Driver()
        dispatcher = LocalWorkerDispatcher(
            scheduler, max_concurrent_runs=1, distributed_claims=True
        )
        dispatcher.attach_recovery_agent(driver)

        async def snapshot(expected):
            await redis.bgsave()
            async with asyncio.timeout(5):
                while True:
                    status = await redis.info("persistence")
                    if not status["rdb_bgsave_in_progress"]:
                        assert status["rdb_last_bgsave_status"] == expected
                        return
                    await asyncio.sleep(0.02)

        try:
            await until(lambda: socket_path.exists() or process.returncode is not None)
            assert process.returncode is None, (tmp_path / "server.log").read_text()
            await scheduler.start(None, None)
            for index in range(5):
                handle = SimpleNamespace(run_id=f"rdb-{index}", revision=0)
                await scheduler.submit(
                    dispatcher._work_item(handle, CONTEXT, resume=False)
                )
            # Prevent the atomic rename of the RDB file without filling the disk.
            blocker = tmp_path / "dump.rdb"
            blocker.mkdir()
            await snapshot("err")
            with pytest.raises(redis_errors.ResponseError, match="MISCONF"):
                await redis.set("probe", "blocked")
            await dispatcher.start(recover=False)
            workers = tuple(dispatcher._workers)
            await until(lambda: dispatcher.scheduler_health()["claim_attempt"] >= 2)
            assert not dispatcher.ready and not driver.effects
            assert (
                dispatcher.scheduler_health()["claim_reason"] == "redis_write_rejected"
            )
            blocker.rmdir()
            await snapshot("ok")
            await until(lambda: dispatcher.ready and len(driver.effects) == 5)
            assert tuple(dispatcher._workers) == workers
            assert dispatcher.scheduler_health()["claim_recoveries"] == 1
            assert sorted(driver.effects) == [f"rdb-{i}" for i in range(5)]
            async with asyncio.timeout(4):
                while await scheduler.existing_work_ids():
                    await asyncio.sleep(0.01)
            # Sever the existing connections and make new connections fail.
            # Restore the same endpoint without restarting either process.
            offline = socket_path.rename(socket_path.with_suffix(".offline"))
            try:
                await redis.connection_pool.disconnect()
                await until(
                    lambda: (
                        dispatcher.scheduler_health()["claim_reason"]
                        == "redis_connection"
                    )
                )
                assert not dispatcher.ready
            finally:
                offline.rename(socket_path)
            await until(lambda: dispatcher.ready)
            assert dispatcher.scheduler_health()["claim_recoveries"] == 2
            assert tuple(dispatcher._workers) == workers
            result = await dispatcher.submit(driver, RUN, CONTEXT)
            assert (await asyncio.wait_for(result, 4)).state == RunState.COMPLETED
            assert len(driver.effects) == 6 and driver.effects[-1] == RUN.run_id
        finally:
            await dispatcher.close()
            await scheduler.close()
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 2)
                except TimeoutError:
                    process.kill()
                    await process.wait()


@pytest.mark.asyncio
async def test_healthy_sibling_does_not_hide_claim_retries(monkeypatch):
    scheduler = InMemoryScheduler()
    dispatcher = LocalWorkerDispatcher(scheduler, max_concurrent_runs=2)
    blocked = asyncio.Event()
    sibling_succeeded = asyncio.Event()
    healthy = asyncio.Event()

    async def claim(worker_id, **kwargs):
        if worker_id == "local-0":
            if not healthy.is_set():
                blocked.set()
                raise redis_errors.ResponseError("MISCONF cannot persist")
        else:
            await blocked.wait()
            sibling_succeeded.set()
        await asyncio.sleep(0.01)
        return None

    monkeypatch.setattr(scheduler, "claim", claim)
    try:
        await dispatcher.start(recover=False)
        await until(sibling_succeeded.is_set)
        await until(lambda: dispatcher.scheduler_health()["claim_attempt"] >= 2)
        assert not dispatcher.ready
        healthy.set()
        await until(lambda: dispatcher.ready)
        assert dispatcher.scheduler_health()["claim_recoveries"] == 1
    finally:
        await dispatcher.close()
        await scheduler.close()
