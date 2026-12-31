"""Public in-process facade for starting, driving, and observing v2 Runs.

This module owns execution-task lifetime only. Durable Run state belongs to the
SessionStore, so closing a stream or dropping an `SAgent` instance is not a
valid way to pause or cancel work.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Protocol

from sagents.v2.runtime.execution.ownership import (
    is_lease_loss,
    require_execution_ownership,
)
from sagents.v2.contracts.commands import StartRun
from sagents.v2.contracts.errors import (
    ErrorCategory,
    RuntimeErrorInfo,
    SageV2Error,
)
from sagents.v2.contracts.events import RuntimeEvent
from sagents.v2.contracts.principals import RequestContext
from sagents.v2.contracts.run_state import (
    EventCursor,
    RunHandle,
    RunSnapshot,
    RunState,
    TERMINAL_RUN_STATES,
)
from sagents.v2.contracts.session_commit import (
    ProposeSessionCommit,
    PublishSessionCommit,
    RejectSessionCommit,
    SessionCommitProposal,
)
from sagents.v2.runtime.contracts import RuntimePort
from sagents.v2.memory.service import MemoryService
from sagents.v2.runtime.session import AuthorizedSessionAccess
from sagents.v2.runtime.observability.logs import get_logger


LOGGER = get_logger(__name__)


class RunDriver(Protocol):
    """Execution strategy selected by the host for one Run.

    Agent Loop and Flow both satisfy this shape. The facade deliberately does
    not know which strategy is behind the Run.
    """

    async def execute(self, run_id: str, context: RequestContext) -> RunSnapshot: ...
    async def resume(self, run_id: str, context: RequestContext) -> RunSnapshot: ...


DriverFactory = Callable[[str], RunDriver]


@dataclass
class SAgentRunStream:
    """Convenience bundle for a Run handle, observer, and local driver task."""

    handle: RunHandle
    events: AsyncIterator[RuntimeEvent]
    execution: asyncio.Future[RunSnapshot] | None = None
    _execution: asyncio.Future[RunSnapshot] | None = None

    def __post_init__(self) -> None:
        future = self.execution or self._execution
        if future is None:
            raise TypeError("SAgentRunStream requires an execution future")
        self.execution = future
        self._execution = future

    def add_done_callback(self, callback) -> None:
        assert self.execution is not None
        self.execution.add_done_callback(callback)

    def execution_done(self) -> bool:
        assert self.execution is not None
        return self.execution.done()

    async def detach(self) -> None:
        """Detach only this observer; execution ownership stays with Runtime."""
        closer = getattr(self.events, "aclose", None)
        if closer is not None:
            await closer()

    async def wait(self) -> RunSnapshot:
        """Wait for this process's driver without transferring cancellation."""

        assert self.execution is not None
        return await asyncio.shield(self.execution)


class RecoveryAgent(Protocol):
    """Host-visible protocol for dispatcher recovery and crash settlement."""

    runtime: RuntimePort

    def ensure_execution(
        self, run_id, context, *, resume
    ) -> asyncio.Future[RunSnapshot]: ...

    async def fail_driver_crash(self, run_id, exc, context) -> RunSnapshot: ...

    async def recover_interrupted_run(
        self, run_id, context
    ) -> RunSnapshot | None: ...


