from __future__ import annotations

from typing import Mapping
from sagents.v2.tool.plugins.ephemeral import ToolHandler

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from sagents.v2.contracts.run_state import RunHandle, RunSnapshot
    from sagents.v2.runtime.execution.scheduler.provider import Scheduler
    from sagents.v2.runtime.session.contracts import SessionStore
    from sagents.v2.sagent import RecoveryAgent as RecoveryAgentPort

from sagents.v2.model.provider import ModelProvider

import asyncio
from contextvars import ContextVar
from types import SimpleNamespace

import pytest

from sagents.v2.contracts.principals import (
    ActorRef,
    PrincipalType,
    RequestContext,
)
from sagents.v2.contracts.run_state import RunState, SessionConcurrencyMode
from sagents.v2.contracts.commands import RunConfig, InputItem, StartRun
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo
from sagents.v2.contracts.items import TextBlock
from sagents.v2.runtime import HarnessRuntime
from sagents.v2.runtime.execution.dispatcher import LocalWorkerDispatcher
from sagents.v2.runtime.execution.scheduler import (
    FilesystemScheduler,
    InMemoryScheduler,
    WorkItem,
)
from sagents.v2.contracts.common import utc_now
from sagents.v2.runtime.session import (
    EphemeralSessionStore,
    FilesystemSessionStore,
    LeaseFencedSessionStore,
)
from sagents.v2.sagent import SAgent


CONTEXT = RequestContext(
    actor=ActorRef(principal_id="worker", principal_type=PrincipalType.WORKER)
)


class FakeAgent:
    def __init__(self, *, delay: float = 0.0) -> None:
        self.delay = delay
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.scope_active: ContextVar[bool] | None = None

    def _ensure_execution(self, run_id, context, *, resume):
        del run_id, context, resume

        async def execute():
            try:
                self.started.set()
                if self.scope_active is not None:
                    assert self.scope_active.get() is True
                await asyncio.sleep(self.delay)
                return SimpleNamespace(state=RunState.COMPLETED)
            finally:
                self.cancelled.set()

        return asyncio.create_task(execute())

    async def _fail_driver_crash(self, run_id, error, context):
        del run_id, error, context
        return SimpleNamespace(state=RunState.FAILED)


class CountingScheduler(InMemoryScheduler):
    def __init__(self):
        super().__init__()
        self.claim_calls = 0
        self.successful_claims = 0
        self.quota_requeues = 0

    async def claim(self, *args, **kwargs):
        self.claim_calls += 1
        lease = await super().claim(*args, **kwargs)
        if lease is not None:
            self.successful_claims += 1
        return lease

    async def release(self, lease, reason, *, requeue=False):
        if requeue:
            self.quota_requeues += 1
        await super().release(lease, reason, requeue=requeue)


class PausingSubmitScheduler(InMemoryScheduler):
    def __init__(self):
        super().__init__()
        self.submit_entered = asyncio.Event()
        self.allow_submit = asyncio.Event()

    async def submit(self, work):
        self.submit_entered.set()
        await self.allow_submit.wait()
        return await super().submit(work)


class ConcurrentSubmitScheduler(InMemoryScheduler):
    def __init__(self, expected: int):
        super().__init__()
        self.expected = expected
        self.active = 0
        self.peak = 0
        self.all_entered = asyncio.Event()
        self.allow_submit = asyncio.Event()

    async def submit(self, work):
        self.active += 1
        self.peak = max(self.peak, self.active)
        if self.active == self.expected:
            self.all_entered.set()
        try:
            await self.allow_submit.wait()
            return await super().submit(work)
        finally:
            self.active -= 1


class RecoveryAgent(FakeAgent):
    def __init__(self, runtime: HarnessRuntime) -> None:
        super().__init__()
        self.runtime = runtime
        self.executions: list[tuple[str, bool]] = []

    def _ensure_execution(self, run_id, context, *, resume):
        async def execute():
            self.executions.append((run_id, resume))
            current = await self.runtime.get_run(run_id)
            return await self.runtime.fail_run(
                run_id=run_id,
                expected_revision=current.revision,
                error=RuntimeErrorInfo(
                    code="test.recovered_execution",
                    category=ErrorCategory.INTERNAL,
                    message="recovered execution reached the driver",
                ),
                context=context,
                idempotency_key=f"test-recovered:{run_id}",
            )

        return asyncio.create_task(execute())


