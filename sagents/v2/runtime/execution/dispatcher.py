# pyright: strict
"""Single-process worker dispatcher backed by the Scheduler lease contract."""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass
from datetime import datetime, timedelta
from collections.abc import Awaitable, Callable
from typing import Any, TYPE_CHECKING
from contextlib import AbstractAsyncContextManager
from types import TracebackType

from sagents.v2.runtime.contracts import RuntimePort
from sagents.v2.runtime.execution.scheduler.retry import (
    infrastructure_failure, retry_delay, scheduler_retry_reason,
)
from sagents.v2.runtime.session.contracts import DispatchableRun, SessionStore

if TYPE_CHECKING:
    from sagents.v2.sagent import RecoveryAgent
    from sagents.v2.runtime.execution.scheduler.plugins.ephemeral import SchedulerQuotaGroup

from sagents.v2.contracts.commands import CancelRun
from sagents.v2.contracts.principals import RequestContext
from sagents.v2.contracts.run_state import (
    RunHandle,
    RunSnapshot,
    RunState,
    TERMINAL_RUN_STATES,
)
from sagents.v2.contracts.common import utc_now
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.contracts.events import ToolEventData
from sagents.v2.runtime.execution.scheduler import (
    LeaseReleaseReason,
    SchedulerClaimPolicy,
    Scheduler,
    WorkItem,
    WorkerLease,
)
from sagents.v2.runtime.observability.logs import get_logger

from sagents.v2.runtime.execution.ownership import (
    ACTIVE_OWNERSHIP,
    ExecutionOwnership,
    is_lease_loss,
    revoke_ownership,
    require_execution_ownership,
)

DEFAULT_LEASE_SECONDS = 48 * 60 * 60


_LOGGER = get_logger(__name__)


@dataclass
class _DispatchRequest:
    agent: RecoveryAgent
    context: RequestContext
    resume: bool
    result: asyncio.Future[RunSnapshot]
    idempotency_key: str
    recovered: bool = False
    claimed: bool = False


@dataclass
class _CleanupRequest:
    operation: Callable[[], Awaitable[Any]]
    result: asyncio.Future[Any]
    claimed: bool = False


def _agent_method(agent: Any, public: str, private: str) -> Callable[..., Any]:
    method = getattr(agent, public, None)
    if method is None:
        method = getattr(agent, private)
    return method


