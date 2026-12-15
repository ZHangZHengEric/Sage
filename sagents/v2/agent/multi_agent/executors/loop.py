"""Execute delegated Agents by creating ordinary v2 child Runs."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from copy import deepcopy

from sagents.v2.runtime.execution.ownership import (
    is_lease_loss,
    require_execution_ownership,
)
from sagents.v2.agent import AgentLoopEngine
from sagents.v2.agent.multi_agent.background import BACKGROUND_INVOCATION
from sagents.v2.contracts.commands import (
    CancelRun,
    InputItem,
    ReplyInteraction,
    RunConfig,
    StartRun,
)
from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
from sagents.v2.contracts.items import ContentBlock, MessageItemData, TextBlock
from sagents.v2.contracts.principals import RequestContext
from sagents.v2.contracts.run_state import (
    RunState,
    SessionConcurrencyMode,
    TERMINAL_RUN_STATES,
)
from sagents.v2.runtime.contracts import RuntimePort
from sagents.v2.agent.multi_agent.contracts import (
    AgentDescriptor,
    AgentInvocationMode,
    DelegationResult,
    DelegationTask,
    WorkspaceSharingPolicy,
)


LoopFactory = Callable[
    ...,
    AgentLoopEngine
    | tuple[AgentLoopEngine, object]
    | Awaitable[AgentLoopEngine | tuple[AgentLoopEngine, object]],
]
DescriptorResolver = Callable[[str], Awaitable[AgentDescriptor]]
ChildRunConfigResolver = Callable[
    [AgentDescriptor, StartRun], RunConfig | Awaitable[RunConfig]
]


_INHERITED_RUNTIME_METADATA = (
    "runtime_components",
    "current_time",
    "system_context",
    "identity_documents",
    "approval_mode",
)
_SHARED_WORKSPACE_METADATA = (
    "working_directory",
    "workspace_files",
    "external_paths",
)


class LoopChildRunExecutor:
    """Executes every sub-agent as a real resumable Native Run."""

    def __init__(
        self,
        *,
        runtime: RuntimePort,
        loop_factory: LoopFactory,
        resolved_spec_hash: str,
        descriptor_resolver: DescriptorResolver | None = None,
        run_config_resolver: ChildRunConfigResolver | None = None,
        on_committed=None,
    ) -> None:
        self.runtime = runtime
        self.loop_factory = loop_factory
        self.resolved_spec_hash = resolved_spec_hash
        self.descriptor_resolver = descriptor_resolver
        self.run_config_resolver = run_config_resolver
        self.on_committed = on_committed
        self._descriptors_by_run: dict[str, AgentDescriptor] = {}
        self._tasks_by_run: dict[str, DelegationTask] = {}
        self._loops_by_run: dict[str, AgentLoopEngine] = {}
        self._resources_by_run: dict[str, object] = {}

    async def run_child(
        self,
        descriptor: AgentDescriptor,
        task: DelegationTask,
        *,
        parent_run_id: str,
        workspace_policy: WorkspaceSharingPolicy,
        context: RequestContext,
    ) -> DelegationResult:
        """Create an independent conversation or continue an existing child.

        A new task starts with only its user task message in a serial Session. A
        follow-up task with `child_session_id` starts a serial Run in that child
        Session, preserving the child Agent's own conversation.
        """

        descriptor, command = await self.child_command(
            descriptor, task, parent_run_id=parent_run_id, workspace_policy=workspace_policy
        )
        handle = await self.runtime.start_run(command, context)
        return await self._drive_child(handle, descriptor, task, parent_run_id, context)

    async def child_command(self, descriptor, task, *, parent_run_id, workspace_policy, background=False):
        if (
            task.invocation_mode == AgentInvocationMode.DELEGATION
            and not descriptor.is_declared_team
        ):
            # Ordinary delegated members retain their identity and capabilities
            # but execute as leaves. Explicit frozen Teams keep their roster.
            descriptor = descriptor.model_copy(update={"allow_delegation": False})

        await self.runtime.get_run(parent_run_id)
        parent_command = await self.runtime.session_store.get_start_command(
            parent_run_id
        )
        parent_metadata = parent_command.config.metadata
        inherited_keys: list[str] = list(_INHERITED_RUNTIME_METADATA)
        if workspace_policy == WorkspaceSharingPolicy.SHARED_PARENT:
            inherited_keys.extend(_SHARED_WORKSPACE_METADATA)
        metadata = {
            key: deepcopy(parent_metadata[key])
            for key in inherited_keys
            if key in parent_metadata
        }
        metadata.update(
            {
                "task_name": task.task_name,
                "delegation_target": task.agent_id,
                "original_task": task.original_task,
                "parent_tool_call_id": task.parent_tool_call_id or "",
                "workspace_policy": workspace_policy.value,
                "agent_mode": descriptor.mode.value,
                "response_language": str(
                    parent_metadata.get("response_language") or "en"
                ),
            }
        )
        input_metadata = {}
        current_time = metadata.get("current_time")
        if current_time not in (None, ""):
            input_metadata["frozen_current_time_context"] = (
                f"<current_time>{current_time}</current_time>"
            )
        continuing = task.child_session_id is not None
        # Builder installs a policy-aware resolver. Low-level hosts without a
        # manifest retain the parent's explicit selection rather than dropping it.
        config = RunConfig(
            model_bindings=deepcopy(parent_command.config.model_bindings),
            enabled_tools=descriptor.tools,
            enabled_skills=descriptor.skills,
            max_total_tokens=parent_command.config.max_total_tokens,
            deadline_seconds=parent_command.config.deadline_seconds,
            max_stages=parent_command.config.max_stages,
            automatic_stage_continuation=parent_command.config.automatic_stage_continuation,
            autonomous_error_recovery=parent_command.config.autonomous_error_recovery,
            transient_retry_limit=parent_command.config.transient_retry_limit,
            model_recovery=parent_command.config.model_recovery,
            priority=parent_command.config.priority,
        )
        if self.run_config_resolver is not None:
            config = self.run_config_resolver(descriptor, parent_command)
            if inspect.isawaitable(config):
                config = await config
        config = config.model_copy(
            update={
                "flow_boundary": task.flow_boundary,
                "metadata": {**config.metadata, **metadata},
            },
            deep=True,
        )
        command = StartRun(
            session_id=task.child_session_id if continuing else None,
            agent_id=descriptor.agent_id,
            input=(
                InputItem(
                    role="user",
                    content=(TextBlock(text=task.content),),
                    metadata=input_metadata,
                ),
            ),
            config=config,
            session_concurrency_mode=SessionConcurrencyMode.SERIAL,
            resolved_spec_hash=self.resolved_spec_hash,
            idempotency_key=f"{'background' if background else 'delegate'}:{parent_run_id}:{task.task_id}",
            parent_run_id=None if background else parent_run_id,
            background_of_run_id=parent_run_id if background else None,
            invocation_mode=BACKGROUND_INVOCATION if background else task.invocation_mode.value,
        )
        return descriptor, command

    async def _drive_child(self, handle, descriptor, task, parent_run_id, context):
        self._descriptors_by_run[handle.run_id] = descriptor
        self._tasks_by_run[handle.run_id] = task
        current = await self.runtime.get_run(handle.run_id)
        try:
            if (
                current.state in TERMINAL_RUN_STATES
                or current.state == RunState.SUSPENDED
            ):
                run = current
            elif current.state == RunState.RESUMING:
                loop = await self._loop_for(descriptor, handle.run_id, context)
                run = await loop.resume(handle.run_id, context)
            elif current.state in {RunState.RUNNING, RunState.SUSPEND_REQUESTED}:
                loop = await self._loop_for(descriptor, handle.run_id, context)
                run = await loop.recover_interrupted(handle.run_id, context)
                if run is None:
                    raise RuntimeError(
                        "active child has no recoverable execution state"
                    )
            elif current.state == RunState.QUEUED:
                loop = await self._loop_for(descriptor, handle.run_id, context)
                run = await loop.execute(handle.run_id, context)
            else:
                run = current
        except asyncio.CancelledError:
            # A cancelled local driver is not a user cancellation or a durable
            # child failure. Its original checkpoint/barriers remain recoverable.
            # A durable user cancellation in its ancestry is a separate fact.
            await self._inherit_user_cancellation(handle.run_id, parent_run_id, context)
            raise
        except Exception as exc:
            require_execution_ownership()
            if is_lease_loss(exc):
                raise
            run = await self._settle_crashed_child(handle.run_id, context, str(exc))
        result = await self._result(task, handle.session_id, run)
        if self.on_committed is not None and run.state == RunState.COMPLETED and run.concurrency_mode.value != "snapshot_isolated":
            await self.on_committed(run, context)
        if run.state in TERMINAL_RUN_STATES:
            await self._release_run(handle.run_id)
        return result

    async def _inherit_user_cancellation(self, run_id, parent_run_id, context):
        require_execution_ownership()
        ancestor = parent_run_id
        seen = set()
        while ancestor and ancestor not in seen:
            seen.add(ancestor)
            parent = await self.runtime.get_run(ancestor)
            if parent.state == RunState.CANCELLED:
                child = await self.runtime.get_run(run_id)
                if child.state not in TERMINAL_RUN_STATES:
                    await self.runtime.cancel_run(
                        CancelRun(
                            run_id=run_id,
                            expected_revision=child.revision,
                            idempotency_key=f"parent-cancelled:{ancestor}:{run_id}",
                            reason="parent_cancelled",
                        ),
                        context,
                    )
                return
            command = await self.runtime.session_store.get_start_command(ancestor)
            ancestor = command.parent_run_id

    async def _loop_for(self, descriptor, run_id, context):
        loop = self._loops_by_run.get(run_id)
        if loop is not None:
            return loop
        parameters = tuple(inspect.signature(self.loop_factory).parameters.values())
        accepts_context = (
            any(
                value.kind
                in {inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD}
                for value in parameters
            )
            or len(parameters) >= 3
        )
        built = (
            self.loop_factory(descriptor, run_id, context)
            if accepts_context
            else self.loop_factory(descriptor, run_id)
        )
        if inspect.isawaitable(built):
            built = await built
        resource = None
        if isinstance(built, tuple) and len(built) == 2:
            loop, resource = built
        else:
            loop = built
        self._loops_by_run[run_id] = loop
        if resource is not None:
            self._resources_by_run[run_id] = resource
        return loop

    async def _release_run(self, run_id):
        loop = self._loops_by_run.get(run_id)
        resource = self._resources_by_run.get(run_id)
        closer = getattr(resource, "close", None)
        if closer is not None:
            closed = closer()
            if inspect.isawaitable(closed):
                await closed
        if self._loops_by_run.get(run_id) is loop:
            self._loops_by_run.pop(run_id, None)
        if self._resources_by_run.get(run_id) is resource:
            self._resources_by_run.pop(run_id, None)

    async def close(self) -> None:
        errors: list[Exception] = []
        for run_id in tuple(self._resources_by_run):
            try:
                await self._release_run(run_id)
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise errors[0]

    async def _settle_crashed_child(self, run_id, context, message):
        """Ensure a created child Run never remains active after its driver exits."""

        require_execution_ownership()
        error = RuntimeErrorInfo(
            code="agent.child_driver_crashed",
            category=ErrorCategory.INTERNAL,
            message=message,
            safe_to_resume=True,
        )
        current = await self.runtime.get_run(run_id)
        if current.state in TERMINAL_RUN_STATES or current.state in {
            RunState.SUSPENDED,
            RunState.SUSPEND_REQUESTED,
        }:
            return current
        try:
            return await self.runtime.fail_run(
                run_id=run_id,
                expected_revision=current.revision,
                error=error,
                context=context,
                idempotency_key=f"child-driver-crashed:{run_id}:{current.revision}",
            )
        except SageV2Error:
            latest = await self.runtime.get_run(run_id)
            if latest.state in TERMINAL_RUN_STATES or latest.state in {
                RunState.SUSPENDED,
                RunState.SUSPEND_REQUESTED,
            }:
                return latest
            return await self.runtime.fail_run(
                run_id=run_id,
                expected_revision=latest.revision,
                error=error,
                context=context,
                idempotency_key=f"child-driver-crashed:{run_id}:{latest.revision}",
            )

    async def pending_interaction(self, run_id: str) -> dict | None:
        run = await self.runtime.get_run(run_id)
        if run.state != RunState.SUSPENDED or run.suspension_id is None:
            return None
        suspension = await self.runtime.session_store.get_suspension(run.suspension_id)
        if suspension.interaction_id is None:
            return None
        interaction = await self.runtime.session_store.get_interaction(
            suspension.interaction_id
        )
        return interaction.model_dump(mode="json")

    async def resolve_interaction(
        self,
        run_id: str,
        *,
        decision: str,
        payload: dict,
        context: RequestContext,
    ) -> DelegationResult:
        run = await self.runtime.get_run(run_id)
        command = await self.runtime.session_store.get_start_command(run_id)
        descriptor = self._descriptors_by_run.get(run_id)
        if descriptor is None and self.descriptor_resolver is not None:
            descriptor = await self.descriptor_resolver(command.agent_id)
        if (
            descriptor is not None
            and command.invocation_mode == AgentInvocationMode.DELEGATION.value
            and not descriptor.is_declared_team
        ):
            # Reapply the durable leaf boundary after process restart.
            descriptor = descriptor.model_copy(update={"allow_delegation": False})
        if descriptor is not None:
            self._descriptors_by_run[run_id] = descriptor
        if descriptor is None:
            raise RuntimeError("delegated run cannot be resumed by this executor")
        task = self._tasks_by_run.get(run_id)
        if task is None:
            prefix = f"delegate:{command.parent_run_id}:"
            task = DelegationTask(
                task_id=(
                    command.idempotency_key[len(prefix) :]
                    if command.idempotency_key.startswith(prefix)
                    else run_id
                ),
                agent_id=str(
                    command.config.metadata.get("delegation_target") or descriptor.agent_id
                ),
                task_name=str(
                    command.config.metadata.get("task_name") or descriptor.name
                ),
                original_task=str(command.config.metadata.get("original_task") or ""),
                content=self._input_text(command.input),
                parent_tool_call_id=(
                    str(command.config.metadata.get("parent_tool_call_id") or "")
                    or None
                ),
                child_session_id=run.session_id,
                flow_boundary=command.config.flow_boundary,
                invocation_mode=AgentInvocationMode(
                    command.invocation_mode or AgentInvocationMode.DELEGATION.value
                ),
            )
            self._tasks_by_run[run_id] = task
        if run.state in TERMINAL_RUN_STATES:
            resumed = run
        elif run.state in {RunState.RUNNING, RunState.SUSPEND_REQUESTED}:
            resumed = await (
                await self._loop_for(descriptor, run_id, context)
            ).recover_interrupted(run_id, context)
            if resumed is None:
                raise RuntimeError("active child has no recoverable execution state")
        elif run.state == RunState.RESUMING:
            resumed = await (await self._loop_for(descriptor, run_id, context)).resume(
                run_id, context
            )
        elif run.state == RunState.SUSPENDED and run.suspension_id is not None:
            suspension = await self.runtime.session_store.get_suspension(
                run.suspension_id
            )
            if suspension.interaction_id is None:
                raise RuntimeError("delegated run suspension has no interaction")
            interaction = await self.runtime.session_store.get_interaction(
                suspension.interaction_id
            )
            receipt = await self.runtime.reply_interaction(
                ReplyInteraction(
                    run_id=run_id,
                    suspension_id=suspension.suspension_id,
                    interaction_id=interaction.interaction_id,
                    expected_revision=run.revision,
                    expected_suspension_revision=suspension.expected_revision,
                    expected_interaction_revision=interaction.expected_revision,
                    decision=decision,
                    payload=payload,
                    idempotency_key=(
                        f"delegated-interaction:{run_id}:"
                        f"{interaction.interaction_id}:{interaction.expected_revision}"
                    ),
                ),
                context,
            )
            if receipt.decision.value == "rejected":
                raise RuntimeError(
                    receipt.error.message
                    if receipt.error
                    else "delegated reply was rejected"
                )
            resumed = await (await self._loop_for(descriptor, run_id, context)).resume(
                run_id, context
            )
        else:
            raise RuntimeError(
                "delegated run is not awaiting or recovering an interaction"
            )
        result = await self._result(task, run.session_id, resumed)
        if self.on_committed is not None and resumed.state == RunState.COMPLETED and resumed.concurrency_mode.value != "snapshot_isolated":
            await self.on_committed(resumed, context)
        if resumed.state in TERMINAL_RUN_STATES:
            await self._release_run(run_id)
        return result

    async def authorized_child_session_owner(
        self, child_session_id: str, *, parent_session_id: str, context: RequestContext
    ) -> str:
        """Use the first admission, never the inherited workspace identity."""
        from sagents.v2.runtime.session.access import AuthorizedSessionAccess

        store = self.runtime.session_store
        query = getattr(store, "authorized_run_metadata_page", None)
        if query is None:
            return await self.child_session_owner(child_session_id, parent_session_id=parent_session_id)
        rows = await query((child_session_id,), context, limit=1)
        if not rows or not rows[0].admitted_agent_id:
            raise RuntimeError("child session has no authorized admission")
        parent = rows[0].parent_session_id
        seen = {child_session_id}
        access = AuthorizedSessionAccess(store)
        while parent != parent_session_id:
            if parent is None or parent in seen:
                raise RuntimeError("child session does not belong to the active parent session")
            seen.add(parent)
            parent = (await access.get_session(parent, context)).parent_session_id
        return rows[0].admitted_agent_id

    async def child_session_owner(
        self, child_session_id: str, *, parent_session_id: str
    ) -> str:
        """Return the durable Agent owner after validating Session ancestry."""

        child = await self.runtime.session_store.get_session(child_session_id)
        current = child
        seen = {child_session_id}
        while current.parent_session_id != parent_session_id:
            parent_id = current.parent_session_id
            if parent_id is None or parent_id in seen:
                raise RuntimeError(
                    "child session does not belong to the active parent session"
                )
            seen.add(parent_id)
            current = await self.runtime.session_store.get_session(parent_id)
        runs = await self.runtime.session_store.list_session_runs(child_session_id)
        if not runs:
            raise RuntimeError("child session has no runs")
        first = min(runs, key=lambda value: (value.created_at, value.run_id))
        command = await self.runtime.session_store.get_start_command(first.run_id)
        return command.agent_id

    async def _result(
        self, task: DelegationTask, session_id: str, run
    ) -> DelegationResult:
        content: tuple[ContentBlock, ...] = ()
        error = None
        if run.state in {RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED}:
            result = await self.runtime.get_run_result(run.run_id)
            content = tuple(
                block
                for item in result.final_items
                if isinstance(item.data, MessageItemData)
                and item.data.role == "assistant"
                for block in item.data.content
            )
            error = result.error
            command = await self.runtime.session_store.get_start_command(run.run_id)
            if command.config.autonomous_error_recovery:
                from sagents.v2.agent.autonomous_recovery import unresolved_effects

                pending = unresolved_effects(
                    await self.runtime.session_store.read_events(run.run_id)
                )
                if pending:
                    error = RuntimeErrorInfo(
                        code="tool.outcome_unverified",
                        category=ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                        message="The delegated run ended with unverified tool side effects. Reuse its recorded operations; do not start replacement work.",
                        metadata={
                            "side_effect_state": "unknown",
                            "unresolved_operation_ids": [
                                data.operation_id for _, data in pending
                            ],
                            "child_failure_code": error.code if error else None,
                            "child_failure_category": error.category.value
                            if error
                            else None,
                        },
                    )
        elif run.state == RunState.SUSPENDED:
            error = RuntimeErrorInfo(
                code="agent.child_suspended",
                category=ErrorCategory.CONFLICT,
                message="child run requires an interaction before delegation can finish",
                safe_to_resume=True,
            )
        return DelegationResult(
            task_id=task.task_id,
            agent_id=task.agent_id,
            child_session_id=session_id,
            child_run_id=run.run_id,
            outcome=run.state,
            content=content,
            error=error,
        )

    @staticmethod
    def _input_text(items) -> str:
        return "\n".join(
            block.text
            for item in items
            for block in item.content
            if isinstance(block, TextBlock)
        )