class SAgent:
    """High-level v2 facade with a Native event stream, never MessageChunk batches."""

    def __init__(self, *args, **kwargs):
        raise TypeError("SAgent is created by SAgentBuilder; use build(), load_agent() and entrypoint()")

    @classmethod
    def _from_composition(cls, **ports):
        """Internal SDK assembly; host integrations use SAgentBuilder."""
        instance = cls.__new__(cls)
        instance._initialize(**ports)
        return instance

    def _initialize(
        self,
        *,
        runtime: RuntimePort,
        driver_factory: DriverFactory,
        memory_service: MemoryService | None = None,
        memory_scope: dict | None = None,
        owned_resources: tuple[object, ...] = (),
        dispatcher=None,
        session_access: AuthorizedSessionAccess | None = None,
    ) -> None:
        self.runtime = runtime
        self._driver_factory = driver_factory
        self.memory_service = memory_service
        self.memory_scope = dict(memory_scope or {})
        self._owned_resources = list(owned_resources)
        self._dispatcher = dispatcher
        self._session_access = session_access or AuthorizedSessionAccess(
            runtime.session_store, runtime=runtime
        )
        self._tasks: dict[str, asyncio.Task[RunSnapshot]] = {}
        self._recoveries: set[asyncio.Task] = set()
        self._observers: set[asyncio.Task[RunSnapshot]] = set()
        self._drivers: dict[str, RunDriver] = {}
        self._closed = False
        self._closing = False


    async def drive_admitted_run(self, run_id: str, context: RequestContext, *, resume=False):
        """Drive an existing Run under its host dispatcher, using this Package.

        Admission and scheduling remain with the caller. Session authorization,
        failure settlement, committed memory ingestion and cleanup stay here.
        """
        self._ensure_open()
        await self._session_access.get_run(run_id, context)
        driver = self._driver_factory(run_id)
        self._drivers[run_id] = driver
        return await self._drive(driver, run_id, context, resume=resume)

    async def submit_background_delivery(self, source_run_id, command, context):
        self._ensure_open()
        handle = await self.runtime.start_run(self._with_memory_scope(command, context), context)
        if handle.state == RunState.QUEUED:
            if self._dispatcher is None:
                self._ensure_execution(handle.run_id, context, resume=False)
            else:
                await self._dispatcher.submit(self, handle, context)

    async def start_run(self, command: StartRun, context: RequestContext, *, interrupt_existing: bool = False) -> RunHandle:
        """Accept a Run and start its driver without creating an observer."""

        self._ensure_open()
        command = self._with_memory_scope(command, context)
        command = command.with_interrupt(interrupt_existing)
        handle = await self.runtime.start_run(command, context)
        if handle.state not in TERMINAL_RUN_STATES and handle.state != RunState.SUSPENDED:
            if self._dispatcher is None:
                self._ensure_execution(handle.run_id, context, resume=False)
            else:
                await self._submit_or_fail(handle, context, resume=False)
        return handle

    async def run_stream(
        self, command: StartRun, context: RequestContext
    ) -> SAgentRunStream:
        """Accept, execute, and observe a Run through its next transport boundary."""

        self._ensure_open()
        command = self._with_memory_scope(command, context)
        handle = await self.runtime.start_run(command, context)
        if handle.state in TERMINAL_RUN_STATES or handle.state == RunState.SUSPENDED:
            execution = await self._settled_execution(handle.run_id)
        else:
            execution = (
                self._ensure_execution(handle.run_id, context, resume=False)
                if self._dispatcher is None
                else await self._submit_or_fail(handle, context, resume=False)
            )
        return SAgentRunStream(
            handle=handle,
            events=self._terminal_stream(
                EventCursor(run_id=handle.run_id, run_sequence=0), context
            ),
            execution=execution,
        )

    def drive_accepted_run(
        self,
        handle: RunHandle,
        context: RequestContext,
        *,
        resume: bool = False,
    ) -> SAgentRunStream:
        """Attach a Host-composed driver after the Runtime allocated the Run ID.

        Hosts that provision Run-owned resources need the durable identity before
        driver composition. The handle must come from this facade's Runtime.
        """

        self._ensure_open()
        execution = self._ensure_execution(handle.run_id, context, resume=resume)
        return SAgentRunStream(
            handle=handle,
            events=self._terminal_stream(
                EventCursor(run_id=handle.run_id, run_sequence=0), context
            ),
            execution=execution,
        )

    async def schedule_accepted_run(
        self,
        handle: RunHandle,
        context: RequestContext,
        *,
        resume: bool = False,
    ) -> SAgentRunStream:
        """Submit an already accepted Run through the configured dispatcher."""

        self._ensure_open()
        if self._dispatcher is None:
            return self.drive_accepted_run(handle, context, resume=resume)
        if handle.state in TERMINAL_RUN_STATES or handle.state == RunState.SUSPENDED:
            execution = await self._settled_execution(handle.run_id)
        else:
            execution = await self._submit_or_fail(handle, context, resume=resume)
        return SAgentRunStream(
            handle=handle,
            events=self._terminal_stream(
                EventCursor(run_id=handle.run_id, run_sequence=0), context
            ),
            execution=execution,
        )

    async def propose_session_commit(
        self, command: ProposeSessionCommit, context: RequestContext
    ) -> SessionCommitProposal:
        """Create a publication proposal for a completed snapshot Run."""

        self._ensure_open()
        return await self.runtime.propose_session_commit(command, context)

    async def publish_session_commit(
        self, command: PublishSessionCommit, context: RequestContext
    ) -> SessionCommitProposal:
        """Publish reviewed snapshot history at an optimistic Session boundary."""

        self._ensure_open()
        proposal = await self.runtime.publish_session_commit(command, context)
        if self.memory_service is not None:
            run = await self.runtime.get_run(proposal.source_run_id)
            await self.memory_service.ingest_committed_run(
                run, context, self.runtime.session_store
            )
        return proposal

    async def reject_session_commit(
        self, command: RejectSessionCommit, context: RequestContext
    ) -> SessionCommitProposal:
        """Reject a pending snapshot proposal without exposing its history."""

        self._ensure_open()
        return await self.runtime.reject_session_commit(command, context)

    async def continue_run(
        self, run_id: str, context: RequestContext
    ) -> asyncio.Future[RunSnapshot]:
        """Restart local execution after resume was durably accepted."""

        self._ensure_open()
        run = await self._session_access.get_run(run_id, context)
        if run.state in TERMINAL_RUN_STATES:
            return await self._settled_execution(run_id)
        if run.state in {RunState.RUNNING, RunState.QUEUED, RunState.SUSPEND_REQUESTED}:
            async def observe_current_generation():
                async for _ in self._terminal_stream(EventCursor(
                    run_id=run_id, run_sequence=run.last_run_sequence,
                ), context):
                    pass
                return await self._session_access.get_run(run_id, context)
            observer = asyncio.create_task(observe_current_generation(), name=f"sagent-v2-observer:{run_id}")
            self._observers.add(observer)
            observer.add_done_callback(self._observers.discard)
            return observer
        if run.state != RunState.RESUMING:
            raise ValueError(f"run must be resuming, got {run.state.value}")
        if self._dispatcher is None:
            return self._ensure_execution(run_id, context, resume=True)
        return await self._submit_or_fail(run, context, resume=True)

    async def _submit_or_fail(self, run, context, *, resume):
        """Make an accepted scheduling failure a durable typed Run fact."""

        assert self._dispatcher is not None
        try:
            background = False
            if resume:
                command = await self.runtime.session_store.get_start_command(run.run_id)
                background = command.background_of_run_id is not None
            return await self._dispatcher.submit(
                self, run, context, resume=resume, background=background
            )
        except Exception as exc:
            current = await self.runtime.get_run(run.run_id)
            if current.state not in TERMINAL_RUN_STATES and current.state not in {
                RunState.SUSPENDED,
                RunState.SUSPEND_REQUESTED,
            }:
                error = (
                    exc.info
                    if isinstance(exc, SageV2Error)
                    else RuntimeErrorInfo(
                        code="scheduler.submit_failed",
                        category=ErrorCategory.RESOURCE_LOST,
                        message=str(exc),
                        safe_to_resume=True,
                    )
                )
                try:
                    await self.runtime.fail_run(
                        run_id=run.run_id,
                        expected_revision=current.revision,
                        error=error,
                        context=context,
                        idempotency_key=(
                            f"scheduler-submit-failed:{run.run_id}:"
                            f"{current.revision}"
                        ),
                    )
                except SageV2Error:
                    # A concurrent control command may already have moved the Run.
                    pass
            raise

    async def _settled_execution(
        self, run_id: str
    ) -> asyncio.Future[RunSnapshot]:
        """Return an already-resolved Future for an idempotent terminal retry."""

        snapshot = await self.runtime.get_run(run_id)
        result = asyncio.get_running_loop().create_future()
        result.set_result(snapshot)
        return result

    def attach_dispatcher(self, dispatcher) -> None:
        """Bind the Application-owned execution entrypoint exactly once."""

        if self._dispatcher is not None and self._dispatcher is not dispatcher:
            raise RuntimeError("SAgent already has an execution dispatcher")
        self._dispatcher = dispatcher

    def subscribe_events(
        self, cursor: EventCursor, context: RequestContext
    ) -> AsyncIterator[RuntimeEvent]:
        """Observe an existing Run after an exclusive replay cursor."""

        self._ensure_open()
        return self._terminal_stream(cursor, context)

    async def close(self) -> None:
        """Release owned provider resources after every local Run has stopped."""

        if self._closed:
            return
        active = tuple(task for task in self._tasks.values() if not task.done())
        if active:
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="agent.close_active_runs",
                    category=ErrorCategory.CONFLICT,
                    message="cannot close SAgent while local Runs are active",
                    safe_to_resume=True,
                )
            )
        self._closing = True
        observers = tuple(self._observers)
        for observer in observers:
            observer.cancel()
        if observers:
            await asyncio.gather(*observers, return_exceptions=True)
        errors: list[Exception] = []
        for run_id, driver in tuple(self._drivers.items()):
            closer = getattr(driver, "close", None)
            if closer is None:
                self._drivers.pop(run_id, None)
                continue
            try:
                result = closer()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                errors.append(exc)
            else:
                if self._drivers.get(run_id) is driver:
                    self._drivers.pop(run_id, None)
        if not self._drivers:
            pending_resources = list(reversed(self._owned_resources))
            seen: set[int] = set()
            for index, resource in enumerate(pending_resources):
                if id(resource) in seen:
                    continue
                seen.add(id(resource))
                closer = getattr(resource, "close", None)
                if closer is None:
                    continue
                try:
                    result = closer()
                    if inspect.isawaitable(result):
                        await result
                except Exception as exc:
                    errors.append(exc)
                    self._owned_resources = list(
                        reversed(pending_resources[index:])
                    )
                    break
            else:
                self._owned_resources = []
        self._closed = not self._drivers and not self._owned_resources
        if errors:
            raise RuntimeError(
                f"{len(errors)} SAgent resource(s) failed to close"
            ) from errors[0]

    def _ensure_open(self) -> None:
        if self._closed:
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="agent.closed",
                    category=ErrorCategory.RESOURCE_LOST,
                    message="SAgent is closed",
                    safe_to_resume=True,
                )
            )
        if self._closing:
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="agent.closing",
                    category=ErrorCategory.RESOURCE_LOST,
                    message="SAgent is closing",
                    safe_to_resume=True,
                )
            )

    def _with_memory_scope(
        self, command: StartRun, context: RequestContext
    ) -> StartRun:
        """Freeze actor-owned Memory scope into the accepted Run command."""

        if not self.memory_scope.get("recall"):
            return command
        metadata = {
            **command.config.metadata,
            "memory_scope": {
                "tenant_id": context.actor.tenant_id,
                "principal_id": context.actor.principal_id,
                "scope": self.memory_scope.get("scope", "principal"),
                "limit": int(self.memory_scope.get("recall_limit", 8)),
            },
        }
        return command.model_copy(
            update={"config": command.config.model_copy(update={"metadata": metadata})}
        )

    def ensure_execution(self, run_id, context, *, resume):
        return self._ensure_execution(run_id, context, resume=resume)

    async def fail_driver_crash(self, run_id, exc, context):
        return await self._fail_driver_crash(run_id, exc, context)

    async def recover_interrupted_run(self, run_id, context):
        return await self._recover_interrupted_run(run_id, context)

    def _ensure_execution(self, run_id, context, *, resume):
        # There may be many observers, but this facade owns at most one live
        # driver task per Run. Durable distributed single-executor ownership is
        # a scheduler/lease concern, not this in-process registry.
        current = self._tasks.get(run_id)
        if current is not None and not current.done():
            if current in self._recoveries:
                return asyncio.create_task(
                    self._join_recovery(run_id, current),
                    name=f"sagent-v2-join-recover:{run_id}",
                )
            return current
        task = asyncio.create_task(
            self._create_and_drive(run_id, context, resume=resume),
            name=f"sagent-v2:{run_id}",
        )
        self._tasks[run_id] = task
        task.add_done_callback(
            lambda completed, key=run_id: self._discard_task(key, completed)
        )
        return task

    async def _create_and_drive(self, run_id, context, *, resume):
        # Composition happens after acceptance. A synchronous factory failure
        # must therefore become a durable failure visible to stream subscribers.
        current = await self.runtime.get_run(run_id)
        if current.state in TERMINAL_RUN_STATES or current.state == RunState.SUSPENDED:
            return current
        driver = self._drivers.get(run_id)
        if driver is None:
            try:
                driver = self._driver_factory(run_id)
            except Exception as exc:
                return await self._fail_driver_crash(run_id, exc, context)
            self._drivers[run_id] = driver
        return await self._drive(driver, run_id, context, resume=resume)

    async def _recover_interrupted_run(self, run_id, context):
        """Ask the concrete driver to rebuild a crossed durable barrier.

        Recovery is a live driver task like any execution: registering it lets
        a concurrent ensure_execution join it instead of driving the Run twice.
        """

        current = self._tasks.get(run_id)
        if current is not None and not current.done():
            return await current
        task = asyncio.create_task(
            self._recover_with_driver(run_id, context),
            name=f"sagent-v2-recover:{run_id}",
        )
        self._tasks[run_id] = task
        self._recoveries.add(task)
        task.add_done_callback(self._recoveries.discard)
        task.add_done_callback(
            lambda completed, key=run_id: self._discard_task(key, completed)
        )
        return await task

    async def _join_recovery(self, run_id, recovery):
        # None means "driver cannot recover"; execution callers still need a snapshot.
        result = await asyncio.shield(recovery)
        return result if result is not None else await self.runtime.get_run(run_id)

    async def _recover_with_driver(self, run_id, context):
        driver = self._drivers.get(run_id)
        if driver is None:
            driver = self._driver_factory(run_id)
            self._drivers[run_id] = driver
        recover = getattr(driver, "recover_interrupted", None)
        if recover is None:
            return None
        result = None
        try:
            result = await recover(run_id, context)
        finally:
            if result is None or result.state != RunState.RUNNING:
                await self._close_driver(run_id, driver)
        return result

    def _discard_task(self, run_id, completed):
        if self._tasks.get(run_id) is completed:
            self._tasks.pop(run_id, None)

    async def _drive(self, driver, run_id, context, *, resume):
        # A driver bug must become a typed terminal fact. Otherwise subscribers
        # can wait forever on a Run that remains RUNNING after its task crashed.
        try:
            result = (
                await driver.resume(run_id, context)
                if resume
                else await driver.execute(run_id, context)
            )
            if (
                self.memory_service is not None
                and result.state == RunState.COMPLETED
                and result.concurrency_mode.value != "snapshot_isolated"
            ):
                await self.memory_service.ingest_committed_run(
                    result, context, self.runtime.session_store
                )
        except asyncio.CancelledError:
            try:
                await self._close_driver(run_id, driver)
            except BaseException as exc:
                LOGGER.exception(
                    "agent.driver.close_failed",
                    "failed to close cancelled Run driver",
                    exc,
                    run_id=run_id,
                )
            raise
        except Exception as exc:
            try:
                require_execution_ownership()
                if is_lease_loss(exc):
                    raise exc
            except SageV2Error:
                try:
                    await self._close_driver(run_id, driver)
                except BaseException as close_error:
                    LOGGER.exception(
                        "agent.driver.close_failed",
                        "failed to close revoked driver",
                        close_error,
                        run_id=run_id,
                    )
                raise
            current = await self.runtime.get_run(run_id)
            if (
                isinstance(exc, SageV2Error)
                and exc.info.retryable
                and current.state == RunState.RESUMING
                and exc.info.code == "sandbox.restore_failed"
            ):
                result = current
            else:
                result = await self._fail_driver_crash(run_id, exc, context)
        if result.state in TERMINAL_RUN_STATES or result.state == RunState.SUSPENDED:
            try:
                if result.state == RunState.SUSPENDED:
                    suspended = getattr(driver, "on_suspended", None)
                    if suspended is not None:
                        settled = suspended(context)
                        if inspect.isawaitable(settled):
                            await settled
                await self._close_driver(run_id, driver)
            except BaseException as exc:
                # Terminal state is already an authoritative durable fact.
                # Resource cleanup failure must remain diagnostic rather than
                # changing a completed client outcome into an execution error.
                LOGGER.exception(
                    "agent.driver.close_failed",
                    "failed to close terminal Run driver",
                    exc,
                    run_id=run_id,
                )
        return result

    async def _close_driver(self, run_id, driver) -> None:
        closer = getattr(driver, "close", None)
        if closer is not None:
            closed = closer()
            if inspect.isawaitable(closed):
                await closed
        if self._drivers.get(run_id) is driver:
            self._drivers.pop(run_id, None)

    async def _fail_driver_crash(self, run_id, exc, context):
        return await settle_driver_crash(self.runtime, run_id, exc, context)

    async def _terminal_stream(self, cursor, context: RequestContext):
        """Stop at a response boundary, not merely at terminal Run states."""

        async for event in self._session_access.subscribe_events(cursor, context):
            yield event
            # Suspension is a transport boundary, not a terminal Run state. A
            # caller must be able to close this response, persist its cursor,
            # resolve the interaction (or explicitly resume), then subscribe
            # again without keeping the original HTTP connection alive.
            if event.type in {
                "run.suspended",
                "run.completed",
                "run.failed",
                "run.cancelled",
            }:
                return


