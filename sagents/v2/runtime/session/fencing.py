"""SAgents V2 module for runtime/session/fencing.py."""

from __future__ import annotations

from contextlib import asynccontextmanager
from contextvars import ContextVar
from collections.abc import Awaitable, Callable
from typing import TypeVar, Any

from sagents.v2.runtime.execution.scheduler import Scheduler, WorkerLease
from sagents.v2.contracts.errors import (
    ErrorCategory,
    RuntimeErrorInfo,
    SageV2Error,
)

from sagents.v2.runtime.execution.ownership import (
    is_lease_loss,
    revoke_ownership,
    require_execution_ownership,
)


_T = TypeVar("_T")


_ACTIVE_LEASE: ContextVar[WorkerLease | None] = ContextVar(
    "sage_v2_active_worker_lease", default=None
)


def validate_distributed_pair(store, scheduler, scheduler_capabilities):
    """Reject a fleet scheduler/storage pair without commit-time fencing."""
    store_capabilities = store.capabilities
    distributed_store = bool(store_capabilities.get("multi_process_writes"))
    distributed_scheduler = scheduler_capabilities.supports_distributed_claims
    if distributed_scheduler and (not distributed_store or not store_capabilities.get("atomic_worker_fence")):
        raise SageV2Error(RuntimeErrorInfo(code="runtime.distributed_fence_unsupported",
            category=ErrorCategory.VALIDATION,
            message="Distributed scheduling and SessionStore must support shared commit-time fencing",
            safe_to_resume=False))
    if distributed_scheduler:
        scheduler_postgres = getattr(scheduler, "postgres_fence_identity", None)
        store_postgres = getattr(store, "postgres_fence_identity", None)
        if scheduler_postgres != store_postgres:
            raise SageV2Error(RuntimeErrorInfo(
                code="runtime.distributed_postgres_mismatch",
                category=ErrorCategory.VALIDATION,
                message="Distributed Scheduler and SessionStore must use the same PostgreSQL DSN, scheduler table prefix and queue",
                safe_to_resume=False,
            ))
    if distributed_scheduler and getattr(store, "redis_url", None) != getattr(scheduler, "redis_url", None):
        raise SageV2Error(RuntimeErrorInfo(code="runtime.distributed_redis_mismatch",
            category=ErrorCategory.VALIDATION,
            message="Distributed Scheduler and SessionStore must use the same Redis URL",
            safe_to_resume=False))