class LocalWorkerDispatcher:
    """Drive accepted Runs under bounded, renewable Scheduler leases."""

    def __init__(
        self,
        scheduler: Scheduler,
        *,
        max_concurrent_runs: int = 8,
        max_concurrent_runs_per_tenant: int = 2,
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        lease_scope_factory: Callable[[WorkerLease], AbstractAsyncContextManager[object]] | None = None,
        preserve_runs_on_shutdown: bool = True,
        distributed_claims: bool = False,
        restore_revisions: Callable[[tuple[DispatchableRun, ...]], Awaitable[None]] | None = None,
        recovery_interval_seconds: float = 5.0,
    ) -> None:
        if max_concurrent_runs < 1 or max_concurrent_runs_per_tenant < 1:
            raise ValueError("dispatcher concurrency limits must be positive")
        if lease_seconds <= 0:
            raise ValueError("dispatcher lease_seconds must be positive")
        self.scheduler = scheduler
        self.max_concurrent_runs = max_concurrent_runs
        self.max_concurrent_runs_per_tenant = max_concurrent_runs_per_tenant
        self.lease_duration = timedelta(seconds=lease_seconds)
        self.lease_scope_factory = lease_scope_factory
        self.preserve_runs_on_shutdown = preserve_runs_on_shutdown
        self.distributed_claims = distributed_claims
        if recovery_interval_seconds <= 0:
            raise ValueError("dispatcher recovery interval must be positive")
        self._restore_revisions = restore_revisions
        self._recovery_interval_seconds = recovery_interval_seconds
        self._recovery_task: asyncio.Task[None] | None = None
        self._recovery_lock = asyncio.Lock()
        self._missing_queued: set[tuple[str, int]] = set()
        self._recovery_retrying = False
        self._supports_deferred_work = "available_at" in inspect.signature(scheduler.release).parameters
        self._requests: dict[str, _DispatchRequest] = {}
        self._run_gates: dict[str, tuple[asyncio.Lock, int]] = {}
        self._cleanup_requests: dict[str, _CleanupRequest] = {}
        self._workers: list[asyncio.Task[None]] = []
        # An idle worker reserves its own execution slot. Only one idle worker
        # polls a distributed queue at a time, including during claim retries.
        self._claim_slot = asyncio.Lock() if distributed_claims else _NullAsyncScope()
        self._claim_policy: SchedulerClaimPolicy | None = SchedulerClaimPolicy(
            max_active_per_tenant=max_concurrent_runs_per_tenant
        )
        self.recovery_filter: Callable[[RunSnapshot], bool] | None = None
        self._recovery_agent: RecoveryAgent | None = None
        self._lifecycle = asyncio.Condition()
        self._submissions_inflight = 0
        self._closed = False
        self._claim_error: Exception | None = None
        self._claim_retries: dict[int, tuple[int, str]] = {}
        self._renew_retries: set[str] = set()
        self._claim_recoveries = 0
        self._claim_failures = 0
        quota: SchedulerQuotaGroup | None = getattr(scheduler, "quota_group", None)
        if quota is not None and quota.live_concurrency is True:
            # The shared queue enforces the latest limit even for a claim
            # that began waiting before a capacity update.
            self._claim_policy = None
            self._apply_quota_concurrency(quota)
            quota.dispatchers.add(self)

    @property
    def ready(self) -> bool:
        return (
            not self._closed
            and self._claim_error is None
            and not self._claim_retries
            and not self._renew_retries
            and not self._recovery_retrying
            and any(not worker.done() for worker in self._workers)
        )

    def scheduler_health(self) -> dict[str, str | int | float]:
        """Safe for unauthenticated health checks. No exception text or Run identities."""
        if self._closed:
            state = "closed"
        elif self._claim_error is not None:
            state = "failed"
        elif self._claim_retries or self._renew_retries or self._recovery_retrying:
            state = "retrying"
        else:
            state = "ready" if self.ready else "stopped"
        attempt, reason = max(self._claim_retries.values(), default=(0, ""))
        return {
            "state": state,
            "claim_reason": reason,
            "claim_attempt": attempt,
            "retry_delay_seconds": retry_delay(attempt) if attempt else 0,
            "claim_failures": self._claim_failures,
            "claim_recoveries": self._claim_recoveries,
            "renew_retrying": len(self._renew_retries),
            "recovery_retrying": int(self._recovery_retrying),
            "workers": sum(not worker.done() for worker in self._workers),
        }

    def _apply_quota_concurrency(self, quota: SchedulerQuotaGroup) -> None:
        self.max_concurrent_runs = quota.max_active
        self.max_concurrent_runs_per_tenant = quota.max_per_tenant
        if self._workers and not self._closed and self._claim_error is None:
            self._fill_worker_pool()

    def _fill_worker_pool(self) -> None:
        for index in range(self.max_concurrent_runs):
            if index < len(self._workers) and not self._workers[index].done():
                continue
            worker = asyncio.create_task(self._worker(index), name=f"sage-worker:{index}")
            if index < len(self._workers):
                self._workers[index] = worker
            else:
                self._workers.append(worker)

    def attach_recovery_agent(self, agent: RecoveryAgent, *, replace: bool = False) -> None:
        """Bind the Application Agent used for interrupted and orphan WorkItems."""

        if (
            self._recovery_agent is not None
            and self._recovery_agent is not agent
            and not replace
        ):
            raise RuntimeError("dispatcher recovery Agent is already attached")
        self._recovery_agent = agent

    async def start(self, *, recover: bool = True) -> None:
        async with self._lifecycle:
            await self._start_locked(recover=recover)

    async def _start_locked(self, *, recover: bool) -> None:
        if self._closed:
            raise RuntimeError("local worker dispatcher is closed")
        if self._claim_error is not None:
            raise self._claim_error
        if recover:
            try:
                await self._restore_dispatchable_work()
            except Exception as exc:
                if self._recovery_agent is None or not (is_lease_loss(exc) or scheduler_retry_reason(exc)):
                    raise
                # Retry the full startup scan, including interrupted Runs.
                self._recovery_retrying = True
                _LOGGER.warning("scheduler.recovery.start_retry", "Initial recovery scan will retry",
                                error_type=type(exc).__name__)
        self._fill_worker_pool()
        if self._recovery_task is None and self._recovery_agent is not None:
            self._recovery_task = asyncio.create_task(
                self._reconcile_pending(
                    initial_delay=0.1 if self._recovery_retrying else (self._recovery_interval_seconds if recover else 0),
                    startup=self._recovery_retrying,
                ),
                name="sage-dispatch-recovery"
            )

    async def refresh_recovery(self) -> None:
        """Re-enqueue newly available revisions for a running dispatcher."""
        async with self._lifecycle:
            if not self._closed and any(not worker.done() for worker in self._workers):
                await self._restore_dispatchable_work()

    async def _reconcile_pending(self, *, initial_delay: float, startup: bool = False) -> None:
        # Recovery has its own task. A long Run on worker zero cannot prevent
        # reconciliation, and a failed scan cannot stop healthy workers.
        delay = initial_delay
        retry = 0.1
        while True:
            await asyncio.sleep(delay)
            try:
                await self._restore_dispatchable_work(
                    queued_only=not startup and not self.distributed_claims, reconcile=True,
                )
                startup = False
                agent = self._recovery_agent
                submit_delivery = getattr(agent, "submit_background_delivery", None)
                if agent is not None and callable(submit_delivery) and hasattr(agent.runtime.session_store, "list_background_delivery_sessions"):
                    from sagents.v2.agent.multi_agent.background import BackgroundTasks
                    await BackgroundTasks(agent.runtime).settle_deliveries(submit_delivery)
            except Exception as exc:
                self._recovery_retrying = True
                delay = min(retry, self._recovery_interval_seconds)
                retry = min(retry * 2, self._recovery_interval_seconds)
                _LOGGER.exception("scheduler.recovery.scan_failed", "Run recovery scan failed", exc)
            else:
                if self._recovery_retrying:
                    _LOGGER.info("scheduler.recovery.recovered", "Run reconciliation resumed")
                self._recovery_retrying = False
                delay = self._recovery_interval_seconds
                retry = 0.1

    async def _restore_dispatchable_work(self, *, queued_only: bool = False, reconcile: bool = False) -> None:
        """Rebuild missing Scheduler entries from authoritative Run intents."""
        async with self._recovery_lock:
            if self._closed or self._recovery_agent is None:
                return
            runtime = self._recovery_agent.runtime
            store = runtime.session_store
            reader = getattr(store, "list_dispatchable_runs", None)
            if reader is None:
                return
            intents = await reader()
            if self._restore_revisions is not None:
                await self._restore_revisions(intents)
            restore_queued = getattr(self.scheduler, "restore_queued", self.scheduler.submit)
            existing_reader = getattr(self.scheduler, "existing_work_ids", None)
            existing = await existing_reader() if existing_reader is not None and intents else ()
            previous_missing = self._missing_queued
            self._missing_queued = set()
            for intent in intents:
                run = intent.run
                if (queued_only and run.state != RunState.QUEUED) or f"work-{run.run_id}" in existing:
                    continue
                if self.recovery_filter is not None and not self.recovery_filter(run):
                    continue
                if reconcile and run.state == RunState.QUEUED:
                    # Live admission persists the Run before submitting its
                    # scheduler item. Only repair a gap that survived two
                    # scans, so a concurrent submit keeps its original driver.
                    # Explicit startup recovery can restore immediately.
                    identity = (run.run_id, run.revision)
                    self._missing_queued.add(identity)
                    if identity not in previous_missing:
                        continue
                try:
                    # The index selects candidates; only the current durable
                    # Run and its original request authorize a new work item.
                    current = await runtime.get_run(run.run_id)
                    if (current.session_id != run.session_id or current.state != run.state
                            or current.revision != run.revision or current.resolved_spec_hash != run.resolved_spec_hash):
                        continue
                    context = await store.get_run_context(run.run_id)
                    command = await store.get_start_command(run.run_id)
                    if context != intent.context or command.parent_run_id is not None:
                        _LOGGER.warning("scheduler.recovery.context_mismatch",
                            "Ignored inconsistent Run recovery intent", run_id=run.run_id)
                        continue
                    wake_at = (
                        await self._automatic_resume_at(store, run.run_id)
                        if run.state == RunState.RUNNING else None
                    )
                except (ValueError, TypeError, KeyError):
                    _LOGGER.warning("scheduler.recovery.run_unreadable",
                        "Isolated unreadable Run during recovery", run_id=run.run_id)
                    continue
                except SageV2Error as exc:
                    if (exc.info.code not in {"run.not_found", "run.header_not_found", "session.owner_unknown", "session.revision_conflict"}
                            and exc.info.category not in {ErrorCategory.CORRUPT_STATE, ErrorCategory.UNSUPPORTED_SCHEMA}):
                        raise
                    _LOGGER.warning("scheduler.recovery.run_unreadable",
                        "Isolated unreadable Run during recovery", run_id=run.run_id, error_code=exc.info.code)
                    continue
                try:
                    work = self._work_item(current, context, resume=current.state == RunState.RESUMING,
                                           background=command.background_of_run_id is not None)
                    if run.state == RunState.QUEUED:
                        if await restore_queued(work):
                            _LOGGER.info(
                                "scheduler.recovery.requeued", "Restored queued Run",
                                run_id=run.run_id, session_id=run.session_id,
                                revision=run.revision,
                            )
                        continue
                    if wake_at is not None:
                        work = work.model_copy(update={"available_at": wake_at})
                    await self.scheduler.submit(work)
                except SageV2Error as exc:
                    if exc.info.code in {"scheduler.work_id_conflict", "run.not_found"}:
                        continue
                    if exc.info.code == "scheduler.queue_full":
                        # Next scan starts from the oldest intent again.
                        break
                    raise

    async def submit(
        self,
        agent: RecoveryAgent,
        handle: RunHandle | RunSnapshot,
        context: RequestContext,
        *,
        resume: bool = False,
        background: bool = False,
    ) -> asyncio.Future[RunSnapshot]:
        while True:
            work = self._work_item(handle, context, resume=resume, background=background)
            predecessor = None
            async with self._lifecycle:
                await self._start_locked(recover=False)
                current = self._requests.get(handle.run_id)
                if current is not None:
                    if resume and current.idempotency_key == work.idempotency_key:
                        # Observers of this resume must not wait for their own
                        # generation to finish before receiving its Future.
                        return asyncio.shield(current.result)
                    if resume and current.claimed:
                        # A reply may be accepted while the previous suspended
                        # drive is still releasing resources and its lease.
                        # Wait for that generation, then schedule the durable
                        # RESUMING state instead of returning its old result.
                        predecessor = current.result
                    else:
                        return current.result
                else:
                    loop = asyncio.get_running_loop()
                    result: asyncio.Future[RunSnapshot] = loop.create_future()
                    request = _DispatchRequest(agent=agent, context=context,
                        resume=resume, result=result, idempotency_key=work.idempotency_key)
                    self._requests[handle.run_id] = request
                    self._submissions_inflight += 1
                    break
            try:
                await asyncio.shield(predecessor)
            except Exception:
                # Durable state decides whether the accepted resume survives a
                # predecessor cleanup failure. Never replay a tool here.
                pass
            handle = await agent.runtime.get_run(handle.run_id)
            if handle.state != RunState.RESUMING:
                result = asyncio.get_running_loop().create_future()
                result.set_result(handle)
                return result
        try:
            await self.scheduler.submit(work)
        except BaseException:
            async with self._lifecycle:
                self._discard_request(handle.run_id, request)
            raise
        finally:
            async with self._lifecycle:
                self._submissions_inflight -= 1
                self._lifecycle.notify_all()
        return result

    async def submit_cleanup(
        self,
        *,
        run_id: str,
        context: RequestContext,
        generation: int,
        attempt: int = 0,
        operation: Callable[[], Awaitable[Any]],
    ) -> asyncio.Future[Any]:
        """Run one resource cleanup under the same per-Run Scheduler fence."""

        async with self._lifecycle:
            await self._start_locked(recover=False)
            work_id = f"cleanup-{run_id}-{generation}-{attempt}"
            current = self._cleanup_requests.get(work_id)
            if current is not None:
                return current.result
            result = asyncio.get_running_loop().create_future()
            request = _CleanupRequest(
                operation=operation,
                result=result,
            )
            self._cleanup_requests[work_id] = request
            self._submissions_inflight += 1
        try:
            await self.scheduler.submit(
                WorkItem(
                    work_id=work_id,
                    run_id=run_id,
                    tenant_id=context.actor.tenant_id,
                    priority=-10,
                    available_at=utc_now(),
                    idempotency_key=(
                        f"sandbox-cleanup:{run_id}:{generation}:{attempt}"
                    ),
                    payload={"kind": "sandbox_cleanup", "generation": generation},
                )
            )
        except BaseException:
            async with self._lifecycle:
                if self._cleanup_requests.get(work_id) is request:
                    self._cleanup_requests.pop(work_id, None)
            raise
        finally:
            async with self._lifecycle:
                self._submissions_inflight -= 1
                self._lifecycle.notify_all()
        return result

    @staticmethod
    def _work_item(handle: RunHandle | RunSnapshot, context: RequestContext, *, resume: bool, revision: int | None = None, background: bool = False) -> WorkItem:
        if revision is None:
            revision = getattr(handle, "revision", None)
        if revision is None:
            revision = getattr(handle, "run_revision", 0)
        return WorkItem(
            work_id=f"work-{handle.run_id}",
            run_id=handle.run_id,
            tenant_id=context.actor.tenant_id,
            priority=-1 if background else 0,
            available_at=utc_now(),
            idempotency_key=(
                f"run:{handle.run_id}:{'resume' if resume else 'start'}:{revision}"
            ),
            payload={
                "resume": resume,
                "request_context": context.model_dump(mode="json"),
                **({"background_delegation": True} if background else {}),
            },
        )

    async def close(self) -> None:
        async with self._lifecycle:
            if self._closed:
                return
            self._closed = True
            while self._submissions_inflight:
                await self._lifecycle.wait()
            workers, self._workers = self._workers, []
            if self._recovery_task is not None:
                workers.append(self._recovery_task)
                self._recovery_task = None
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        for run_id, request in tuple(self._requests.items()):
            if not request.result.done():
                await self._finish_shutdown_request(run_id, request)
        self._requests.clear()
        for request in self._cleanup_requests.values():
            if not request.result.done():
                request.result.cancel()
        self._cleanup_requests.clear()

    async def _claim_next(self, index: int) -> WorkerLease | None:
        worker_id = f"local-{index}"
        attempt = 0
        while self._claim_error is None and index < self.max_concurrent_runs:
            try:
                if attempt:
                    # An empty poll may only read Redis. Confirm writes work
                    # before claiming, never between acquiring and using a lease.
                    probe = getattr(self.scheduler, "probe_writable", None)
                    if probe is not None:
                        await probe()
                lease = await self.scheduler.claim(
                    worker_id,
                    lease_duration=self.lease_duration,
                    policy=self._claim_policy,
                    wait_timeout=1.0,
                )
                if lease is None:
                    await self._settle_deferred_controls()
            except Exception as exc:
                # A Redis queue-update guard can expire before EXEC. At this
                # boundary no lease was returned. Restart the claim with a new
                # guard, never renew or reuse a rejected ownership token.
                reason = "claim_fence" if is_lease_loss(exc) else scheduler_retry_reason(exc)
                self._claim_failures += 1
                if not reason:
                    # A dead worker must not leave accepted callers waiting
                    # forever when the scheduler requires operator recovery.
                    self._claim_error = exc
                    self._claim_retries.clear()
                    for requests in (self._requests, self._cleanup_requests):
                        for key, request in tuple(requests.items()):
                            if request.claimed:
                                continue
                            if not request.result.done():
                                request.result.set_exception(exc)
                            requests.pop(key, None)
                    _LOGGER.exception(
                        "scheduler.claim.failed",
                        "scheduler claim failed permanently",
                        exc,
                    )
                    return None
                attempt += 1
                delay = retry_delay(attempt)
                self._claim_retries[index] = (attempt, reason)
                _LOGGER.warning(
                    "scheduler.claim.retry", "scheduler claim failed; retrying",
                    retry_delay_seconds=delay, attempt=attempt, reason=reason,
                    error_type=type(exc).__name__,
                )
                await asyncio.sleep(delay)
                continue
            if self._claim_retries.pop(index, None) and not self._claim_retries:
                self._claim_recoveries += 1
                _LOGGER.info("scheduler.claim.recovered", "Scheduler claims resumed", attempts=attempt)
            return lease
        self._claim_retries.pop(index, None)
        return None

    def _needs_fresh_lease(self, error: BaseException) -> bool:
        # Retry through durable Run recovery, never by replaying a driver call.
        return is_lease_loss(error) or (
            self.distributed_claims and infrastructure_failure(error) is not None
        )

    async def _worker(self, index: int) -> None:
        while self._claim_error is None and index < self.max_concurrent_runs:
            async with self._claim_slot:
                lease = await self._claim_next(index)
            if lease is None:
                continue
            cleanup = self._cleanup_requests.get(lease.work.work_id)
            if cleanup is not None:
                cleanup.claimed = True
                await self._execute_cleanup(lease, cleanup)
                continue
            request = self._requests.get(lease.work.run_id)
            if request is None:
                request = self._restore_request(lease)
                if request is None:
                    try:
                        await self._release_lease(
                            lease, LeaseReleaseReason.CANCELLED, requeue=False
                        )
                    except Exception as exc:
                        # No execution started. An unreleased orphan can expire,
                        # but must not take a worker out of the pool.
                        _LOGGER.exception(
                            "scheduler.orphan_release.failed",
                            "failed to release orphan work",
                            exc,
                            run_id=lease.work.run_id,
                        )
                    continue
                self._requests[lease.work.run_id] = request
            request.claimed = True
            if lease.work.attempt > 1:
                self._mark_recovered(request)
            ownership = ExecutionOwnership(
                run_id=lease.work.run_id, supports_deferred_work=self._supports_deferred_work,
            )
            ownership_token = ACTIVE_OWNERSHIP.set(ownership)
            renewer = asyncio.create_task(self._renew(lease))
            gate, users = self._run_gates.get(lease.work.run_id, (asyncio.Lock(), 0))
            self._run_gates[lease.work.run_id] = (gate, users + 1)
            gate_held = False
            requeued = False
            execution = None
            snapshot = None
            try:
                await gate.acquire()
                gate_held = True
                scope = (
                    self.lease_scope_factory(lease)
                    if self.lease_scope_factory is not None
                    else _NullAsyncScope()
                )
                # Old queue entries can outlive an unavailable Agent revision.
                # Release outside the fenced store scope; preserve the intent
                # and queue entry without entering that revision's driver.
                if request.recovered and self.recovery_filter is not None:
                    current = await request.agent.runtime.get_run(lease.work.run_id)
                    if current.state not in TERMINAL_RUN_STATES and not self.recovery_filter(current):
                        await self._release_lease(
                            lease, LeaseReleaseReason.DEFERRED,
                            requeue=True, available_at=utc_now() + timedelta(seconds=60),
                        )
                        requeued = True
                        self._discard_request(lease.work.run_id, request)
                        if not request.result.done():
                            request.result.set_result(current)
                        continue
                async with scope:
                    # A crash can happen after the checkpoint but before the
                    # lease is delayed. Honor the durable timestamp on takeover.
                    runtime = getattr(request.agent, "runtime", None)
                    if request.recovered and runtime is not None and self._supports_deferred_work:
                        wake_at = await self._automatic_resume_at(runtime.session_store, lease.work.run_id)
                        current = await runtime.get_run(lease.work.run_id)
                        if wake_at is not None and wake_at > utc_now() and current.state == RunState.RUNNING:
                            snapshot = current
                    if request.recovered and snapshot is None:
                        recovered = await request.agent.runtime.get_run(
                            lease.work.run_id
                        )
                        if (
                            recovered.state in TERMINAL_RUN_STATES
                            or recovered.state == RunState.SUSPENDED
                        ):
                            snapshot = recovered
                            execution = None
                        elif recovered.state in {
                            RunState.RUNNING,
                            RunState.SUSPEND_REQUESTED,
                        }:
                            recover_barrier = getattr(
                                request.agent, "recover_interrupted_run", None
                            ) or getattr(
                                request.agent, "_recover_interrupted_run", None
                            )
                            if recover_barrier is not None:
                                try:
                                    execution = asyncio.create_task(
                                        recover_barrier(
                                            recovered.run_id, request.context
                                        )
                                    )
                                    done, _ = await asyncio.wait(
                                        {execution, renewer},
                                        return_when=asyncio.FIRST_COMPLETED,
                                    )
                                    if renewer in done:
                                        revoke_ownership()
                                        execution.cancel()
                                        await asyncio.gather(
                                            execution, return_exceptions=True
                                        )
                                        raise self._renewal_error(renewer)
                                    snapshot = execution.result()
                                except Exception as exc:
                                    if ownership.revoked or self._needs_fresh_lease(exc):
                                        raise
                                    if await self._defer_recovery_error(lease, request, exc):
                                        requeued = True
                                        continue
                                    snapshot = await self._fail_barrier_recovery(
                                        request.agent.runtime,
                                        recovered.run_id,
                                        request.context,
                                        exc,
                                    )
                            if snapshot is None:
                                error = RuntimeErrorInfo(
                                    code="execution.worker_restarted",
                                    category=ErrorCategory.RESOURCE_LOST,
                                    message=(
                                        "worker process restarted without a safe "
                                        "checkpoint or crossed tool barrier"
                                    ),
                                    safe_to_resume=False,
                                )
                                snapshot = await self._fail_recovered_execution_tree(
                                    request.agent.runtime,
                                    recovered,
                                    request.context,
                                    error,
                                )
                            execution = None
                        else:
                            request.resume = recovered.state == RunState.RESUMING
                    if snapshot is None:
                        execution = _agent_method(
                            request.agent, "ensure_execution", "_ensure_execution"
                        )(
                            lease.work.run_id,
                            request.context,
                            resume=request.resume,
                        )
                        done, _ = await asyncio.wait(
                            {execution, renewer}, return_when=asyncio.FIRST_COMPLETED
                        )
                        if renewer in done:
                            revoke_ownership()
                            execution.cancel()
                            await asyncio.gather(execution, return_exceptions=True)
                            raise self._renewal_error(renewer)
                        snapshot = execution.result()
                if await self._defer_running_checkpoint(lease, request, snapshot):
                    requeued = True
                    continue
                reason = {
                    RunState.COMPLETED: LeaseReleaseReason.COMPLETED,
                    RunState.FAILED: LeaseReleaseReason.FAILED,
                    RunState.CANCELLED: LeaseReleaseReason.CANCELLED,
                    RunState.SUSPENDED: LeaseReleaseReason.SUSPENDED,
                }.get(snapshot.state, LeaseReleaseReason.FAILED)
                try:
                    await self._release_lease(
                        lease,
                        reason,
                        requeue=snapshot.state == RunState.RESUMING,
                    )
                except Exception as exc:
                    if not (self.distributed_claims and scheduler_retry_reason(exc)
                            and getattr(request.agent, "runtime", None) is not None):
                        raise
                    # The release may have committed. Do not issue a second,
                    # conflicting release. Settle from the durable snapshot on
                    # an idle poll or let the next fenced owner reconcile it.
                    self._mark_recovered(request)
                    request.claimed = False
                    requeued = True
                    _LOGGER.warning("scheduler.release.uncertain", "Awaiting durable Run reconciliation",
                                    error_type=type(exc).__name__, run_id=lease.work.run_id)
                    continue
                self._discard_request(lease.work.run_id, request)
                if not request.result.done():
                    request.result.set_result(snapshot)
            except asyncio.CancelledError:
                if execution is not None and not execution.done():
                    execution.cancel()
                    await asyncio.gather(execution, return_exceptions=True)
                # ``async with scope`` has already unwound at this point.  A
                # driver backed directly by LeaseFencedSessionStore still needs
                # the same lease while its terminal shutdown fact is committed.
                shutdown_scope = (
                    self.lease_scope_factory(lease)
                    if self.lease_scope_factory is not None
                    else _NullAsyncScope()
                )
                try:
                    async with shutdown_scope:
                        if self._closed:
                            await self._finish_shutdown_request(
                                lease.work.run_id, request, lease=lease
                            )
                        else:
                            recovery = asyncio.create_task(
                                self._finish_cancelled_execution(
                                    lease.work.run_id, request, lease=lease
                                )
                            )
                            try:
                                done, _ = await asyncio.wait(
                                    {recovery, renewer},
                                    return_when=asyncio.FIRST_COMPLETED,
                                )
                                if renewer in done:
                                    revoke_ownership()
                                    recovery.cancel()
                                    await asyncio.gather(
                                        recovery, return_exceptions=True
                                    )
                                    renewal_error = self._renewal_error(renewer)
                                    raise renewal_error
                                requeued = recovery.result()
                            finally:
                                if not recovery.done():
                                    recovery.cancel()
                                await asyncio.gather(recovery, return_exceptions=True)
                except asyncio.CancelledError:
                    # close() may cancel the worker while recovery is in flight.
                    # Settle shutdown before the request is discarded below.
                    async with (
                        self.lease_scope_factory(lease)
                        if self.lease_scope_factory is not None
                        else _NullAsyncScope()
                    ):
                        await self._finish_shutdown_request(
                            lease.work.run_id, request, lease=lease
                        )
                    raise
                except BaseException as exc:
                    if ownership.revoked or self._needs_fresh_lease(exc):
                        revoke_ownership()
                        requeued = await self._requeue_lost_lease(lease, request, exc)
                    else:
                        try:
                            await self._release_lease(
                                lease, LeaseReleaseReason.FAILED, requeue=False
                            )
                        except Exception:
                            pass
                        if not request.result.done():
                            request.result.set_exception(exc)
                if self._closed:
                    raise
            except Exception as exc:
                if ownership.revoked or self._needs_fresh_lease(exc):
                    revoke_ownership()
                    if execution is not None and not execution.done():
                        execution.cancel()
                        await asyncio.gather(execution, return_exceptions=True)
                    requeued = await self._requeue_lost_lease(lease, request, exc)
                else:
                    try:
                        await self._release_lease(
                            lease, LeaseReleaseReason.FAILED, requeue=False
                        )
                    except Exception:
                        pass
                    self._discard_request(lease.work.run_id, request)
                    if not request.result.done():
                        request.result.set_exception(exc)
            finally:
                renewer.cancel()
                await asyncio.gather(renewer, return_exceptions=True)
                if not requeued:
                    self._discard_request(lease.work.run_id, request)
                if gate_held:
                    gate.release()
                _, users = self._run_gates[lease.work.run_id]
                if users == 1:
                    self._run_gates.pop(lease.work.run_id)
                else:
                    self._run_gates[lease.work.run_id] = (gate, users - 1)
                ACTIVE_OWNERSHIP.reset(ownership_token)

    @staticmethod
    async def _automatic_resume_at(store: SessionStore, run_id: str) -> datetime | None:
        try:
            checkpoint = await store.get_latest_checkpoint(run_id)
        except SageV2Error as exc:
            if exc.info.code == "checkpoint.not_found_for_run":
                return None
            raise
        if checkpoint.state.get("execution_checkpoint") is not True:
            return None
        value = checkpoint.state.get("automatic_resume_at")
        due = datetime.fromisoformat(value) if isinstance(value, str) else value
        if due is not None:
            from sagents.v2.runtime.execution.budgets import evaluate_run_budget
            budget = await evaluate_run_budget(store, await store.get_run(run_id), utc_now(), check_tokens=False)
            if budget.deadline is not None:
                due = min(due, budget.deadline)
        return due

    async def _settle_deferred_controls(self) -> None:
        for run_id, request in tuple(self._requests.items()):
            if request.claimed or (not request.recovered and not self.distributed_claims) or request.result.done():
                continue
            runtime = request.agent.runtime
            read_run = getattr(runtime.session_store, "read_dispatch_run", runtime.get_run)
            try:
                snapshot = await read_run(run_id)
            except SageV2Error as exc:
                if exc.info.category != ErrorCategory.CORRUPT_STATE:
                    raise
                # This observer owns no lease. Leave remote execution and the
                # durable queue intact, and fail only this generation's waiter.
                if not request.claimed and not request.result.done():
                    self._discard_request(run_id, request)
                    request.result.set_exception(exc)
                    _LOGGER.exception(
                        "scheduler.deferred_read.failed", "Failed to read deferred Run", exc, run_id=run_id,
                    )
                continue
            if snapshot.state == RunState.SUSPEND_REQUESTED:
                wake = getattr(self.scheduler, "reschedule_pending", None)
                if wake is not None:
                    await wake(f"work-{run_id}", utc_now())
                continue
            if snapshot.state not in TERMINAL_RUN_STATES and snapshot.state != RunState.SUSPENDED:
                continue
            await self.scheduler.cancel(f"work-{run_id}")
            self._discard_request(run_id, request)
            if not request.result.done():
                request.result.set_result(snapshot)

    async def _defer_running_checkpoint(
        self, lease: WorkerLease, request: _DispatchRequest, snapshot: RunSnapshot
    ) -> bool:
        if snapshot.state != RunState.RUNNING or not self._supports_deferred_work:
            return False
        wake_at = await self._automatic_resume_at(
            request.agent.runtime.session_store, snapshot.run_id
        )
        if wake_at is None:
            return False
        self._mark_recovered(request)
        request.claimed = False
        await self._release_lease(
            lease, LeaseReleaseReason.DEFERRED, requeue=True, available_at=wake_at,
        )
        return True

    async def _defer_recovery_error(self, lease: WorkerLease, request: _DispatchRequest, error: Exception) -> bool:
        if not (
            self._supports_deferred_work and isinstance(error, SageV2Error)
            and error.info.retryable and error.info.safe_to_resume
            and error.info.category in {
                ErrorCategory.PROVIDER_TRANSIENT, ErrorCategory.RATE_LIMITED,
                ErrorCategory.RESOURCE_LOST,
            }
        ):
            return False
        runtime = request.agent.runtime
        run = await runtime.get_run(lease.work.run_id)
        if run.state not in {RunState.RUNNING, RunState.SUSPEND_REQUESTED}:
            return False
        command = await runtime.session_store.get_start_command(run.run_id)
        due = utc_now() + timedelta(seconds=min(60, 2 ** min(lease.work.attempt - 1, 6)))
        if command.config.deadline_seconds is not None:
            deadline = run.created_at + timedelta(seconds=command.config.deadline_seconds)
            if deadline <= utc_now():
                return False
            due = min(due, deadline)
        await self._release_lease(
            lease, LeaseReleaseReason.DEFERRED, requeue=True, available_at=due,
        )
        self._mark_recovered(request)
        request.claimed = False
        _LOGGER.warning(
            "scheduler.recovery.retry", "recoverable resource failure; scheduled another attempt",
            run_id=run.run_id, error_code=error.info.code, retry_at=due.isoformat(),
        )
        return True

    async def _release_lease(self, lease: WorkerLease, reason: LeaseReleaseReason, *, requeue: bool = False, available_at: datetime | None = None) -> None:
        # A durable release may be in fsync when shutdown cancels its Worker.
        # Drain that atomic transition before handling cancellation; otherwise
        # the scheduler may be poisoned or the same lease released twice.
        release = asyncio.create_task(
            self.scheduler.release(lease, reason, requeue=requeue, available_at=available_at)
            if available_at is not None
            else self.scheduler.release(lease, reason, requeue=requeue)
        )
        cancelled = False
        while not release.done():
            try:
                await asyncio.shield(release)
            except asyncio.CancelledError:
                cancelled = True
        release.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _requeue_lost_lease(self, lease: WorkerLease, request: _DispatchRequest, error: BaseException) -> bool:
        """Keep the caller and Run tree alive until a fresh fenced claim recovers it."""
        if getattr(request.agent, "runtime", None) is None:
            # Compatibility drivers without durable Run state cannot be resumed.
            if not request.result.done():
                request.result.set_exception(error)
            return False
        self._mark_recovered(request)
        request.claimed = False
        # A reachable queue with an unavailable Run store must not spin on
        # the same item. Only requeue the existing fenced lease.
        due = None
        if self._supports_deferred_work and infrastructure_failure(error):
            due = utc_now() + timedelta(seconds=retry_delay(lease.work.attempt))
        try:
            await self._release_lease(
                lease, LeaseReleaseReason.WORKER_SHUTDOWN, requeue=True, available_at=due
            )
        except Exception as exc:
            if self.distributed_claims and scheduler_retry_reason(exc):
                # Release may have committed. Never submit a second copy:
                # the current item will be reclaimed on expiry, or the durable
                # terminal state will settle the waiter on an idle poll.
                _LOGGER.warning("scheduler.release.uncertain", "Awaiting fenced lease recovery",
                                error_type=type(exc).__name__, run_id=lease.work.run_id)
                return True
            if not is_lease_loss(exc):
                # Keep durable Run state recoverable even if the Scheduler needs
                # operator repair; never strand its in-process caller or worker.
                if not request.result.done():
                    request.result.set_exception(exc)
                return False
            # An expired/stolen lease has already been requeued by the Scheduler.
        _LOGGER.warning(
            "scheduler.worker.ownership_lost",
            "worker lease lost; preserving Run tree for a fresh claim",
            run_id=lease.work.run_id,
            lease_id=lease.lease_id,
            fencing_token=lease.fencing_token,
            error_type=type(error).__name__,
        )
        return True

    async def _execute_cleanup(
        self, lease: WorkerLease, request: _CleanupRequest
    ) -> None:
        renewer = asyncio.create_task(self._renew(lease))
        operation = None
        try:
            scope = (
                self.lease_scope_factory(lease)
                if self.lease_scope_factory is not None
                else _NullAsyncScope()
            )
            async with scope:
                operation = asyncio.ensure_future(request.operation())
                done, _ = await asyncio.wait(
                    {operation, renewer}, return_when=asyncio.FIRST_COMPLETED
                )
                if renewer in done:
                    operation.cancel()
                    await asyncio.gather(operation, return_exceptions=True)
                    raise renewer.exception() or RuntimeError(
                        "scheduler lease renewer stopped"
                    )
                value = operation.result()
            await self._release_lease(
                lease, LeaseReleaseReason.COMPLETED, requeue=False
            )
            if not request.result.done():
                request.result.set_result(value)
        except asyncio.CancelledError:
            if operation is not None and not operation.done():
                operation.cancel()
                await asyncio.gather(operation, return_exceptions=True)
            if not request.result.done():
                request.result.cancel()
            raise
        except Exception as exc:
            if not request.result.done():
                request.result.set_exception(exc)
            try:
                await self._release_lease(
                    lease, LeaseReleaseReason.FAILED, requeue=False
                )
            except Exception:
                pass
        finally:
            renewer.cancel()
            await asyncio.gather(renewer, return_exceptions=True)
            self._cleanup_requests.pop(lease.work.work_id, None)

    async def _fail_recovered_execution_tree(
        self, runtime: RuntimePort, root: RunSnapshot, context: RequestContext, root_error: RuntimeErrorInfo
    ) -> RunSnapshot:
        """Settle inline child Runs before failing an uncheckpointed root.

        Delegated children share the root worker lease. A process loss therefore
        invalidates every active descendant in that execution tree; leaving one
        RUNNING would advertise resumability without a surviving driver.
        """

        require_execution_ownership()
        sessions = await runtime.session_store.list_descendant_sessions(root.session_id)
        candidates: list[RunSnapshot] = []
        for session in sessions:
            candidates.extend(
                await runtime.session_store.list_session_runs(session.session_id)
            )
        for child in candidates:
            if child.state in TERMINAL_RUN_STATES or child.state == RunState.SUSPENDED:
                continue
            if not await self._has_run_ancestor(
                runtime.session_store, child.run_id, root.run_id
            ):
                continue
            error = RuntimeErrorInfo(
                code="execution.parent_worker_restarted",
                category=ErrorCategory.RESOURCE_LOST,
                message="parent worker restarted without the child Run driver",
                safe_to_resume=True,
            )
            await runtime.fail_run(
                run_id=child.run_id,
                expected_revision=child.revision,
                error=error,
                context=context,
                idempotency_key=(
                    f"parent-worker-restarted:{root.run_id}:"
                    f"{child.run_id}:{child.revision}"
                ),
            )
        return await runtime.fail_run(
            run_id=root.run_id,
            expected_revision=root.revision,
            error=root_error,
            context=context,
            idempotency_key=f"worker-restarted:{root.run_id}:{root.revision}",
        )

    async def _fail_barrier_recovery(
        self, runtime: RuntimePort, run_id: str, context: RequestContext, exc: Exception
    ) -> RunSnapshot:
        current = await runtime.get_run(run_id)
        if current.state in TERMINAL_RUN_STATES or current.state == RunState.SUSPENDED:
            return current
        uncertain: set[str] = set()
        for event in await runtime.session_store.read_events(run_id):
            data = event.data
            if not isinstance(data, ToolEventData):
                continue
            operation = data.operation_id or data.tool_call_id
            if event.type in {"tool.call.started", "tool.call.unknown"}:
                uncertain.add(operation)
            elif event.type in {
                "tool.call.succeeded", "tool.call.failed", "tool.call.cancelled",
                "tool.call.reconciled", "tool.call.received",
            }:
                if event.type == "tool.call.received" and data.execution_result is None:
                    continue
                receipt_error = (data.execution_result or {}).get("error")
                error = data.error.model_dump(mode="json") if data.error else receipt_error or {}
                if (
                    error.get("category") == ErrorCategory.UNCERTAIN_SIDE_EFFECT.value
                    or (error.get("metadata") or {}).get("side_effect_state") == "unknown"
                ):
                    uncertain.add(operation)
                else:
                    uncertain.discard(operation)
        if uncertain:
            error = RuntimeErrorInfo(
                code="execution.barrier_recovery_failed",
                category=ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                message="execution recovery failed with an unresolved tool outcome",
                safe_to_resume=False,
                metadata={"recovery_error": str(exc)},
            )
        elif isinstance(exc, SageV2Error) and exc.info.category != ErrorCategory.UNCERTAIN_SIDE_EFFECT:
            error = exc.info
        else:
            error = RuntimeErrorInfo(
                code="execution.barrier_recovery_failed",
                category=ErrorCategory.INTERNAL,
                message="execution recovery failed",
                safe_to_resume=False,
                metadata={"recovery_error": str(exc)},
            )
        return await self._fail_recovered_execution_tree(runtime, current, context, error)

    @staticmethod
    async def _has_run_ancestor(session_store: SessionStore, run_id: str, ancestor: str) -> bool:
        candidate: str | None = run_id
        seen: set[str] = set()
        while candidate and candidate not in seen:
            seen.add(candidate)
            command = await session_store.get_start_command(candidate)
            if command.parent_run_id == ancestor:
                return True
            candidate = command.parent_run_id
        return False

    def _restore_request(self, lease: WorkerLease) -> _DispatchRequest | None:
        if self._recovery_agent is None:
            return None
        raw_context = lease.work.payload.get("request_context")
        if not isinstance(raw_context, dict):
            return None
        try:
            context = RequestContext.model_validate(raw_context)
        except (TypeError, ValueError):
            _LOGGER.warning(
                "scheduler.recovery.invalid_context",
                "cannot recover work with invalid request context",
            )
            return None
        result = asyncio.get_running_loop().create_future()
        # Recovered work has no in-process caller awaiting this Future.
        result.add_done_callback(self._consume_detached_result)
        return _DispatchRequest(
            agent=self._recovery_agent,
            context=context,
            resume=bool(lease.work.payload.get("resume")),
            result=result,
            recovered=True,
            idempotency_key=lease.work.idempotency_key,
        )

    def _mark_recovered(self, request: _DispatchRequest) -> None:
        request.recovered = True
        if self._recovery_agent is not None:
            # Keep the original caller's Future while handing off the driver.
            # The App recovery router resolves the admitted revision at wakeup.
            request.agent = self._recovery_agent

    def _discard_request(self, run_id: str, request: _DispatchRequest) -> None:
        """Remove only this generation of a Run's in-process dispatch request."""

        if self._requests.get(run_id) is request:
            self._requests.pop(run_id, None)

    async def _finish_shutdown_request(
        self,
        run_id: str,
        request: _DispatchRequest,
        *,
        lease: WorkerLease | None = None,
    ) -> None:
        """Resolve a submitted Future even when failure recording is unavailable."""

        runtime = getattr(request.agent, "runtime", None)
        if self.preserve_runs_on_shutdown and runtime is not None:
            snapshot = await runtime.get_run(run_id)
            if lease is not None:
                try:
                    await self._release_lease(
                        lease, LeaseReleaseReason.WORKER_SHUTDOWN,
                        requeue=snapshot.state not in TERMINAL_RUN_STATES and snapshot.state != RunState.SUSPENDED,
                    )
                except SageV2Error as exc:
                    if not is_lease_loss(exc):
                        raise
            if not request.result.done():
                request.result.set_result(snapshot)
            return

        try:
            snapshot = await _agent_method(
                request.agent, "fail_driver_crash", "_fail_driver_crash"
            )(
                run_id,
                self._shutdown_error(),
                request.context,
            )
        except BaseException as exc:
            if not request.result.done():
                request.result.set_exception(exc)
        else:
            # Explicit dispatcher shutdown remains terminal. Local task
            # cancellation alone no longer fails children, so settle any active
            # descendants once the root's shutdown fact is authoritative.
            runtime = getattr(request.agent, "runtime", None)
            if runtime is not None and snapshot.state in TERMINAL_RUN_STATES:
                await self._cancel_shutdown_descendants(
                    runtime, snapshot, request.context
                )
            if not request.result.done():
                request.result.set_result(snapshot)
        finally:
            if lease is not None:
                try:
                    await self._release_lease(
                        lease, LeaseReleaseReason.FAILED, requeue=False
                    )
                except BaseException:
                    # Expiry/reaping remains the final fallback, but shutdown
                    # must never strand the caller's Future on release failure.
                    pass

    async def _cancel_shutdown_descendants(self, runtime: RuntimePort, root: RunSnapshot, context: RequestContext) -> None:
        for session in await runtime.session_store.list_descendant_sessions(
            root.session_id
        ):
            for child in await runtime.session_store.list_session_runs(
                session.session_id
            ):
                if (
                    child.state in TERMINAL_RUN_STATES
                    or not await self._has_run_ancestor(
                        runtime.session_store, child.run_id, root.run_id
                    )
                ):
                    continue
                await runtime.cancel_run(
                    CancelRun(
                        run_id=child.run_id,
                        expected_revision=child.revision,
                        idempotency_key=f"parent-shutdown:{root.run_id}:{child.run_id}",
                        reason="parent_worker_shutdown",
                    ),
                    context,
                )

    async def _finish_cancelled_execution(
        self,
        run_id: str,
        request: _DispatchRequest,
        *,
        lease: WorkerLease | None = None,
    ) -> bool:
        """Recover a live driver cancel instead of pretending the worker died.

        ``execution.result()`` raising ``CancelledError`` is not process
        shutdown. Long MCP waits (video generate) hit this when the driver
        task is cancelled while the dispatcher and sidecar stay up. The
        durable ``tool.call.started`` barrier must be recovered so a later
        turn can see the side effect.
        """

        _LOGGER.warning(
            "scheduler.worker.execution_cancelled",
            "execution cancelled while the local worker stayed up; recovering",
            run_id=run_id,
        )
        snapshot = None
        self._mark_recovered(request)
        recover = getattr(request.agent, "recover_interrupted_run", None) or getattr(
            request.agent, "_recover_interrupted_run", None
        )
        if recover is not None:
            try:
                snapshot = await recover(run_id, request.context)
            except Exception as exc:
                require_execution_ownership()
                if self._needs_fresh_lease(exc):
                    raise
                _LOGGER.exception(
                    "scheduler.worker.recovery_failed",
                    "live execution cancel could not recover the Run barrier",
                    exc,
                    run_id=run_id,
                )
                runtime = getattr(request.agent, "runtime", None)
                if runtime is not None:
                    snapshot = await self._fail_barrier_recovery(
                        runtime, run_id, request.context, exc
                    )
        if snapshot is None:
            snapshot = await _agent_method(
                request.agent, "fail_driver_crash", "_fail_driver_crash"
            )(
                run_id,
                self._shutdown_error(),
                request.context,
            )
        if lease is not None and await self._defer_running_checkpoint(lease, request, snapshot):
            return True
        reason = {
            RunState.COMPLETED: LeaseReleaseReason.COMPLETED,
            RunState.FAILED: LeaseReleaseReason.FAILED,
            RunState.CANCELLED: LeaseReleaseReason.CANCELLED,
            RunState.SUSPENDED: LeaseReleaseReason.SUSPENDED,
        }.get(snapshot.state, LeaseReleaseReason.FAILED)
        try:
            if lease is not None:
                await self._release_lease(
                    lease,
                    reason,
                    requeue=snapshot.state == RunState.RESUMING,
                )
        except BaseException:
            pass
        self._discard_request(run_id, request)
        if not request.result.done():
            request.result.set_result(snapshot)
        return False

    @staticmethod
    def _renewal_error(renewer: asyncio.Task[None]) -> BaseException:
        # Task.exception() raises CancelledError for a cancelled heartbeat. It
        # must be treated as lost ownership, not as a user/shutdown cancellation.
        if renewer.cancelled():
            return RuntimeError("scheduler lease renewer was cancelled")
        return renewer.exception() or RuntimeError("scheduler lease renewer stopped")

    async def _renew(self, lease: WorkerLease) -> None:
        interval = min(self.lease_duration.total_seconds() / 3, 10.0)
        current = lease
        attempt = 0
        delay = interval
        try:
            while True:
                remaining = (current.expires_at - utc_now()).total_seconds()
                if remaining <= 0:
                    revoke_ownership()
                    raise TimeoutError("scheduler renewal deadline expired")
                try:
                    async with asyncio.timeout(remaining):
                        await asyncio.sleep(delay)
                        current = await self.scheduler.renew(current, lease_duration=self.lease_duration)
                except Exception as exc:
                    remaining = (current.expires_at - utc_now()).total_seconds()
                    if remaining <= 0 or not scheduler_retry_reason(exc):
                        revoke_ownership()
                        raise
                    attempt += 1
                    self._renew_retries.add(lease.lease_id)
                    delay = min(retry_delay(attempt), interval)
                    _LOGGER.warning("scheduler.renew.retry", "Lease renewal temporarily failed",
                                    run_id=lease.work.run_id, attempt=attempt,
                                    retry_delay_seconds=delay, error_type=type(exc).__name__)
                else:
                    if attempt:
                        self._renew_retries.discard(lease.lease_id)
                        _LOGGER.info("scheduler.renew.recovered", "Lease renewal resumed", attempts=attempt)
                    attempt = 0
                    delay = interval
        finally:
            self._renew_retries.discard(lease.lease_id)

    @staticmethod
    def _consume_detached_result(result: asyncio.Future[RunSnapshot]) -> None:
        """Retrieve orphan completion errors so asyncio does not log them later."""

        if not result.cancelled():
            error = result.exception()
            if error is not None:
                _LOGGER.exception("scheduler.recovery.failed", "automatic recovery failed", error)

    @staticmethod
    def _shutdown_error() -> SageV2Error:
        return SageV2Error(
            RuntimeErrorInfo(
                code="scheduler.worker_shutdown",
                category=ErrorCategory.RESOURCE_LOST,
                message="local worker stopped before the Run completed",
                safe_to_resume=True,
            )
        )


class _NullAsyncScope:
    async def __aenter__(self) -> _NullAsyncScope:
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None) -> bool:
        return False
