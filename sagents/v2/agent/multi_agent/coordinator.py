"""Bounded orchestration of independently durable child Agent Runs."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from sagents.v2.runtime.observability.logs import get_logger
from sagents.v2.runtime.execution.ownership import (
    delegation_branch_scope,
    is_lease_loss,
    require_execution_ownership,
)
from sagents.v2.contracts.errors import (
    ErrorCategory,
    RuntimeErrorInfo,
    SageV2Error,
)
from sagents.v2.contracts.principals import RequestContext
from sagents.v2.contracts.run_state import RunState
from sagents.v2.agent.multi_agent.contracts import (
    AgentDescriptor,
    AgentMode,
    ChildRunExecutor,
    DelegationBatch,
    DelegationResult,
    WorkspaceSharingPolicy,
)
from sagents.v2.agent.multi_agent.registry import AgentRegistry


_LOGGER = get_logger(__name__)


@dataclass
class _TenantLimiter:
    semaphore: asyncio.Semaphore
    users: int = 0
    parked: int = 0


@dataclass
class _Reservation:
    tenant: _TenantLimiter
    active: bool = False


class DelegationConcurrencyLimiter:
    """Composition-scoped global and tenant concurrency budget for child Runs."""

    def __init__(self, *, max_concurrency: int, max_per_tenant: int) -> None:
        if max_concurrency < 1 or max_per_tenant < 1:
            raise ValueError("delegation concurrency limits must be positive")
        self._global = asyncio.Semaphore(max_concurrency)
        self._max_concurrency = max_concurrency
        self._parked = 0
        self._max_per_tenant = max_per_tenant
        self._tenants: dict[str | None, _TenantLimiter] = {}
        self._lock = asyncio.Lock()
        self._reservation: ContextVar[_Reservation | None] = ContextVar(
            "delegation_reservation", default=None
        )

    @asynccontextmanager
    async def slot(self, tenant_id: str | None):
        async with self._lock:
            tenant = self._tenants.setdefault(
                tenant_id,
                _TenantLimiter(asyncio.Semaphore(self._max_per_tenant)),
            )
            tenant.users += 1
        reservation = _Reservation(tenant)
        token = self._reservation.set(reservation)
        try:
            await self._acquire(reservation)
            yield
        finally:
            self._release(reservation)
            self._reservation.reset(token)
            async with self._lock:
                tenant.users -= 1
                if tenant.users == 0 and self._tenants.get(tenant_id) is tenant:
                    self._tenants.pop(tenant_id, None)

    async def _acquire(self, reservation: _Reservation) -> None:
        await reservation.tenant.semaphore.acquire()
        try:
            await self._global.acquire()
        except BaseException:
            reservation.tenant.semaphore.release()
            raise
        reservation.active = True

    def _release(self, reservation: _Reservation) -> None:
        if reservation.active:
            reservation.active = False
            self._global.release()
            reservation.tenant.semaphore.release()

    @asynccontextmanager
    async def model_backoff(self):
        # Lend capacity for at most one extra wave. An upstream outage
        # must not start an unbounded number of resident sleeping Runs.
        reservation = self._reservation.get()
        if (
            reservation is None or not reservation.active
            or self._parked >= self._max_concurrency
            or reservation.tenant.parked >= self._max_per_tenant
        ):
            yield
            return
        self._parked += 1
        reservation.tenant.parked += 1
        try:
            async with self.awaiting_children():
                yield
        finally:
            reservation.tenant.parked -= 1
            self._parked -= 1

    @asynccontextmanager
    async def awaiting_children(self):
        # A Team waiting on descendants consumes no execution slot. Otherwise
        # a full batch of Teams can hold every permit their own children need.
        reservation = self._reservation.get()
        yielded = reservation is not None and reservation.active
        if yielded:
            assert reservation is not None
            self._release(reservation)
        cancelled = False
        try:
            yield
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if yielded and not cancelled:
                assert reservation is not None
                await self._acquire(reservation)


class MultiAgentCoordinator:
    """Validate delegation and run child tasks under an explicit mode policy.

    The coordinator does not create special multi-agent messages. Its executor
    creates real child Sessions/Runs, so each task has independent events,
    cancellation, checkpoints, budgets, and recovery identity.
    """

    def __init__(
        self,
        *,
        mode: AgentMode,
        registry: AgentRegistry,
        executor: ChildRunExecutor,
        max_concurrency: int = 4,
        concurrency_limiter: DelegationConcurrencyLimiter | None = None,
        workspace_policy: WorkspaceSharingPolicy = WorkspaceSharingPolicy.SHARED_PARENT,
    ) -> None:
        if mode not in {AgentMode.FIBRE, AgentMode.TEAM}:
            raise ValueError("multi-agent coordinator requires fibre or team mode")
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be positive")
        self.mode = mode
        self.registry = registry
        self.executor = executor
        self.workspace_policy = workspace_policy
        self.max_concurrency = max_concurrency
        self._concurrency_limiter = concurrency_limiter or DelegationConcurrencyLimiter(
            max_concurrency=max_concurrency,
            max_per_tenant=max_concurrency,
        )
        self._session_owners: dict[str, str] = {}
        self._session_lock = asyncio.Lock()

    async def spawn(self, descriptor: AgentDescriptor) -> AgentDescriptor:
        return await self.registry.spawn(descriptor, owner_mode=self.mode)

    async def delegate(
        self,
        batch: DelegationBatch,
        *,
        parent_run_id: str,
        parent_session_id: str,
        context: RequestContext,
    ) -> tuple[DelegationResult, ...]:
        """Run a delegation batch with bounded concurrency and Session ownership."""

        descriptors = []
        for task in batch.tasks:
            if task.child_session_id == parent_session_id:
                raise self._error(
                    "agent.parent_session_reuse",
                    "a child task cannot execute in the active parent session",
                )
            descriptors.append(await self.registry.get(task.agent_id))

        # Validate all durable Session ownership before any child is started.
        authorized_reader = getattr(self.executor, "authorized_child_session_owner", None)
        owner_reader = authorized_reader or getattr(self.executor, "child_session_owner", None)
        durable_owners: dict[str, str] = {}
        if owner_reader is not None:
            ids = [t.child_session_id for t in batch.tasks if t.child_session_id is not None]
            options = {"context": context} if authorized_reader else {}
            # Keep validation bounded, including for untrusted large batches.
            # Settle every in-flight lookup before propagating a rejection.
            for offset in range(0, len(ids), 4):
                group = ids[offset:offset + 4]
                owners = await asyncio.gather(*(
                    owner_reader(sid, parent_session_id=parent_session_id, **options)
                    for sid in group
                ), return_exceptions=True)
                for sid, owner in zip(group, owners, strict=True):
                    if isinstance(owner, BaseException):
                        raise owner
                    durable_owners[sid] = owner
        async with self._session_lock:
            for task, descriptor in zip(batch.tasks, descriptors, strict=True):
                if task.child_session_id is None:
                    continue
                owner = self._session_owners.get(task.child_session_id)
                owner = owner or durable_owners.get(task.child_session_id)
                if owner is not None and owner != descriptor.agent_id:
                    raise self._error(
                        "agent.child_session_owner_conflict",
                        "child session belongs to a different agent",
                    )

        # Queued siblings still need this worker: do not defer the entire
        # tree just because the currently admitted branches are in backoff.
        active = set(range(len(batch.tasks)))

        async def one(index, task, descriptor):
            queued = time.monotonic()
            with delegation_branch_scope(active, index, self._concurrency_limiter.model_backoff):
                async with self._concurrency_limiter.slot(context.actor.tenant_id):
                    wait = time.monotonic() - queued
                    if wait >= 0.1:
                        _LOGGER.info("team.slot.wait", "Child waited for delegation capacity",
                            run_id=parent_run_id, attributes={"task_id": task.task_id, "wait_ms": round(wait * 1000)})
                    result = await self.executor.run_child(
                        descriptor,
                        task,
                        parent_run_id=parent_run_id,
                        workspace_policy=self.workspace_policy,
                        context=context,
                    )
            if authorized_reader is None and result.child_session_id is not None:
                async with self._session_lock:
                    self._session_owners[result.child_session_id] = descriptor.agent_id
            return result

        async with self._concurrency_limiter.awaiting_children():
            settled = await asyncio.gather(
                *(
                    one(index, task, descriptor)
                    for index, (task, descriptor) in enumerate(zip(batch.tasks, descriptors, strict=True))
                ),
                return_exceptions=True,
            )
        results: list[DelegationResult] = []
        for task, value in zip(batch.tasks, settled, strict=True):
            if not isinstance(value, BaseException):
                results.append(value)
                continue
            require_execution_ownership()
            if isinstance(value, asyncio.CancelledError) or is_lease_loss(value):
                raise value
            error = (
                value.info
                if isinstance(value, SageV2Error)
                else RuntimeErrorInfo(
                    code="agent.delegation_task_failed",
                    category=ErrorCategory.INTERNAL,
                    message=(
                        "delegation task failed before producing a durable "
                        f"child result: {type(value).__name__}: {value}"
                    ),
                    safe_to_resume=False,
                )
            )
            results.append(
                DelegationResult(
                    task_id=task.task_id,
                    agent_id=task.agent_id,
                    child_session_id=task.child_session_id,
                    child_run_id=None,
                    outcome=RunState.FAILED,
                    error=error,
                )
            )
        return tuple(results)

    @staticmethod
    def _error(code, message):
        return SageV2Error(
            RuntimeErrorInfo(
                code=code,
                category=ErrorCategory.CONFLICT,
                message=message,
                safe_to_resume=True,
            )
        )