def start_command(idempotency_key: str) -> StartRun:
    return StartRun(
        agent_id="agent",
        input=(InputItem(role="user", content=(TextBlock(text="work"),)),),
        resolved_spec_hash="sha256:test",
        idempotency_key=idempotency_key,
    )


async def wait_for_terminal(runtime: HarnessRuntime, run_id: str):
    async with asyncio.timeout(2):
        while True:
            snapshot = await runtime.get_run(run_id)
            if snapshot.state in {RunState.FAILED, RunState.COMPLETED}:
                return snapshot
            await asyncio.sleep(0.01)


async def persist_dispatch_work(root, handle, *, resume: bool = False) -> None:
    scheduler = FilesystemScheduler(root)
    await scheduler.submit(
        WorkItem(
            work_id=f"work-{handle.run_id}",
            run_id=handle.run_id,
            available_at=utc_now(),
            idempotency_key=f"dispatch:{handle.run_id}",
            payload={
                "resume": resume,
                "request_context": CONTEXT.model_dump(mode="json"),
            },
        )
    )
    await scheduler.close()


@pytest.mark.asyncio
async def test_execution_survives_lease_renewal_and_worker_remains_available():
    scheduler = InMemoryScheduler()
    dispatcher = LocalWorkerDispatcher(
        scheduler,
        max_concurrent_runs=1,
        lease_seconds=0.3,
    )
    agent = FakeAgent(delay=0.4)
    first = await dispatcher.submit(
        cast('RecoveryAgentPort', agent),
        cast('RunHandle | RunSnapshot', SimpleNamespace(run_id="run-1", run_revision=0)),
        CONTEXT,
    )
    assert (await asyncio.wait_for(first, timeout=2)).state == RunState.COMPLETED

    second = await dispatcher.submit(
        cast('RecoveryAgentPort', agent),
        cast('RunHandle | RunSnapshot', SimpleNamespace(run_id="run-2", run_revision=0)),
        CONTEXT,
    )
    assert (await asyncio.wait_for(second, timeout=2)).state == RunState.COMPLETED
    assert len(dispatcher._workers) == 1
    assert not dispatcher._workers[0].done()
    await dispatcher.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_location", ["claim", "recovery_scan"])
async def test_dispatcher_resumes_after_redis_transport_failure(monkeypatch, failure_location):
    from fakeredis.aioredis import FakeRedis
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import TimeoutError as RedisTimeoutError

    from sagents.v2.runtime.execution.scheduler.plugins.redis_distributed import RedisDistributedScheduler

    scheduler = RedisDistributedScheduler(redis_url="redis://unused", max_concurrent_runs=1)
    redis = FakeRedis(decode_responses=True)
    scheduler._redis = redis
    agent = FakeAgent()
    redis_failed = asyncio.Event()
    redis_available = asyncio.Event()
    redis_time = redis.time

    async def time_with_outage():
        if failure_location == "claim" and not redis_available.is_set():
            redis_failed.set()
            raise RedisTimeoutError("Timeout reading from socket")
        return await redis_time()

    async def list_dispatchable_runs():
        if failure_location == "recovery_scan" and not redis_available.is_set():
            redis_failed.set()
            raise RedisConnectionError("connection unavailable")
        return ()

    monkeypatch.setattr(redis, "time", time_with_outage)
    agent.runtime = SimpleNamespace(
        session_store=SimpleNamespace(list_dispatchable_runs=list_dispatchable_runs)
    )
    dispatcher = LocalWorkerDispatcher(scheduler, max_concurrent_runs=1, distributed_claims=True)
    dispatcher.attach_recovery_agent(cast('RecoveryAgentPort', agent))
    try:
        await dispatcher.start(recover=False)
        worker, = dispatcher._workers
        async with asyncio.timeout(2):
            await redis_failed.wait()
            while dispatcher.ready:
                await asyncio.sleep(0.01)
        assert not worker.done()

        redis_available.set()
        result = await dispatcher.submit(
            cast('RecoveryAgentPort', agent),
            cast('RunHandle | RunSnapshot', SimpleNamespace(run_id="after-redis-outage", run_revision=0)),
            CONTEXT,
        )
        assert (await asyncio.wait_for(result, timeout=2)).state == RunState.COMPLETED
        async with asyncio.timeout(2):
            while not dispatcher.ready:
                await asyncio.sleep(0.01)
        assert dispatcher._workers == [worker]
    finally:
        await dispatcher.close()
        await scheduler.close()