class LeaseFencedSessionStore:
    """SessionStore decorator that rejects writes from stale executor leases."""

    def __init__(self, session_store, scheduler: Scheduler) -> None:
        self.session_store = session_store
        self.scheduler = scheduler

    @property
    def capabilities(self):
        return {
            **self.session_store.capabilities,
            "requires_worker_fence": True,
            "atomic_worker_fence": callable(
                getattr(self.scheduler, "execute_fenced", None)
            ),
        }

    def __getattr__(self, name: str) -> Any:
        return getattr(self.session_store, name)

    @asynccontextmanager
    async def lease_scope(self, lease: WorkerLease):
        await self.scheduler.assert_fence(lease)
        token = _ACTIVE_LEASE.set(lease)
        try:
            yield self
        finally:
            _ACTIVE_LEASE.reset(token)

    async def commit_run(self, *args, **kwargs):
        run_id = kwargs.get("run_id") or (args[0] if args else None)
        return await self._execute_fenced(
            run_id,
            lambda: self.session_store.commit_run(*args, **kwargs),
            storage=True,
        )

    async def publish_stream_preview(self, *args, **kwargs):
        run_id = kwargs.get("run_id") or (args[0] if args else None)
        return await self._execute_fenced(
            run_id,
            lambda: self.session_store.publish_stream_preview(*args, **kwargs),
        )

    async def commit_model_stream_batch(self, *args, **kwargs):
        run = kwargs.get("run") or (args[0] if args else None)
        return await self._execute_fenced(
            run.run_id if run is not None else None,
            lambda: self.session_store.commit_model_stream_batch(*args, **kwargs),
            storage=True,
        )

    async def commit_execution_resource(self, *args, **kwargs):
        record = kwargs.get("record") or (args[0] if args else None)
        run_id = getattr(record, "run_id", None)
        return await self._execute_fenced(
            run_id,
            lambda: self.session_store.commit_execution_resource(*args, **kwargs),
            storage=True,
        )

    async def create_run(self, command, context):
        origin = command.parent_run_id or command.background_of_run_id
        if origin is not None:
            return await self._execute_fenced(
                origin,
                lambda: self.session_store.create_run(command, context),
                storage=True,
            )
        return await self.session_store.create_run(command, context)

    async def claim_steers(self, *args, **kwargs):
        run_id = kwargs.get("run_id") or (args[0] if args else None)
        return await self._execute_fenced(
            run_id,
            lambda: self.session_store.claim_steers(*args, **kwargs),
            storage=True,
        )

    async def put_derived_state(self, session_id, namespace, key, value):
        return await self._execute_session_fenced(
            session_id,
            lambda: self.session_store.put_derived_state(
                session_id, namespace, key, value
            ),
        )

    async def run_with_hosted_video_copy(self, run_id, operation):
        return await self._execute_fenced(
            run_id,
            lambda: self.session_store.run_with_hosted_video_copy(run_id, operation),
        )

    async def put_attachment(self, session_id, **kwargs):
        return await self._execute_session_fenced(
            session_id,
            lambda: self.session_store.put_attachment(session_id, **kwargs),
        )

    async def copy_attachment(
        self, source_session_id, target_session_id, artifact_id, **kwargs
    ):
        return await self._execute_session_fenced(
            target_session_id,
            lambda: self.session_store.copy_attachment(
                source_session_id, target_session_id, artifact_id, **kwargs
            ),
        )

    async def delete_derived_state(self, session_id, namespace, key):
        return await self._execute_session_fenced(
            session_id,
            lambda: self.session_store.delete_derived_state(session_id, namespace, key),
        )

    def _active_lease(self) -> WorkerLease:
        lease = _ACTIVE_LEASE.get()
        if lease is None:
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="scheduler.worker_lease_required",
                    category=ErrorCategory.AUTHORIZATION,
                    message="executor mutation requires an active worker lease",
                    safe_to_resume=True,
                )
            )
        return lease

    async def _execute_fenced(
        self, run_id, operation: Callable[[], Awaitable[_T]], *, storage: bool = False
    ) -> _T:
        lease = self._active_lease()
        execute_fenced = getattr(self.scheduler, "execute_fenced", None)
        if storage:
            execute_fenced = getattr(self.scheduler, "execute_storage_fenced", execute_fenced)
        if not callable(execute_fenced):
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="scheduler.atomic_fence_unsupported",
                    category=ErrorCategory.UNSUPPORTED_SCHEMA,
                    message=(
                        "the Scheduler plugin cannot keep a worker fence active "
                        "across an authoritative mutation"
                    ),
                    safe_to_resume=True,
                )
            )

        async def owned_operation() -> _T:
            await self._assert_lease_owns_run(lease, run_id)
            return await operation()

        require_execution_ownership()
        try:
            return await execute_fenced(lease, owned_operation)
        except SageV2Error as exc:
            if is_lease_loss(exc):
                revoke_ownership()
            raise

    async def _assert_lease_owns_run(self, lease: WorkerLease, run_id) -> None:
        if lease.work.run_id != run_id and not await self._is_descendant_run(
            run_id, lease.work.run_id
        ):
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="scheduler.fence_rejected",
                    category=ErrorCategory.CONFLICT,
                    message="worker lease does not own this run",
                    safe_to_resume=True,
                )
            )

    async def _is_descendant_run(self, run_id, ancestor_run_id) -> bool:
        """Return whether ``run_id`` belongs to the leased execution tree.

        Multi-agent child Runs execute inline under their root worker lease.
        The parent link is immutable in the accepted StartRun command, so it is
        the durable authority for extending that fence to descendants without
        allowing writes to unrelated Runs.
        """

        candidate = run_id
        seen: set[str] = set()
        while isinstance(candidate, str) and candidate and candidate not in seen:
            seen.add(candidate)
            try:
                command = await self.session_store.get_start_command(candidate)
            except SageV2Error:
                return False
            parent_run_id = command.parent_run_id
            if parent_run_id == ancestor_run_id:
                return True
            candidate = parent_run_id
        return False

    async def _execute_session_fenced(
        self, session_id, operation: Callable[[], Awaitable[_T]]
    ) -> _T:
        lease = self._active_lease()
        execute_fenced = getattr(self.scheduler, "execute_fenced", None)
        if not callable(execute_fenced):
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="scheduler.atomic_fence_unsupported",
                    category=ErrorCategory.UNSUPPORTED_SCHEMA,
                    message=(
                        "the Scheduler plugin cannot keep a worker fence active "
                        "across an authoritative mutation"
                    ),
                    safe_to_resume=True,
                )
            )

        async def owned_operation() -> _T:
            run = await self.session_store.get_run(lease.work.run_id)
            if run.session_id != session_id:
                raise SageV2Error(
                    RuntimeErrorInfo(
                        code="scheduler.fence_rejected",
                        category=ErrorCategory.CONFLICT,
                        message="worker lease does not own this Session",
                        safe_to_resume=True,
                    )
                )
            return await operation()

        require_execution_ownership()
        try:
            return await self.scheduler.execute_fenced(lease, owned_operation)
        except SageV2Error as exc:
            if is_lease_loss(exc):
                revoke_ownership()
            raise
