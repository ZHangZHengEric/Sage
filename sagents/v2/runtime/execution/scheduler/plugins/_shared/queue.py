"""Queue rules shared by the ephemeral and Redis Scheduler plugins."""

from __future__ import annotations

import asyncio
import heapq
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any, Protocol, TypeVar, TYPE_CHECKING
from weakref import WeakSet

if TYPE_CHECKING:
    from sagents.v2.runtime.execution.dispatcher import LocalWorkerDispatcher

from sagents.v2.runtime.execution.scheduler.plugins._shared.fencing import finish_fence
from sagents.v2.runtime.execution.scheduler.contracts import (
    LeaseReleaseReason,
    SchedulerClaimPolicy,
    SchedulerCapabilities,
    WorkItem,
    WorkerLease,
)
from sagents.v2.contracts.common import new_id, utc_now
from sagents.v2.contracts.errors import (
    ErrorCategory,
    RuntimeErrorInfo,
    SageV2Error,
)


_T = TypeVar("_T")


class SchedulerQuotaGroup:
    """Shared single-loop quotas; member queues remain separately routed."""

    def __init__(self, max_active=8, max_per_tenant=2, max_pending=1024, *, live_concurrency=False):
        if min(max_active, max_per_tenant, max_pending) < 1:
            raise ValueError("scheduler group limits must be positive")
        self.max_active, self.max_per_tenant, self.max_pending = max_active, max_per_tenant, max_pending
        self.condition = asyncio.Condition()
        self.members = WeakSet()
        self.live_concurrency = live_concurrency
        self.dispatchers: WeakSet[LocalWorkerDispatcher] = WeakSet()

    def set_concurrency(self, max_active: int, max_per_tenant: int) -> None:
        """Publish limits while holding the shared Scheduler condition."""
        self.max_active = max_active
        self.max_per_tenant = max_per_tenant
        for dispatcher in self.dispatchers:
            dispatcher._apply_quota_concurrency(self)
        self.condition.notify_all()

    def leases(self):
        return [lease for member in self.members if not member._closed
                for lease in member._leases.values()
                if lease.expires_at > member._clock() or lease.work.run_id in member._fenced_runs]

    def pending(self):
        return sum(1 for member in self.members if not member._closed
                   for work_id in member._items
                   if work_id not in member._work_lease and work_id not in member._cancelled)