@pytest.mark.asyncio
async def test_tenant_quota_does_not_claim_and_requeue_in_a_spin_loop():
    scheduler = CountingScheduler()
    dispatcher = LocalWorkerDispatcher(
        cast('Scheduler', scheduler),
        max_concurrent_runs=4,
        max_concurrent_runs_per_tenant=1,
    )
    agent = FakeAgent(delay=0.05)
    results = [
        await dispatcher.submit(
            cast('RecoveryAgentPort', agent),
            cast('RunHandle | RunSnapshot', SimpleNamespace(run_id=f"quota-run-{index}", run_revision=0)),
            CONTEXT,
        )
        for index in range(4)
    ]

    await asyncio.wait_for(asyncio.gather(*results), timeout=2)
    assert scheduler.successful_claims == 4
    assert scheduler.quota_requeues == 0
    assert scheduler.claim_calls <= 8
    await dispatcher.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("distributed_claims", "capacity"), [(False, 8), (True, 100)])
async def test_dispatcher_runs_many_conversations_at_configured_parallelism(distributed_claims, capacity):
    class ClaimTrackingScheduler(InMemoryScheduler):
        active_claims = 0
        peak_claims = 0

        async def claim(self, *args, **kwargs):
            self.active_claims += 1
            self.peak_claims = max(self.peak_claims, self.active_claims)
            try:
                await asyncio.sleep(0)
                return await super().claim(*args, **kwargs)
            finally:
                self.active_claims -= 1

    scheduler = ClaimTrackingScheduler()
    dispatcher = LocalWorkerDispatcher(
        scheduler,
        max_concurrent_runs=capacity,
        max_concurrent_runs_per_tenant=capacity,
        distributed_claims=distributed_claims,
    )

    class PeakAgent(FakeAgent):
        def __init__(self):
            super().__init__()
            self.active = 0
            self.peak = 0
            self.capacity_reached = asyncio.Event()
            self.release = asyncio.Event()

        def _ensure_execution(self, run_id, context, *, resume):
            del run_id, context, resume

            async def execute():
                self.active += 1
                self.peak = max(self.peak, self.active)
                if self.active == capacity:
                    self.capacity_reached.set()
                try:
                    await self.release.wait()
                    return SimpleNamespace(state=RunState.COMPLETED)
                finally:
                    self.active -= 1

            return asyncio.create_task(execute())

    agent = PeakAgent()
    try:
        results = await asyncio.gather(
            *(
                dispatcher.submit(
                    cast('RecoveryAgentPort', agent),
                    cast('RunHandle | RunSnapshot', SimpleNamespace(run_id=f"parallel-run-{index}", run_revision=0)),
                    CONTEXT,
                )
                for index in range(101)
            )
        )
        await asyncio.wait_for(agent.capacity_reached.wait(), timeout=1)
        assert agent.peak == capacity
        agent.release.set()
        snapshots = await asyncio.wait_for(asyncio.gather(*results), timeout=3)
        assert len(snapshots) == 101
        assert all(snapshot.state == RunState.COMPLETED for snapshot in snapshots)
        if distributed_claims:
            assert scheduler.peak_claims == 1
    finally:
        await dispatcher.close()


@pytest.mark.asyncio
async def test_close_waits_for_inflight_submission_without_stranding_result():
    scheduler = PausingSubmitScheduler()
    dispatcher = LocalWorkerDispatcher(scheduler, max_concurrent_runs=1)
    agent = FakeAgent(delay=60)
    submitting = asyncio.create_task(
        dispatcher.submit(
            cast('RecoveryAgentPort', agent),
            cast('RunHandle | RunSnapshot', SimpleNamespace(run_id="run-submit-close-race", run_revision=0)),
            CONTEXT,
        )
    )
    await asyncio.wait_for(scheduler.submit_entered.wait(), timeout=1)

    closing = asyncio.create_task(dispatcher.close())
    await asyncio.sleep(0)
    assert not closing.done()
    scheduler.allow_submit.set()

    result = await asyncio.wait_for(submitting, timeout=1)
    await asyncio.wait_for(closing, timeout=2)
    assert (await asyncio.wait_for(result, timeout=1)).state == RunState.FAILED