async def settle_driver_crash(
    runtime: RuntimePort, run_id: str, exc: Exception, context: RequestContext
) -> RunSnapshot:
    """Record a driver crash without overwriting a concurrent pause/cancel."""

    require_execution_ownership()
    if is_lease_loss(exc):
        raise exc
    LOGGER.exception("agent.execution.failed", "Run execution failed", exc, run_id=run_id)
    error = (
        exc.info
        if isinstance(exc, SageV2Error)
        else RuntimeErrorInfo(
            code="agent.driver_crashed",
            category=ErrorCategory.INTERNAL,
            message=str(exc),
            safe_to_resume=True,
        )
    )
    current = await runtime.get_run(run_id)
    if current.state in TERMINAL_RUN_STATES or current.state in {
        RunState.SUSPENDED,
        RunState.SUSPEND_REQUESTED,
    }:
        return current
    try:
        return await runtime.fail_run(
            run_id=run_id,
            expected_revision=current.revision,
            error=error,
            context=context,
            idempotency_key=f"driver-crashed:{run_id}:{current.revision}",
        )
    except SageV2Error:
        # One bounded reread/retry resolves the common race where the driver
        # emitted a final delta while another actor paused or cancelled it.
        latest = await runtime.get_run(run_id)
        if latest.state in TERMINAL_RUN_STATES or latest.state in {
            RunState.SUSPENDED,
            RunState.SUSPEND_REQUESTED,
        }:
            return latest
        return await runtime.fail_run(
            run_id=run_id,
            expected_revision=latest.revision,
            error=error,
            context=context,
            idempotency_key=f"driver-crashed:{run_id}:{latest.revision}",
        )