class SchedulerQueue:
    """Deterministic single-process scheduler used to prove the async contract.

    Leases and quotas are real within this object but are not coordinated across
    processes. A production worker fleet requires a durable distributed lease
    provider implementing the same port. Claims are monotonically fenced and
    concurrency is bounded here so the reference still exercises those rules.
    """

    api_version = "2"

    def __init__(
        self,
        *,
        max_pending_items: int = 1024,
        quota_group: SchedulerQuotaGroup | None = None,
        max_retained_terminal_items: int = 4096,
        clock: Callable[[], datetime] = utc_now,
        state_store: "SchedulerStateStore | None" = None,
    ) -> None:
        if max_pending_items < 1:
            raise ValueError("max_pending_items must be positive")
        if max_retained_terminal_items < 0:
            raise ValueError("max_retained_terminal_items must be non-negative")
        self._max_pending = max_pending_items
        self._max_retained_terminal = max_retained_terminal_items
        self._clock = clock
        self._quota_group = quota_group
        self._condition = quota_group.condition if quota_group is not None else asyncio.Condition()
        if quota_group is not None:
            quota_group.members.add(self)
        self._fenced_runs: set[str] = set()
        self._pending: list[tuple[float, int, int, str]] = []
        self._items: dict[str, WorkItem] = {}
        self._idempotency: dict[str, str] = {}
        self._leases: dict[str, WorkerLease] = {}
        self._work_lease: dict[str, str] = {}
        self._run_lease: dict[str, str] = {}
        self._fence_sequence = 0
        self._cancelled: set[str] = set()
        self._terminal_idempotency_keys: list[str] = []
        self._terminal_idempotency_key_set: set[str] = set()
        self._sequence = 0
        self._closed = False
        self._state_store = state_store
        if state_store is not None:
            restored = state_store.load()
            if restored is not None:
                self._load_state(restored)

    @property
    def quota_group(self) -> SchedulerQuotaGroup | None:
        return self._quota_group

    async def capabilities(self) -> SchedulerCapabilities:
        return SchedulerCapabilities(
            durable_across_process_restart=False,
            supports_priority=True,
            supports_delayed_work=True,
            supports_leases=True,
            supports_fencing=True,
            supports_distributed_claims=False,
            supports_atomic_tenant_quota=True,
            supports_atomic_fenced_mutations=True,
            max_pending_items=self._max_pending,
            max_retained_terminal_items=self._max_retained_terminal,
        )

    async def restore_queued(self, work: WorkItem) -> bool:
        # The caller proved a durable QUEUED intent. A terminal scheduler
        # receipt by itself does not establish a terminal Run.
        return await self._submit(work, restore_queued=True)

    async def submit(self, work: WorkItem) -> bool:
        return await self._submit(work)

    async def _submit(self, work: WorkItem, *, restore_queued: bool = False) -> bool:
        async with self._condition:
            self._ensure_open()
            if restore_queued and (
                work.work_id in self._items
                or work.work_id in self._cancelled
                or work.run_id in self._run_lease
            ):
                return False
            retired = work.idempotency_key in self._terminal_idempotency_key_set
            if work.idempotency_key in self._idempotency and not (restore_queued and retired):
                return False
            if work.work_id in self._items:
                raise self._error(
                    "scheduler.work_id_conflict",
                    ErrorCategory.CONFLICT,
                    "work_id already exists with another idempotency key",
                )
            active_pending = sum(
                1
                for work_id in self._items
                if work_id not in self._work_lease and work_id not in self._cancelled
            )
            if active_pending >= self._max_pending or (self._quota_group is not None and self._quota_group.pending() >= self._quota_group.max_pending):
                raise self._error(
                    "scheduler.queue_full",
                    ErrorCategory.RATE_LIMITED,
                    "scheduler pending queue is full",
                    retryable=True,
                )
            if restore_queued and retired:
                self._terminal_idempotency_key_set.remove(work.idempotency_key)
                self._terminal_idempotency_keys.remove(work.idempotency_key)
            self._items[work.work_id] = work
            self._idempotency[work.idempotency_key] = work.work_id
            self._push_locked(work)
            await self._persist_locked()
            self._condition.notify_all()
            return True

    async def claim(
        self,
        worker_id: str,
        *,
        lease_duration: timedelta,
        policy: SchedulerClaimPolicy | None = None,
        wait_timeout: float | None = None,
    ) -> WorkerLease | None:
        if lease_duration.total_seconds() <= 0:
            raise ValueError("lease_duration must be positive")

        async def wait_for_claim() -> WorkerLease | None:
            async with self._condition:
                while True:
                    self._ensure_open()
                    reaped = self._reap_expired_locked()
                    work = self._pop_available_locked(policy)
                    if work is not None:
                        now = self._clock()
                        self._fence_sequence += 1
                        token = self._fence_sequence
                        lease = WorkerLease(
                            lease_id=new_id("lease"),
                            work=work,
                            worker_id=worker_id,
                            fencing_token=token,
                            acquired_at=now,
                            expires_at=now + lease_duration,
                        )
                        self._leases[lease.lease_id] = lease
                        self._work_lease[work.work_id] = lease.lease_id
                        self._run_lease[work.run_id] = lease.lease_id
                        await self._persist_locked()
                        return lease
                    if reaped:
                        await self._persist_locked()
                    delay = self._seconds_until_next_locked(policy)
                    if delay is None:
                        await self._condition.wait()
                    else:
                        try:
                            await asyncio.wait_for(
                                self._condition.wait(), timeout=max(delay, 0.001)
                            )
                        except asyncio.TimeoutError:
                            pass

        if wait_timeout is None:
            return await wait_for_claim()
        if wait_timeout < 0:
            raise ValueError("wait_timeout must be non-negative")
        if wait_timeout == 0:
            async with self._condition:
                self._ensure_open()
                reaped = self._reap_expired_locked()
                work = self._pop_available_locked(policy)
                if work is None:
                    if reaped:
                        await self._persist_locked()
                    return None
                now = self._clock()
                self._fence_sequence += 1
                token = self._fence_sequence
                lease = WorkerLease(
                    lease_id=new_id("lease"),
                    work=work,
                    worker_id=worker_id,
                    fencing_token=token,
                    acquired_at=now,
                    expires_at=now + lease_duration,
                )
                self._leases[lease.lease_id] = lease
                self._work_lease[work.work_id] = lease.lease_id
                self._run_lease[work.run_id] = lease.lease_id
                await self._persist_locked()
                return lease
        try:
            return await asyncio.wait_for(wait_for_claim(), timeout=wait_timeout)
        except asyncio.TimeoutError:
            return None

    async def renew(
        self, lease: WorkerLease, *, lease_duration: timedelta
    ) -> WorkerLease:
        if lease_duration.total_seconds() <= 0:
            raise ValueError("lease_duration must be positive")
        async with self._condition:
            current = self._assert_fence_locked(lease)
            now = self._clock()
            if (
                current.expires_at <= now
                and current.work.run_id not in self._fenced_runs
            ):
                self._expire_lease_locked(current)
                raise self._error(
                    "scheduler.lease_expired",
                    ErrorCategory.CONFLICT,
                    "worker lease has expired",
                )
            renewed = current.model_copy(update={"expires_at": now + lease_duration})
            self._leases[lease.lease_id] = renewed
            await self._persist_locked()
            return renewed

    async def release(
        self,
        lease: WorkerLease,
        reason: LeaseReleaseReason,
        *,
        requeue: bool = False,
        available_at: datetime | None = None,
    ) -> None:
        async with self._condition:
            await self._condition.wait_for(
                lambda: lease.work.run_id not in self._fenced_runs or self._closed
            )
            self._assert_fence_locked(lease)
            self._leases.pop(lease.lease_id, None)
            self._work_lease.pop(lease.work.work_id, None)
            self._run_lease.pop(lease.work.run_id, None)
            if requeue and lease.work.work_id not in self._cancelled:
                retry = lease.work.model_copy(
                    update={
                        "attempt": lease.work.attempt + 1,
                        "available_at": available_at or lease.work.available_at,
                    }
                )
                self._items[retry.work_id] = retry
                self._push_locked(retry)
            else:
                self._items.pop(lease.work.work_id, None)
                self._remember_terminal_locked(lease.work)
            await self._persist_locked()
            self._condition.notify_all()

    async def reschedule_pending(self, work_id: str, available_at: datetime) -> bool:
        """Wake an unclaimed deferred Run for control input without stealing a lease."""
        async with self._condition:
            self._ensure_open()
            work = self._items.get(work_id)
            if work is None or work_id in self._work_lease or work_id in self._cancelled:
                return False
            work = work.model_copy(update={"available_at": available_at})
            self._items[work_id] = work
            self._pending = [entry for entry in self._pending if entry[3] != work_id]
            heapq.heapify(self._pending)
            self._push_locked(work)
            await self._persist_locked()
            self._condition.notify_all()
            return True

    async def assert_fence(self, lease: WorkerLease) -> None:
        async with self._condition:
            reaped = self._reap_expired_locked()
            if reaped:
                await self._persist_locked()
            self._assert_fence_locked(lease)

    async def execute_fenced(
        self, lease: WorkerLease, operation: Callable[[], Awaitable[_T]]
    ) -> _T:
        """Keep the lease linearizable across one authoritative mutation."""

        async with self._condition:
            await self._condition.wait_for(
                lambda: lease.work.run_id not in self._fenced_runs or self._closed
            )
            reaped = self._reap_expired_locked()
            if reaped:
                await self._persist_locked()
            self._assert_fence_locked(lease)
            self._fenced_runs.add(lease.work.run_id)
        try:
            # A pin protects only this Run. Unrelated commits and lease
            # heartbeats must not wait for its SessionStore I/O.
            return await operation()
        finally:
            await finish_fence(self._condition, self._fenced_runs, lease.work.run_id)

    async def cancel(self, work_id: str) -> bool:
        async with self._condition:
            self._ensure_open()
            while True:
                self._ensure_open()
                work = self._items.get(work_id)
                if work is None:
                    return False
                if work.run_id not in self._fenced_runs:
                    break
                await self._condition.wait()
            self._cancelled.add(work_id)
            lease_id = self._work_lease.pop(work_id, None)
            if lease_id is not None:
                lease = self._leases.pop(lease_id, None)
                if lease is not None:
                    self._run_lease.pop(lease.work.run_id, None)
            self._items.pop(work_id, None)
            self._pending = [entry for entry in self._pending if entry[3] != work_id]
            heapq.heapify(self._pending)
            self._remember_terminal_locked(work)
            await self._persist_locked()
            self._condition.notify_all()
            return True

    async def reap_expired(self) -> int:
        async with self._condition:
            self._ensure_open()
            count = self._reap_expired_locked()
            if count:
                await self._persist_locked()
                self._condition.notify_all()
            return count

    async def pending_count(self) -> int:
        async with self._condition:
            self._ensure_open()
            return sum(
                1
                for work_id in self._items
                if work_id not in self._work_lease and work_id not in self._cancelled
            )

    async def close(self) -> None:
        async with self._condition:
            self._closed = True
            self._condition.notify_all()
            await self._condition.wait_for(lambda: not self._fenced_runs)

    async def _persist_locked(self) -> None:
        if self._state_store is not None:
            try:
                await self._state_store.save(self._dump_state_locked())
            except BaseException as exc:
                self._closed = True
                self._condition.notify_all()
                if not isinstance(exc, Exception):
                    raise
                raise self._error(
                    "scheduler.persistence_failed",
                    ErrorCategory.RESOURCE_LOST,
                    "scheduler persistence failed; reopen the scheduler before retrying",
                    retryable=True,
                    safe_to_resume=False,
                ) from exc

    def _dump_state_locked(self) -> dict[str, Any]:
        return {
            "format": "sage.scheduler-state/v1",
            "pending": [list(value) for value in self._pending],
            "items": [value.model_dump(mode="json") for value in self._items.values()],
            "idempotency": dict(self._idempotency),
            "leases": [
                value.model_dump(mode="json") for value in self._leases.values()
            ],
            "fence_sequence": self._fence_sequence,
            "terminal_idempotency_keys": list(self._terminal_idempotency_keys),
            "cancelled": sorted(self._cancelled),
            "sequence": self._sequence,
        }

    def _load_state(self, state: dict[str, Any]) -> None:
        if state.get("format") != "sage.scheduler-state/v1":
            raise ValueError("unsupported Scheduler state format")
        self._pending = [tuple(value) for value in state.get("pending", ())]
        heapq.heapify(self._pending)
        self._items = {
            value.work_id: value
            for row in state.get("items", ())
            for value in (WorkItem.model_validate(row),)
        }
        self._idempotency = {
            str(key): str(value)
            for key, value in dict(state.get("idempotency") or {}).items()
        }
        self._leases = {
            value.lease_id: value
            for row in state.get("leases", ())
            for value in (WorkerLease.model_validate(row),)
        }
        self._work_lease = {
            lease.work.work_id: lease.lease_id for lease in self._leases.values()
        }
        self._run_lease = {
            lease.work.run_id: lease.lease_id for lease in self._leases.values()
        }
        legacy_fences = [
            int(value) for value in dict(state.get("fence_counters") or {}).values()
        ]
        self._fence_sequence = int(
            state.get("fence_sequence") or max(legacy_fences, default=0)
        )
        self._cancelled = {str(value) for value in state.get("cancelled", ())}
        configured_terminal = state.get("terminal_idempotency_keys")
        if configured_terminal is None:
            active_work_ids = set(self._items)
            configured_terminal = [
                key
                for key, work_id in self._idempotency.items()
                if work_id not in active_work_ids
            ]
        self._terminal_idempotency_keys = [str(value) for value in configured_terminal]
        self._terminal_idempotency_key_set = set(self._terminal_idempotency_keys)
        self._prune_terminal_metadata_locked()
        self._sequence = int(state.get("sequence") or 0)

    def _remember_terminal_locked(self, work: WorkItem | None) -> None:
        if work is None or work.idempotency_key in self._terminal_idempotency_key_set:
            return
        self._terminal_idempotency_keys.append(work.idempotency_key)
        self._terminal_idempotency_key_set.add(work.idempotency_key)
        self._prune_terminal_metadata_locked()

    def _prune_terminal_metadata_locked(self) -> None:
        while len(self._terminal_idempotency_keys) > self._max_retained_terminal:
            key = self._terminal_idempotency_keys.pop(0)
            self._terminal_idempotency_key_set.discard(key)
            work_id = self._idempotency.get(key)
            if work_id is not None and work_id not in self._items:
                self._idempotency.pop(key, None)
                self._cancelled.discard(work_id)

    def _push_locked(self, work: WorkItem) -> None:
        self._sequence += 1
        heapq.heappush(
            self._pending,
            (
                work.available_at.timestamp(),
                -work.priority,
                self._sequence,
                work.work_id,
            ),
        )

    def _pop_available_locked(
        self, policy: SchedulerClaimPolicy | None = None
    ) -> WorkItem | None:
        if self._quota_group is not None:
            if len(self._quota_group.leases()) >= self._quota_group.max_active:
                return None
            ceiling = self._quota_group.max_per_tenant
            if policy and policy.max_active_per_tenant:
                ceiling = min(ceiling, policy.max_active_per_tenant)
            policy = SchedulerClaimPolicy(max_active_per_tenant=ceiling)
        now_timestamp = self._clock().timestamp()
        background_available = self._background_availability(policy)
        active_by_tenant: dict[str | None, int] = {}
        for lease in (self._quota_group.leases() if self._quota_group is not None else self._leases.values()):
            tenant_id = lease.work.tenant_id
            active_by_tenant[tenant_id] = active_by_tenant.get(tenant_id, 0) + 1
        eligible: list[tuple[float, int, int, str]] = []
        skipped: list[tuple[float, int, int, str]] = []
        while self._pending:
            entry = heapq.heappop(self._pending)
            available_at, _, _, work_id = entry
            if work_id not in self._items or work_id in self._cancelled:
                continue
            if work_id in self._work_lease:
                continue
            if available_at > now_timestamp:
                skipped.append(entry)
                break
            if self._items[work_id].run_id in self._run_lease:
                skipped.append(entry)
                continue
            tenant_id = self._items[work_id].tenant_id
            if self._items[work_id].payload.get("background_delegation") and not background_available(tenant_id):
                skipped.append(entry)
                continue
            if (
                policy is not None
                and policy.max_active_per_tenant is not None
                and active_by_tenant.get(tenant_id, 0) >= policy.max_active_per_tenant
            ):
                skipped.append(entry)
                continue
            eligible.append(entry)
        if not eligible:
            for entry in skipped:
                heapq.heappush(self._pending, entry)
            return None
        selected_entry = min(eligible, key=lambda value: (value[1], value[2]))
        for entry in (*skipped, *eligible):
            if entry == selected_entry:
                continue
            heapq.heappush(self._pending, entry)
        return self._items[selected_entry[3]]

    def _seconds_until_next_locked(
        self, policy: SchedulerClaimPolicy | None = None
    ) -> float | None:
        if self._quota_group is not None:
            leases = self._quota_group.leases()
            if len(leases) >= self._quota_group.max_active:
                return min((max(0.01, (lease.expires_at - self._clock()).total_seconds()) for lease in leases), default=None)
            ceiling = self._quota_group.max_per_tenant
            if policy and policy.max_active_per_tenant:
                ceiling = min(ceiling, policy.max_active_per_tenant)
            policy = SchedulerClaimPolicy(max_active_per_tenant=ceiling)
        active_by_tenant: dict[str | None, int] = {}
        background_available = self._background_availability(policy)
        for lease in (self._quota_group.leases() if self._quota_group is not None else self._leases.values()):
            tenant_id = lease.work.tenant_id
            active_by_tenant[tenant_id] = active_by_tenant.get(tenant_id, 0) + 1
        candidates = [
            available_at
            for available_at, _, _, work_id in self._pending
            if work_id in self._items
            and work_id not in self._work_lease
            and work_id not in self._cancelled
            and self._items[work_id].run_id not in self._run_lease
            and (not self._items[work_id].payload.get("background_delegation")
                 or background_available(self._items[work_id].tenant_id))
            and (
                policy is None
                or policy.max_active_per_tenant is None
                or active_by_tenant.get(self._items[work_id].tenant_id, 0)
                < policy.max_active_per_tenant
            )
        ]
        # Claims blocked by a Run/tenant lease must wake when it expires,
        # even if no new submit/release notification arrives.
        candidates.extend(
            lease.expires_at.timestamp()
            for lease in (self._quota_group.leases() if self._quota_group is not None else self._leases.values())
            if lease.work.run_id not in self._fenced_runs
        )
        if not candidates:
            return None
        return max(0.0, min(candidates) - self._clock().timestamp())

    def _background_availability(self, policy):
        group = self._quota_group
        leases = group.leases() if group is not None else self._leases.values()
        background = [lease for lease in leases if lease.work.payload.get("background_delegation")]
        global_limit = max(1, group.max_active - 1) if group is not None else None
        ceiling = policy.max_active_per_tenant if policy else None
        tenant_limit = max(1, ceiling - 1) if ceiling is not None else None
        counts = {}
        for lease in background:
            tenant_id = lease.work.tenant_id
            counts[tenant_id] = counts.get(tenant_id, 0) + 1
        return lambda tenant_id: (
            (global_limit is None or len(background) < global_limit)
            and (tenant_limit is None or counts.get(tenant_id, 0) < tenant_limit)
        )

    def _reap_expired_locked(self) -> int:
        now = self._clock()
        expired = [
            lease
            for lease in self._leases.values()
            if lease.expires_at <= now and lease.work.run_id not in self._fenced_runs
        ]
        for lease in expired:
            self._expire_lease_locked(lease)
        return len(expired)

    def _expire_lease_locked(self, lease: WorkerLease) -> None:
        current = self._leases.get(lease.lease_id)
        if current is None:
            return
        self._leases.pop(lease.lease_id, None)
        self._work_lease.pop(lease.work.work_id, None)
        self._run_lease.pop(lease.work.run_id, None)
        if (
            lease.work.work_id in self._items
            and lease.work.work_id not in self._cancelled
        ):
            retry = lease.work.model_copy(update={"attempt": lease.work.attempt + 1})
            self._items[retry.work_id] = retry
            self._push_locked(retry)

    def _assert_fence_locked(self, lease: WorkerLease) -> WorkerLease:
        self._ensure_open()
        current = self._leases.get(lease.lease_id)
        if (
            current is None
            or current.work.work_id != lease.work.work_id
            or current.work.run_id != lease.work.run_id
            or current.worker_id != lease.worker_id
            or current.fencing_token != lease.fencing_token
            or self._work_lease.get(lease.work.work_id) != lease.lease_id
            or self._run_lease.get(lease.work.run_id) != lease.lease_id
        ):
            raise self._error(
                "scheduler.fence_rejected",
                ErrorCategory.CONFLICT,
                "lease is stale or no longer owns the work item",
            )
        return current

    def _ensure_open(self) -> None:
        if self._closed:
            raise self._error(
                "scheduler.closed",
                ErrorCategory.CANCELLED,
                "scheduler is closed",
            )

    @staticmethod
    def _error(
        code: str,
        category: ErrorCategory,
        message: str,
        *,
        retryable: bool = False,
        safe_to_resume: bool = True,
    ) -> SageV2Error:
        return SageV2Error(
            RuntimeErrorInfo(
                code=code,
                category=category,
                message=message,
                retryable=retryable,
                safe_to_resume=safe_to_resume,
            )
        )


class SchedulerStateStore(Protocol):
    def load(self) -> dict[str, Any] | None: ...

    async def save(self, state: dict[str, Any]) -> None: ...