@pytest.mark.asyncio
async def test_scheduler_submissions_are_not_serialized_by_dispatcher_lifecycle():
    scheduler = ConcurrentSubmitScheduler(expected=8)
    dispatcher = LocalWorkerDispatcher(
        scheduler,
        max_concurrent_runs=8,
        max_concurrent_runs_per_tenant=8,
    )
    agent = FakeAgent()
    submissions = [
        asyncio.create_task(
            dispatcher.submit(
                cast('RecoveryAgentPort', agent),
                cast('RunHandle | RunSnapshot', SimpleNamespace(run_id=f"concurrent-submit-{index}", run_revision=0)),
                CONTEXT,
            )
        )
        for index in range(8)
    ]

    await asyncio.wait_for(scheduler.all_entered.wait(), timeout=1)
    assert scheduler.peak == 8
    scheduler.allow_submit.set()
    results = await asyncio.gather(*submissions)
    await asyncio.wait_for(asyncio.gather(*results), timeout=2)
    await dispatcher.close()


@pytest.mark.asyncio
async def test_second_resume_uses_the_new_run_revision():
    scheduler = InMemoryScheduler()
    dispatcher = LocalWorkerDispatcher(scheduler, max_concurrent_runs=1)
    agent = FakeAgent()
    first = await dispatcher.submit(
        cast('RecoveryAgentPort', agent),
        cast('RunHandle | RunSnapshot', SimpleNamespace(run_id="run-resume", revision=2)),
        CONTEXT,
        resume=True,
    )
    await asyncio.wait_for(first, timeout=1)
    second = await dispatcher.submit(
        cast('RecoveryAgentPort', agent),
        cast('RunHandle | RunSnapshot', SimpleNamespace(run_id="run-resume", revision=4)),
        CONTEXT,
        resume=True,
    )
    await asyncio.wait_for(second, timeout=1)
    await dispatcher.close()


@pytest.mark.asyncio
async def test_close_cancels_execution_before_requeueing_work():
    scheduler = InMemoryScheduler()
    dispatcher = LocalWorkerDispatcher(scheduler, max_concurrent_runs=1)
    agent = FakeAgent(delay=60)
    result = await dispatcher.submit(
        cast('RecoveryAgentPort', agent),
        cast('RunHandle | RunSnapshot', SimpleNamespace(run_id="run-close", run_revision=0)),
        CONTEXT,
    )
    await asyncio.wait_for(agent.started.wait(), timeout=1)
    await dispatcher.close()
    assert agent.cancelled.is_set()
    assert (await result).state == RunState.FAILED
    assert (
        await scheduler.claim(
            "replacement", lease_duration=dispatcher.lease_duration, wait_timeout=0
        )
        is None
    )


@pytest.mark.asyncio
async def test_shutdown_failure_recording_error_still_completes_result_future():
    scheduler = InMemoryScheduler()
    dispatcher = LocalWorkerDispatcher(scheduler, max_concurrent_runs=1)

    class UnavailableStoreAgent(FakeAgent):
        async def _fail_driver_crash(self, run_id, error, context):
            del run_id, error, context
            raise OSError("store unavailable")

    agent = UnavailableStoreAgent(delay=60)
    result = await dispatcher.submit(
        cast('RecoveryAgentPort', agent),
        cast('RunHandle | RunSnapshot', SimpleNamespace(run_id="run-close-store-failure", run_revision=0)),
        CONTEXT,
    )
    await asyncio.wait_for(agent.started.wait(), timeout=1)

    await dispatcher.close()

    with pytest.raises(OSError, match="store unavailable"):
        await asyncio.wait_for(result, timeout=1)
    assert dispatcher._requests == {}


@pytest.mark.asyncio
async def test_execution_task_inherits_the_worker_lease_scope():
    scheduler = InMemoryScheduler()
    active = ContextVar("active-test-lease", default=False)

    class Scope:
        async def __aenter__(self):
            self.token = active.set(True)

        async def __aexit__(self, exc_type, exc, traceback):
            active.reset(self.token)

    dispatcher = LocalWorkerDispatcher(
        scheduler,
        max_concurrent_runs=1,
        lease_scope_factory=lambda lease: Scope(),
    )
    agent = FakeAgent()
    agent.scope_active = active
    result = await dispatcher.submit(
        cast('RecoveryAgentPort', agent),
        cast('RunHandle | RunSnapshot', SimpleNamespace(run_id="run-fenced", run_revision=0)),
        CONTEXT,
    )
    await asyncio.wait_for(result, timeout=1)
    await dispatcher.close()


@pytest.mark.asyncio
async def test_shutdown_records_a_typed_terminal_failure_instead_of_requeueing():
    scheduler = InMemoryScheduler()
    store = EphemeralSessionStore()
    fenced = LeaseFencedSessionStore(store, scheduler)
    control_runtime = HarnessRuntime(cast('SessionStore', fenced))
    started = asyncio.Event()
    closed = asyncio.Event()

    class SlowDriver:
        async def execute(self, run_id, context):
            started.set()
            await asyncio.Event().wait()

        async def resume(self, run_id, context):
            return await self.execute(run_id, context)

        async def close(self):
            closed.set()

    driver = SlowDriver()
    agent = SAgent._from_composition(runtime=control_runtime, driver_factory=lambda run_id: driver)
    dispatcher = LocalWorkerDispatcher(
        scheduler,
        max_concurrent_runs=1,
        lease_scope_factory=fenced.lease_scope, preserve_runs_on_shutdown=False,
    )
    agent.attach_dispatcher(dispatcher)
    stream = await agent.run_stream(
        StartRun(
            agent_id="agent",
            input=(InputItem(role="user", content=(TextBlock(text="work"),)),),
            resolved_spec_hash="sha256:test",
            idempotency_key="shutdown-run",
        ),
        CONTEXT,
    )
    await asyncio.wait_for(started.wait(), timeout=1)

    await dispatcher.close()

    result = await stream.wait()
    assert result.state == RunState.FAILED
    terminal = await control_runtime.get_run_result(result.run_id)
    assert terminal.error is not None
    assert terminal.error.code == "scheduler.worker_shutdown"
    assert closed.is_set()
    await agent.close()
    await scheduler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["cancel", "recovery_failed", "stalled_renewal", "store_disconnect"])
async def test_cancelled_execution_recovers_started_tool_instead_of_worker_shutdown(fault, monkeypatch):
    from sagents.v2.agent.engine import AgentLoopEngine
    from sagents.v2.agent.policy.plugins.tool_policy import DefaultToolPolicy
    from sagents.v2.agent.policy.tool_policy import ApprovalStrategy
    from sagents.v2.contracts.items import UsageSummary
    from sagents.v2.model.contracts import (
        ModelEventKind,
        ModelResponse,
        ModelStreamEvent,
        ModelToolCall,
    )
    from sagents.v2.testing.plugins.scripted_model import (
        ScriptedModelProvider,
        ScriptedModelStep,
    )
    from sagents.v2.tool.contracts import SideEffectLevel, ToolDefinition
    from sagents.v2.tool.plugins.ephemeral import (
        InMemoryToolCatalog,
        InMemoryToolExecutor,
    )

    dispatched = asyncio.Event()
    writes = []
    recovery_calls = []

    async def hang(call, context):
        writes.append(call.tool_call_id)
        dispatched.set()
        await asyncio.Event().wait()

    write_tool = ToolDefinition(
        name="write_value",
        description="write a value",
        input_schema={
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
            "additionalProperties": False,
        },
        side_effect_level=SideEffectLevel.WRITE,
    )
    scheduler = InMemoryScheduler()
    if fault == "stalled_renewal":
        renew = scheduler.renew

        async def lose_first_heartbeat(lease, **kwargs):
            if lease.work.attempt == 1:
                await asyncio.Event().wait()
            return await renew(lease, **kwargs)

        monkeypatch.setattr(scheduler, "renew", lose_first_heartbeat)
    store = EphemeralSessionStore()
    fenced = LeaseFencedSessionStore(store, scheduler)
    runtime = HarnessRuntime(cast('SessionStore', fenced))
    loop = AgentLoopEngine(
        runtime=runtime,
        model=cast(ModelProvider, ScriptedModelProvider(
            (
                ScriptedModelStep(
                    events=(
                        ModelStreamEvent(
                            kind=ModelEventKind.COMPLETED,
                            response=ModelResponse(
                                response_id="response_1",
                                text="",
                                tool_calls=(
                                    ModelToolCall(
                                        tool_call_id="call_1",
                                        name=write_tool.name,
                                        arguments={"key": "answer"},
                                    ),
                                ),
                                finish_reason="tool_calls",
                                usage=UsageSummary(input_tokens=5, output_tokens=2),
                            ),
                        ),
                    )
                ),
            )
        )),
        tool_catalog=InMemoryToolCatalog((write_tool,)),
        tool_executor=InMemoryToolExecutor(
            {write_tool.name: write_tool}, cast(Mapping[str, ToolHandler], {write_tool.name: hang})
        ),
        tool_policy=DefaultToolPolicy(approval_strategy=ApprovalStrategy.AUTO_APPROVE),
        expected_resolved_spec_hash="sha256:test",
    )

    class LoopDriver:
        async def execute(self, run_id, context):
            return await loop.execute(run_id, context)

        async def resume(self, run_id, context):
            return await loop.resume(run_id, context)

        async def recover_interrupted(self, run_id, context):
            recovery_calls.append(run_id)
            if fault == "store_disconnect" and len(recovery_calls) == 1:
                raise ConnectionResetError("lost storage while reconciling the tool")
            if fault == "recovery_failed":
                raise RuntimeError("recovery interrupted before tool reconciliation")
            return await loop.recover_interrupted(run_id, context)

        async def close(self):
            return None

    dispatcher = LocalWorkerDispatcher(
        scheduler,
        max_concurrent_runs=1,
        lease_scope_factory=fenced.lease_scope,
        lease_seconds=0.4 if fault == "stalled_renewal" else 30,
        distributed_claims=fault == "store_disconnect",
    )
    agent = SAgent._from_composition(runtime=runtime, driver_factory=lambda run_id: LoopDriver())
    agent.attach_dispatcher(dispatcher)
    stream = await agent.run_stream(
        StartRun(
            agent_id="agent",
            input=(InputItem(role="user", content=(TextBlock(text="work"),)),),
            resolved_spec_hash="sha256:test",
            idempotency_key="live-cancel-run",
            config=RunConfig(autonomous_error_recovery=False),
        ),
        CONTEXT,
    )
    await asyncio.wait_for(dispatched.wait(), timeout=1)

    if fault != "stalled_renewal":
        agent._tasks[stream.handle.run_id].cancel()
    result = await asyncio.wait_for(stream.wait(), timeout=2)

    events = await runtime.session_store.read_events(result.run_id)
    if fault == "store_disconnect":
        assert len(recovery_calls) == 2
    assert len(writes) == 1
    assert sum(event.type == "tool.call.started" for event in events) == 1
    if fault == "recovery_failed":
        assert result.state == RunState.FAILED
        failed = await runtime.get_run_result(result.run_id)
        assert failed.error is not None
        assert failed.error.code == "execution.barrier_recovery_failed"
        assert failed.error.category == ErrorCategory.UNCERTAIN_SIDE_EFFECT
    else:
        assert result.state == RunState.SUSPENDED
        assert any(event.type == "tool.call.unknown" for event in events)
        assert any(event.type == "run.suspended" for event in events)
    assert dispatcher._workers
    assert all(not worker.done() for worker in dispatcher._workers)
    await dispatcher.close()
    await agent.close()
    await scheduler.close()


@pytest.mark.asyncio
async def test_dispatcher_restores_queued_work_after_process_restart(tmp_path):
    runtime = HarnessRuntime(cast('SessionStore', EphemeralSessionStore()))
    handle = await runtime.start_run(start_command("recover-queued"), CONTEXT)
    await persist_dispatch_work(tmp_path, handle)

    scheduler = FilesystemScheduler(tmp_path)
    agent = RecoveryAgent(runtime)
    dispatcher = LocalWorkerDispatcher(scheduler, max_concurrent_runs=1)
    dispatcher.attach_recovery_agent(cast('RecoveryAgentPort', agent))
    await dispatcher.start()

    snapshot = await wait_for_terminal(runtime, handle.run_id)
    assert snapshot.state == RunState.FAILED
    assert agent.executions == [(handle.run_id, False)]
    assert await scheduler.pending_count() == 0
    await dispatcher.close()


@pytest.mark.asyncio
async def test_dispatcher_rebuilds_missing_scheduler_work_from_durable_run(tmp_path):
    store_path = tmp_path / "sessions"
    first_store = FilesystemSessionStore(store_path)
    first_runtime = HarnessRuntime(cast('SessionStore', first_store))
    handle = await first_runtime.start_run(
        start_command("recover-missing-scheduler-work"), CONTEXT
    )
    await first_store.close()

    restored_store = FilesystemSessionStore(store_path)
    restored_runtime = HarnessRuntime(cast('SessionStore', restored_store))
    scheduler = InMemoryScheduler()
    agent = RecoveryAgent(restored_runtime)
    dispatcher = LocalWorkerDispatcher(scheduler, max_concurrent_runs=1)
    dispatcher.attach_recovery_agent(cast('RecoveryAgentPort', agent))
    await dispatcher.start()

    snapshot = await wait_for_terminal(restored_runtime, handle.run_id)
    assert snapshot.state == RunState.FAILED
    assert agent.executions == [(handle.run_id, False)]
    await dispatcher.close()
    await restored_store.close()


@pytest.mark.asyncio
async def test_dispatcher_does_not_replay_uncheckpointed_running_work(tmp_path):
    runtime = HarnessRuntime(cast('SessionStore', EphemeralSessionStore()))
    handle = await runtime.start_run(start_command("recover-running"), CONTEXT)
    running = await runtime.start_execution(
        run_id=handle.run_id,
        expected_revision=handle.run_revision,
        context=CONTEXT,
        idempotency_key="recover-running:start",
    )
    assert running.state == RunState.RUNNING
    await persist_dispatch_work(tmp_path, handle)

    scheduler = FilesystemScheduler(tmp_path)
    agent = RecoveryAgent(runtime)
    dispatcher = LocalWorkerDispatcher(scheduler, max_concurrent_runs=1)
    dispatcher.attach_recovery_agent(cast('RecoveryAgentPort', agent))
    await dispatcher.start()

    snapshot = await wait_for_terminal(runtime, handle.run_id)
    result = await runtime.get_run_result(handle.run_id)
    assert snapshot.state == RunState.FAILED
    assert result.error is not None
    assert result.error.code == "execution.worker_restarted"
    assert agent.executions == []
    assert await scheduler.pending_count() == 0
    await dispatcher.close()


@pytest.mark.asyncio
async def test_recovery_fails_active_inline_child_with_parent_worker(tmp_path):
    runtime = HarnessRuntime(cast('SessionStore', EphemeralSessionStore()))
    parent = await runtime.start_run(start_command("recover-tree-parent"), CONTEXT)
    parent_running = await runtime.start_execution(
        run_id=parent.run_id,
        expected_revision=parent.run_revision,
        context=CONTEXT,
        idempotency_key="recover-tree-parent:start",
    )
    child = await runtime.start_run(
        StartRun(
            session_id=parent.session_id,
            agent_id="child-agent",
            input=(InputItem(role="user", content=(TextBlock(text="child work"),)),),
            session_concurrency_mode=SessionConcurrencyMode.FORK,
            resolved_spec_hash="sha256:test",
            idempotency_key="recover-tree-child",
            parent_run_id=parent.run_id,
        ),
        CONTEXT,
    )
    await runtime.start_execution(
        run_id=child.run_id,
        expected_revision=child.run_revision,
        context=CONTEXT,
        idempotency_key="recover-tree-child:start",
    )
    await persist_dispatch_work(tmp_path, parent)

    scheduler = FilesystemScheduler(tmp_path)
    dispatcher = LocalWorkerDispatcher(scheduler, max_concurrent_runs=1)
    dispatcher.attach_recovery_agent(cast('RecoveryAgentPort', RecoveryAgent(runtime)))
    await dispatcher.start()

    await wait_for_terminal(runtime, parent_running.run_id)
    child_result = await runtime.get_run_result(child.run_id)
    assert child_result.outcome == RunState.FAILED
    assert child_result.error is not None
    assert child_result.error.code == "execution.parent_worker_restarted"
    await dispatcher.close()


@pytest.mark.asyncio
async def test_recovery_stops_when_lease_renewal_fails():
    recovering = asyncio.Event()
    renewal_failed = asyncio.Event()
    recovery_cancelled = asyncio.Event()

    class Scheduler(InMemoryScheduler):
        async def renew(self, lease, **kwargs):
            await recovering.wait()
            renewal_failed.set()
            raise RuntimeError("lease lost during recovery")

    class Agent(FakeAgent):
        def _ensure_execution(self, *args, **kwargs):
            async def cancelled():
                raise asyncio.CancelledError()

            return asyncio.create_task(cancelled())

        async def recover_interrupted_run(self, run_id, context):
            recovering.set()
            try:
                await asyncio.Event().wait()
            finally:
                recovery_cancelled.set()

    scheduler = Scheduler()
    dispatcher = LocalWorkerDispatcher(
        scheduler, max_concurrent_runs=1, lease_seconds=0.15
    )
    result = await dispatcher.submit(
        cast('RecoveryAgentPort', Agent()), cast('RunHandle | RunSnapshot', SimpleNamespace(run_id="run-1", run_revision=0)), CONTEXT
    )
    try:
        await asyncio.wait_for(renewal_failed.wait(), 1)
        await asyncio.wait_for(recovery_cancelled.wait(), 1)
        with pytest.raises(RuntimeError, match="lease lost during recovery"):
            await asyncio.wait_for(result, 1)
        assert all(not worker.done() for worker in dispatcher._workers)
    finally:
        await dispatcher.close()
        await scheduler.close()
        if result.done() and not result.cancelled():
            result.exception()


@pytest.mark.asyncio
async def test_close_during_recovery_records_shutdown():
    recovering = asyncio.Event()
    scheduler = InMemoryScheduler()
    fenced = LeaseFencedSessionStore(EphemeralSessionStore(), scheduler)
    runtime = HarnessRuntime(cast('SessionStore', fenced))

    class Driver:
        async def execute(self, run_id, context):
            raise asyncio.CancelledError()

        async def recover_interrupted(self, run_id, context):
            recovering.set()
            await asyncio.Event().wait()

        async def close(self):
            pass

    agent = SAgent._from_composition(runtime=runtime, driver_factory=lambda run_id: Driver())
    dispatcher = LocalWorkerDispatcher(
        scheduler, max_concurrent_runs=1, lease_scope_factory=fenced.lease_scope, preserve_runs_on_shutdown=False
    )
    agent.attach_dispatcher(dispatcher)
    stream = await agent.run_stream(start_command("close-during-recovery"), CONTEXT)
    await asyncio.wait_for(recovering.wait(), 1)
    await dispatcher.close()
    result = await asyncio.wait_for(stream.wait(), 1)
    assert result.state == RunState.FAILED
    terminal = await runtime.get_run_result(result.run_id)
    assert cast(RuntimeErrorInfo, terminal.error).code == "scheduler.worker_shutdown"
    assert not dispatcher._requests
    assert (
        await scheduler.claim(
            "replacement", lease_duration=dispatcher.lease_duration, wait_timeout=0
        )
        is None
    )
    await agent.close()
    await scheduler.close()


@pytest.mark.asyncio
async def test_reconciliation_restores_original_queued_run_once_after_workers_start():
    runtime = HarnessRuntime(cast("SessionStore", EphemeralSessionStore()))
    scheduler = InMemoryScheduler()
    agent = RecoveryAgent(runtime)
    workers = [
        LocalWorkerDispatcher(scheduler, max_concurrent_runs=1, recovery_interval_seconds=0.02)
        for _ in range(2)
    ]
    try:
        for dispatcher in workers:
            dispatcher.attach_recovery_agent(cast("RecoveryAgentPort", agent))
            await dispatcher.start()
        # Model a crash between durable admission and submitting scheduler work.
        handle = await runtime.start_run(start_command("orphan-after-start"), CONTEXT)
        snapshot = await wait_for_terminal(runtime, handle.run_id)
        assert snapshot.run_id == handle.run_id
        await asyncio.gather(*(dispatcher.refresh_recovery() for dispatcher in workers))
        assert agent.executions == [(handle.run_id, False)]
    finally:
        await asyncio.gather(*(dispatcher.close() for dispatcher in workers))
        await scheduler.close()
